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


def _persistence_kwargs() -> dict:
    """Optional production OAuth-persistence settings for the auth provider.

    FastMCP's OAuth proxy keeps its dynamic client registrations and the
    client-token -> Google-token mapping in `client_storage`, which defaults to a
    per-process store. On Cloud Run (ephemeral per-instance filesystem, scale to
    zero) that state is discarded on every cold start, redeploy, or scale-out, so
    returning users are forced back through Google consent several times a day.

    When `GOOGLE_ADS_MCP_REDIS_HOST` is set, `client_storage` is pointed at a
    shared Redis (e.g. Memorystore), encrypted at rest with Fernet, so the mapping
    survives restarts and is shared across instances. `GOOGLE_ADS_MCP_JWT_SIGNING_KEY`
    pins the token-signing secret (otherwise it is derived from the OAuth client
    secret, so rotating that secret would invalidate every live session).

    Every setting is optional: with none set the provider behaves exactly as
    upstream (correct for local/stdio use), so this is a safe no-op by default.
    """
    kwargs: dict = {}

    jwt_signing_key = os.environ.get("GOOGLE_ADS_MCP_JWT_SIGNING_KEY")
    if jwt_signing_key:
        kwargs["jwt_signing_key"] = jwt_signing_key

    redis_host = os.environ.get("GOOGLE_ADS_MCP_REDIS_HOST")
    if redis_host:
        from cryptography.fernet import Fernet
        from key_value.aio.stores.redis import RedisStore
        from key_value.aio.wrappers.encryption import FernetEncryptionWrapper

        encryption_key = os.environ.get("GOOGLE_ADS_MCP_STORAGE_ENCRYPTION_KEY")
        if not encryption_key:
            raise ValueError(
                "GOOGLE_ADS_MCP_STORAGE_ENCRYPTION_KEY is required when "
                "GOOGLE_ADS_MCP_REDIS_HOST is set — OAuth tokens must be encrypted "
                "at rest. Generate one with: python -c "
                '"from cryptography.fernet import Fernet; '
                'print(Fernet.generate_key().decode())"'
            )

        redis_kwargs = {
            "host": redis_host,
            "port": int(os.environ.get("GOOGLE_ADS_MCP_REDIS_PORT", "6379")),
        }
        redis_password = os.environ.get("GOOGLE_ADS_MCP_REDIS_PASSWORD")
        if redis_password:
            redis_kwargs["password"] = redis_password

        kwargs["client_storage"] = FernetEncryptionWrapper(
            key_value=RedisStore(**redis_kwargs),
            fernet=Fernet(encryption_key),
        )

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
