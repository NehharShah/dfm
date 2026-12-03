"""JSON-RPC 2.0 over one-line frames — the transport layer of ACP (issue #37).

Stdio framing is one JSON value per line, UTF-8: the editor writes requests and responses;
the agent writes responses, its own requests (permission rounds) and notifications
(`session/update`). Nothing else ever touches stdout — rich output stays on stderr at the
command layer, because a single mixed byte would desynchronize the frame reader.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, cast

JSONRPC = "2.0"
PROTOCOL_VERSION = "1"  # ACP protocol version we speak (`initialize` handshake)

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603


class RpcMessage(dict[str, Any]):
    """A decoded frame: dict behavior with the JSON-RPC shape always present."""


def parse(line: str) -> RpcMessage:
    """Decode one wire line, or raise ValueError for the caller to answer with -32700."""
    message = cast(dict[str, Any], json.loads(line))
    if "jsonrpc" not in message:
        raise ValueError("not a JSON-RPC 2.0 object")
    return RpcMessage(message)


def response(request_id: str | int, result: Any) -> str:
    return json.dumps({"jsonrpc": JSONRPC, "id": request_id, "result": result})


def error(request_id: str | int | None, code: int, message: str) -> str:
    return json.dumps(
        {"jsonrpc": JSONRPC, "id": request_id, "error": {"code": code, "message": message}}
    )


def notify(method: str, params: dict[str, Any]) -> str:
    return json.dumps({"jsonrpc": JSONRPC, "method": method, "params": params})


def request(request_id: int, method: str, params: dict[str, Any]) -> str:
    return json.dumps({"jsonrpc": JSONRPC, "id": request_id, "method": method, "params": params})


@dataclass
class Incoming:
    """A parsed frame, classified once: server request, client response, or notification."""

    message: RpcMessage

    @property
    def method(self) -> str | None:
        value = self.message.get("method")
        return value if isinstance(value, str) else None

    @property
    def id(self) -> str | int | None:
        value = self.message.get("id")
        if isinstance(value, (str, int)) and not isinstance(value, bool):
            return value
        return None

    @property
    def is_request(self) -> bool:
        return self.method is not None and self.id is not None

    @property
    def is_notification(self) -> bool:
        return self.method is not None and self.id is None

    @property
    def is_response(self) -> bool:
        return self.method is None and self.id is not None

    @property
    def params(self) -> dict[str, Any]:
        value = self.message.get("params")
        return cast(dict[str, Any], value) if isinstance(value, dict) else {}
