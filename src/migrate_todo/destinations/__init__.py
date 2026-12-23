"""Destination adapters for Google Tasks (REST v1 and optional MCP)."""

from migrate_todo.destinations.base import (
    DestinationAuthError,
    DestinationError,
    McpCapabilities,
)
from migrate_todo.destinations.google_mcp import (
    GOOGLE_MCP_PUBLIC_URL,
    GOOGLE_MCP_SELF_URL,
    GoogleTasksMcpClient,
    McpToolError,
    McpTransport,
)
from migrate_todo.destinations.google_rest import (
    GOOGLE_TASKS_REST_BASE,
    GoogleTasksRestClient,
    RestTransport,
)

__all__ = [
    "GOOGLE_MCP_PUBLIC_URL",
    "GOOGLE_MCP_SELF_URL",
    "GOOGLE_TASKS_REST_BASE",
    "DestinationAuthError",
    "DestinationError",
    "GoogleTasksMcpClient",
    "GoogleTasksRestClient",
    "McpCapabilities",
    "McpToolError",
    "McpTransport",
    "RestTransport",
]
