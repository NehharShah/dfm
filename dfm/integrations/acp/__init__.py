"""Agent Client Protocol (ACP) server: `dfm acp` for Zed and other editors (issue #37)."""

from dfm.integrations.acp.protocol import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    PROTOCOL_VERSION,
    RpcMessage,
    error,
    notify,
    parse,
    request,
    response,
)
from dfm.integrations.acp.server import AcpApprover, AcpServer

__all__ = [
    "INTERNAL_ERROR",
    "INVALID_PARAMS",
    "METHOD_NOT_FOUND",
    "PARSE_ERROR",
    "PROTOCOL_VERSION",
    "AcpApprover",
    "AcpServer",
    "RpcMessage",
    "error",
    "notify",
    "parse",
    "request",
    "response",
]
