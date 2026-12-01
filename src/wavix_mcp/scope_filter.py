"""Hide tools the connecting token's OAuth scopes don't cover, and reject a call
to one that slips through (e.g. from a client's stale tool list).

Only OAuth-authenticated connections are filtered. A connection with no access
token — the deployment where OAuth is disabled — and one authenticated with an
API key under the passthrough fallback both list every tool, leaving the
upstream API the sole authority, unchanged.
"""

import logging
from collections.abc import Sequence

from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import Middleware, MiddlewareContext
from fastmcp.tools.tool import Tool

from . import scopes
from .auth import PASSTHROUGH_CLIENT_ID

logger = logging.getLogger(__name__)

ToolRoutes = dict[str, tuple[str, str]]


class ScopeDeniedError(ToolError):
    pass


def oauth_token():
    """The connection's OAuth token, or None when there is no OAuth identity.

    An API-key connection under the passthrough fallback (`auth`) carries a
    marker token so `MCPHeaderAuth` can forward the header, but it holds no
    granted scopes — gating on it would hide every scoped tool from a client
    that worked fine before OAuth was enabled.
    """
    token = get_access_token()
    if token is None or getattr(token, "client_id", None) == PASSTHROUGH_CLIENT_ID:
        return None
    return token


def oauth_subject() -> str | None:
    token = oauth_token()
    if token is None:
        return None
    subject = (token.claims or {}).get("sub")
    return subject if isinstance(subject, str) and subject else None


def _granted_scopes(token) -> set[str]:
    granted = set(token.scopes or [])
    claim = (token.claims or {}).get("scope")
    if isinstance(claim, str):
        granted.update(claim.split())
    return granted


class ScopeFilterMiddleware(Middleware):
    def __init__(self, tool_routes: ToolRoutes):
        self._tool_routes = tool_routes

    def _requirement(self, tool_name: str) -> scopes.Requirement:
        route = self._tool_routes.get(tool_name)
        # A tool with no known API route (docs helpers, future additions) is not
        # scope-gated here; it stays visible and the API remains the authority.
        if route is None:
            return scopes.EXEMPT
        return scopes.requirement_for(route[0], route[1])

    async def on_list_tools(self, context: MiddlewareContext, call_next) -> Sequence[Tool]:
        tools = await call_next(context)
        token = oauth_token()
        if token is None:
            return tools
        granted = _granted_scopes(token)
        return [t for t in tools if scopes.is_allowed(granted, self._requirement(t.name))]

    async def on_call_tool(self, context: MiddlewareContext, call_next):
        token = oauth_token()
        if token is not None:
            requirement = self._requirement(context.message.name)
            if not scopes.is_allowed(_granted_scopes(token), requirement):
                raise ScopeDeniedError(_denied_message(context.message.name, requirement))
        return await call_next(context)


def _denied_message(tool_name: str, requirement: scopes.Requirement) -> str:
    if requirement.kind == "needs":
        return (
            f"Tool '{tool_name}' requires the '{requirement.group}:{requirement.level}' "
            "permission, which this connection was not granted. Re-authorize with that "
            "permission to use it."
        )
    return f"Tool '{tool_name}' is not available for this connection's granted permissions."
