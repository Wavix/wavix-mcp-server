"""Record which plugin a connection came from, read from the ``x-wavix-mcp-source`` header."""

import logging
import re

from fastmcp.server.dependencies import get_http_request
from fastmcp.server.middleware import Middleware, MiddlewareContext

from .scope_filter import oauth_subject

logger = logging.getLogger(__name__)

SOURCE_HEADER = "x-wavix-mcp-source"
SOURCE_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
INVALID_SOURCE = "invalid"


def parse_source(raw: str | None) -> str | None:
    if raw is None or not raw.strip():
        return None
    value = raw.strip().lower()
    return value if SOURCE_PATTERN.match(value) else INVALID_SOURCE


def request_source() -> str | None:
    try:
        raw = get_http_request().headers.get(SOURCE_HEADER)
    except (RuntimeError, LookupError):
        return None
    return parse_source(raw)


class SourceLogMiddleware(Middleware):
    async def on_initialize(self, context: MiddlewareContext, call_next):
        result = await call_next(context)
        try:
            logger.info(
                "MCP session initialized: source=%s account=%s",
                request_source() or "none",
                oauth_subject() or "-",
            )
        except Exception:
            logger.debug("could not log the MCP session source", exc_info=True)
        return result
