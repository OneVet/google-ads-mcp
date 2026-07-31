# Copyright 2026 Google LLC.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Module declaring the singleton MCP instance.

The singleton allows other modules to register their tools with the same MCP
server using `@mcp.tool` annotations, thereby 'coordinating' the bootstrapping
of the server.
"""

import os
from fastmcp import FastMCP
from fastmcp.server.auth.providers.google import GoogleProvider

_CLIENT_ID = os.environ.get("GOOGLE_ADS_MCP_OAUTH_CLIENT_ID")
_CLIENT_SECRET = os.environ.get("GOOGLE_ADS_MCP_OAUTH_CLIENT_SECRET")
_BASE_URL = os.environ.get("GOOGLE_ADS_MCP_BASE_URL", "http://localhost:8080")


def _oauth_store():
    """Build a shared, encrypted `client_storage` backend, or None for upstream default.

    FastMCP's OAuth proxy keeps its dynamic client registrations and the
    client-token -> Google-token mapping in `client_storage`, which defaults to a
    per-process store. On Cloud Run (ephemeral per-instance filesystem, scale to
    zero) that state is discarded on every cold start, redeploy, or scale-out, so
    returning users are forced back through Google consent several times a day.

    The backend is chosen by environment, and tokens are always encrypted at rest
    with Fernet *before* they reach it, so a backend compromise yields ciphertext:

      * `GOOGLE_ADS_MCP_FIRESTORE_COLLECTION` -> Firestore (serverless, GCP-native;
        authenticates via the runtime service account / ADC, no connection secret).
      * `GOOGLE_ADS_MCP_REDIS_HOST` -> Redis (e.g. Memorystore).

    With neither set this returns None and the provider behaves exactly as upstream
    (correct for local/stdio use) — a safe no-op by default.
    """
    firestore_collection = os.environ.get("GOOGLE_ADS_MCP_FIRESTORE_COLLECTION")
    redis_host = os.environ.get("GOOGLE_ADS_MCP_REDIS_HOST")
    if not firestore_collection and not redis_host:
        return None

    from cryptography.fernet import Fernet
    from key_value.aio.wrappers.encryption import FernetEncryptionWrapper

    encryption_key = os.environ.get("GOOGLE_ADS_MCP_STORAGE_ENCRYPTION_KEY")
    if not encryption_key:
        raise ValueError(
            "GOOGLE_ADS_MCP_STORAGE_ENCRYPTION_KEY is required when a persistent "
            "OAuth store is configured — tokens must be encrypted at rest. Generate "
            'one with: python -c "from cryptography.fernet import Fernet; '
            'print(Fernet.generate_key().decode())"'
        )

    if firestore_collection:
        from key_value.aio.stores.firestore import (
            FirestoreStore,
            FirestoreV1CollectionSanitizationStrategy,
            FirestoreV1KeySanitizationStrategy,
        )

        # OAuth client_ids can be URLs (e.g. Claude Code's
        # "https://claude.ai/oauth/..."), and Firestore document/collection IDs
        # cannot contain "/". These strategies deterministically sanitize such
        # ids so persistence still works for every client, not just UUID ones.
        backend = FirestoreStore(
            project=os.environ.get("GOOGLE_ADS_MCP_FIRESTORE_PROJECT"),
            database=os.environ.get("GOOGLE_ADS_MCP_FIRESTORE_DATABASE"),
            default_collection=firestore_collection,
            key_sanitization_strategy=FirestoreV1KeySanitizationStrategy(),
            collection_sanitization_strategy=FirestoreV1CollectionSanitizationStrategy(),
        )
    else:
        from key_value.aio.stores.redis import RedisStore

        redis_kwargs = {
            "host": redis_host,
            "port": int(os.environ.get("GOOGLE_ADS_MCP_REDIS_PORT", "6379")),
        }
        redis_password = os.environ.get("GOOGLE_ADS_MCP_REDIS_PASSWORD")
        if redis_password:
            redis_kwargs["password"] = redis_password
        backend = RedisStore(**redis_kwargs)

    return FernetEncryptionWrapper(key_value=backend, fernet=Fernet(encryption_key))


def _persistence_kwargs() -> dict:
    """Optional `GoogleProvider` kwargs for restart-safe, multi-instance auth.

    `jwt_signing_key` pins the token-signing secret (otherwise it is derived from
    the OAuth client secret, so rotating that secret would invalidate every live
    session); `client_storage` is the shared, encrypted backend from `_oauth_store`.
    Both are optional — an empty dict means upstream behaviour.
    """
    kwargs: dict = {}

    jwt_signing_key = os.environ.get("GOOGLE_ADS_MCP_JWT_SIGNING_KEY")
    if jwt_signing_key:
        kwargs["jwt_signing_key"] = jwt_signing_key

    # FastMCP's issued access token defaults to 1 hour; on expiry some MCP clients
    # re-run the full OAuth flow instead of silently using the (1-year) refresh
    # token, which reads as a re-auth prompt. Lengthen it so clients rarely hit
    # expiry. The upstream Google grant + its refresh remain the real gate.
    access_token_expiry = os.environ.get(
        "GOOGLE_ADS_MCP_ACCESS_TOKEN_EXPIRY_SECONDS"
    )
    if access_token_expiry:
        kwargs["fastmcp_access_token_expiry_seconds"] = int(access_token_expiry)

    store = _oauth_store()
    if store is not None:
        kwargs["client_storage"] = store

    return kwargs


if _CLIENT_ID and _CLIENT_SECRET:
    auth = GoogleProvider(
        client_id=_CLIENT_ID,
        client_secret=_CLIENT_SECRET,
        base_url=_BASE_URL,
        required_scopes=[
            "openid",
            "https://www.googleapis.com/auth/userinfo.email",
            "https://www.googleapis.com/auth/userinfo.profile",
            "https://www.googleapis.com/auth/adwords",
        ],
        **_persistence_kwargs(),
    )
    mcp = FastMCP("Google Ads Server", auth=auth)
else:
    mcp = FastMCP("Google Ads Server")


def initialize_and_mount_tools(parent_mcp: FastMCP) -> None:
    """Loads the tools configuration and dynamically mounts the tools sub-servers."""
    from ads_mcp.config import ToolsConfig
    import importlib
    import pkgutil
    import ads_mcp.tools as tools_pkg

    # Map of category name -> FastMCP sub-server
    sub_servers = {}

    # Discover and dynamically load all tool modules
    for _, module_name, _ in pkgutil.iter_modules(tools_pkg.__path__):
        full_module_name = f"ads_mcp.tools.{module_name}"
        module = importlib.import_module(full_module_name)

        # Find any FastMCP instances defined in the module
        for attr_name in dir(module):
            attr_val = getattr(module, attr_name)
            if isinstance(attr_val, FastMCP):
                category = attr_val.name
                sub_servers[category] = attr_val

    config = ToolsConfig.load()

    for category, sub_mcp in sub_servers.items():
        if not config.is_namespace_enabled(category):
            continue

        # Filter disabled tools inside the sub-server before mounting
        tool_names = []
        for key, val in sub_mcp.local_provider._components.items():
            if key.startswith("tool:"):
                tool_names.append(val.name)

        for name in tool_names:
            if not config.is_tool_enabled(category, name):
                sub_mcp.local_provider.remove_tool(name)

        # Determine prefix/namespace
        namespace_prefix = config.get_namespace_prefix(category)

        # Mount the sub-server
        parent_mcp.mount(sub_mcp, namespace=namespace_prefix or None)


# Automatically initialize and mount tools upon import
initialize_and_mount_tools(mcp)
