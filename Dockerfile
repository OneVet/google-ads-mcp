# Use a slim Python image
FROM python:3.11-slim

# Install uv
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

# Set the working directory in the container
WORKDIR /app

# Copy the project files into the container
COPY . .

# Install the project and its dependencies
# We use --system to install into the system Python environment in the container.
# The [firestore] extra pulls in the persistent OAuth-state backend so hosted
# deployments don't lose sessions on restart/redeploy/scale-out (see README).
# Swap for '.[redis]' if using Memorystore instead of Firestore.
RUN uv pip install --system '.[firestore]'

# Expose port 8080 (default for Cloud Run)
EXPOSE 8080

# Define the command to run the server
# This uses the entry point defined in pyproject.toml
CMD ["google-ads-mcp"]
