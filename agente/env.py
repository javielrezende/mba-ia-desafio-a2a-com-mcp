"""Central configuration of the agent, read once from the environment."""

import os

# --------------------------------------------------------------------------- #
# A2A server (outside)                                                         #
# --------------------------------------------------------------------------- #
AGENT_HOST = os.environ.get("AGENT_HOST", "127.0.0.1")
AGENT_PORT = int(os.environ.get("AGENT_PORT", "7300"))
A2A_PATH = "/a2a"

# Base URL written in the Agent Card interface: what clients dial, not the bind address.
AGENT_PUBLIC_URL = os.environ.get("AGENT_PUBLIC_URL", f"http://localhost:{AGENT_PORT}").rstrip("/")

# --------------------------------------------------------------------------- #
# MCP client (inside)                                                          #
# --------------------------------------------------------------------------- #
MCP_URL = os.environ.get("MCP_URL", "http://localhost:7301/mcp")
MCP_TIMEOUT_SECONDS = float(os.environ.get("MCP_TIMEOUT_SECONDS", "15"))
