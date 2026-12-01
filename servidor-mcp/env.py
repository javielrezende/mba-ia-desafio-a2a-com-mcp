"""Central configuration of the MCP server, read once from the environment.

Fails at import time when the requestState secret is missing or too short,
so the process never starts with a weak or hardcoded key.
"""

import os
from pathlib import Path

# --------------------------------------------------------------------------- #
# Transport                                                                    #
# --------------------------------------------------------------------------- #
MCP_HOST = os.environ.get("MCP_HOST", "127.0.0.1")
MCP_PORT = int(os.environ.get("MCP_PORT", "7301"))
MCP_PATH = "/mcp"

# DNS rebinding protection stays on: only these Host headers are accepted.
# Loopback by default; compose adds the service name the agent dials.
MCP_ALLOWED_HOSTS = [
    h.strip()
    for h in os.environ.get("MCP_ALLOWED_HOSTS", "127.0.0.1:*,localhost:*,[::1]:*").split(",")
    if h.strip()
]

# --------------------------------------------------------------------------- #
# Domain data (dados/ from the starter, mounted read-only)                     #
# --------------------------------------------------------------------------- #
DATA_DIR = Path(os.environ.get("DATA_DIR", Path(__file__).resolve().parent.parent / "dados"))

# --------------------------------------------------------------------------- #
# requestState protection                                                      #
# --------------------------------------------------------------------------- #
_MIN_SECRET_BYTES = 32
_MIN_TTL_SECONDS = 5 * 60
_MAX_TTL_SECONDS = 30 * 60

REQUEST_STATE_SECRET = os.environ.get("REQUEST_STATE_SECRET", "")
if len(REQUEST_STATE_SECRET.encode()) < _MIN_SECRET_BYTES:
    raise SystemExit(
        "REQUEST_STATE_SECRET must be set with at least 32 bytes. "
        'Generate one with: python3 -c "import secrets; print(secrets.token_hex(32))"'
    )

REQUEST_STATE_TTL_SECONDS = int(os.environ.get("REQUEST_STATE_TTL_SECONDS", "600"))
if not _MIN_TTL_SECONDS <= REQUEST_STATE_TTL_SECONDS <= _MAX_TTL_SECONDS:
    raise SystemExit("REQUEST_STATE_TTL_SECONDS must be between 300 and 1800.")
