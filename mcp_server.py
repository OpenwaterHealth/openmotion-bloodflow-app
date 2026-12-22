"""A small Model Context Protocol (MCP) server on the loopback interface (#818).

Protocol and HTTP only; the tools live in ``mcp_tools.py``. Both modules are
compiled out of clinical builds, like ``app_updater.py``.

Standard library only, on purpose: the official ``mcp`` package would bring a
web server and about twenty packages into the signed exe for four methods.

One stateless endpoint, ``POST /mcp``, answering plain JSON. It serves both
generations of the protocol:

* 2026-07-28: every request carries its version in ``params._meta`` and in the
  ``MCP-Protocol-Version`` / ``Mcp-Method`` / ``Mcp-Name`` headers.
* 2025-06-18 and 2025-11-25: an ``initialize`` handshake first. No session id
  is issued (it is optional there), so nothing is kept between requests.

Who may connect: only this computer (bound to 127.0.0.1), only with the access
token, and never a web page (``Host`` and ``Origin`` are checked, which is what
stops DNS rebinding).
"""
from __future__ import annotations

import base64
import binascii
import hmac
import json
import logging
import math
import socket
import sys
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlsplit

logger = logging.getLogger("openmotion.bloodflow-app.mcp")

HOST = "127.0.0.1"
ENDPOINT = "/mcp"
MODERN_VERSIONS = ("2026-07-28",)
LEGACY_VERSIONS = ("2025-11-25", "2025-06-18")
SUPPORTED_VERSIONS = MODERN_VERSIONS + LEGACY_VERSIONS

MAX_BODY_BYTES = 1024 * 1024
SOCKET_TIMEOUT_S = 30

_META_VERSION = "io.modelcontextprotocol/protocolVersion"
_META_CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"
_META_SERVER_INFO = "io.modelcontextprotocol/serverInfo"

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
HEADER_MISMATCH = -32020
UNSUPPORTED_VERSION = -32022


class ToolError(Exception):
    """A tool could not answer; the message is shown to the assistant."""


@dataclass(frozen=True)
class Tool:
    name: str
    title: str
    description: str
    handler: Callable[..., Any]
    properties: Dict[str, dict] = field(default_factory=dict)
    required: tuple = ()
    read_only: bool = True

    def definition(self) -> dict:
        schema = {"type": "object", "properties": self.properties,
                  "additionalProperties": False}
        if self.required:
            schema["required"] = list(self.required)
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": schema,
            "annotations": {"readOnlyHint": self.read_only,
                            "destructiveHint": False,
                            "idempotentHint": self.read_only,
                            "openWorldHint": False},
        }

    def check_arguments(self, args: dict) -> None:
        """Raise ToolError unless ``args`` fit ``properties``. Covers the
        schema keywords the tools use: type, enum, minimum, maximum, items."""
        for name in self.required:
            if name not in args:
                raise ToolError(f"Missing argument: {name}")
        for name, value in args.items():
            if name not in self.properties:
                raise ToolError(f"Unknown argument: {name}")
            _check_value(name, value, self.properties[name])


_TYPES = {
    "string": lambda v: isinstance(v, str),
    "boolean": lambda v: isinstance(v, bool),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: (isinstance(v, (int, float))
                         and not isinstance(v, bool) and math.isfinite(v)),
    "array": lambda v: isinstance(v, list),
}


def _check_value(name: str, value: Any, schema: dict) -> None:
    kind = schema.get("type")
    if kind is None:        # any JSON value; the tool checks it
        return
    if not _TYPES[kind](value):
        raise ToolError(f"{name} must be of type {kind}")
    if "enum" in schema and value not in schema["enum"]:
        raise ToolError(f"{name} must be one of {', '.join(schema['enum'])}")
    if "minimum" in schema and value < schema["minimum"]:
        raise ToolError(f"{name} must be at least {schema['minimum']}")
    if "maximum" in schema and value > schema["maximum"]:
        raise ToolError(f"{name} must be at most {schema['maximum']}")
    if kind == "array":
        for item in value:
            _check_value(name, item, schema["items"])


class RpcError(Exception):
    def __init__(self, code: int, message: str, data: Any = None,
                 status: int = 400):
        super().__init__(message)
        self.code, self.message, self.data = code, message, data
        self.status = status


def json_safe(value: Any) -> Any:
    """NaN and infinity are not JSON; they become null."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v) for v in value]
    return value


def _decode_header(value: str) -> str:
    """An ``Mcp-Name`` value, undoing the spec's ``=?base64?...?=`` form."""
    if value.startswith("=?base64?") and value.endswith("?="):
        try:
            return base64.b64decode(value[9:-2], validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError):
            raise RpcError(HEADER_MISMATCH, "Mcp-Name header is not valid base64")
    return value


class McpProtocol:
    """JSON-RPC dispatch, independent of HTTP sockets."""

    def __init__(self, tools: List[Tool], server_version: str,
                 instructions: str = ""):
        self._tools = {tool.name: tool for tool in tools}
        self._server_info = {"name": "open-motion",
                             "title": "Open-Motion",
                             "version": server_version or "unknown"}
        self._instructions = instructions

    def handle(self, message: Any, headers) -> tuple[int, Optional[dict]]:
        """(HTTP status, response body or None) for one parsed POST body."""
        if (not isinstance(message, dict) or message.get("jsonrpc") != "2.0"
                or not isinstance(message.get("method"), str)):
            return 400, _error(None, INVALID_REQUEST, "Invalid JSON-RPC request")
        if "id" not in message:
            return 202, None      # a notification: nothing here needs acting on
        request_id = message["id"]
        if isinstance(request_id, bool) or not isinstance(request_id, (str, int)):
            return 400, _error(None, INVALID_REQUEST, "Invalid request id")
        try:
            result = self._dispatch(message["method"],
                                    message.get("params", {}), headers)
        except RpcError as exc:
            return exc.status, _error(request_id, exc.code, exc.message, exc.data)
        except Exception:
            logger.exception("MCP request %s failed", message["method"])
            return 500, _error(request_id, INTERNAL_ERROR, "Internal error")
        return 200, {"jsonrpc": "2.0", "id": request_id, "result": result}

    def _dispatch(self, method: str, params: Any, headers) -> dict:
        if not isinstance(params, dict):
            raise RpcError(INVALID_PARAMS, "params must be an object")
        modern = self._check_version(method, params, headers)
        if method == "tools/call":
            result = self._call_tool(params, modern)
        elif method == "tools/list":
            result = {"tools": [t.definition() for t in self._tools.values()]}
            if modern:
                result.update(ttlMs=0, cacheScope="private")
        elif modern and method == "server/discover":
            result = {"supportedVersions": list(SUPPORTED_VERSIONS),
                      "capabilities": {"tools": {}},
                      "instructions": self._instructions,
                      "ttlMs": 0, "cacheScope": "private"}
        elif not modern and method == "initialize":
            asked = params.get("protocolVersion")
            result = {"protocolVersion": (asked if asked in LEGACY_VERSIONS
                                          else LEGACY_VERSIONS[0]),
                      "capabilities": {"tools": {}},
                      "serverInfo": self._server_info,
                      "instructions": self._instructions}
        elif not modern and method == "ping":
            result = {}
        else:
            raise RpcError(METHOD_NOT_FOUND, f"Method not found: {method}",
                           status=404 if modern else 200)
        if modern:
            result["resultType"] = "complete"
            result["_meta"] = {_META_SERVER_INFO: self._server_info}
        return result

    @staticmethod
    def _check_version(method: str, params: dict, headers) -> bool:
        """True for a 2026-07-28 request, False for a handshake-era one."""
        meta = params.get("_meta")
        meta = meta if isinstance(meta, dict) else {}
        in_header = headers.get("MCP-Protocol-Version")
        in_body = meta.get(_META_VERSION)
        if in_body is None and (in_header is None or in_header in LEGACY_VERSIONS
                                or method == "initialize"):
            return False
        if in_body is None:
            if in_header not in SUPPORTED_VERSIONS:
                raise _unsupported(in_header)
            raise RpcError(INVALID_PARAMS, f"_meta is missing {_META_VERSION}")
        if in_header != in_body:
            raise RpcError(HEADER_MISMATCH, "MCP-Protocol-Version header does "
                                            "not match the request body")
        if in_body not in MODERN_VERSIONS:
            raise _unsupported(in_body)
        if not isinstance(meta.get(_META_CAPABILITIES), dict):
            raise RpcError(INVALID_PARAMS,
                           f"_meta is missing {_META_CAPABILITIES}")
        if headers.get("Mcp-Method") != method:
            raise RpcError(HEADER_MISMATCH, "Mcp-Method header does not match "
                                            "the request body")
        if (method == "tools/call"
                and _decode_header(headers.get("Mcp-Name") or "")
                != params.get("name")):
            raise RpcError(HEADER_MISMATCH, "Mcp-Name header does not match "
                                            "the request body")
        return True

    def _call_tool(self, params: dict, modern: bool) -> dict:
        name = params.get("name")
        tool = self._tools.get(name) if isinstance(name, str) else None
        if tool is None:
            raise RpcError(INVALID_PARAMS, f"Unknown tool: {name}",
                           status=400 if modern else 200)
        args = params.get("arguments")
        args = {} if args is None else args
        try:
            if not isinstance(args, dict):
                raise ToolError("arguments must be an object")
            tool.check_arguments(args)
            data = json_safe(tool.handler(**args))
        except ToolError as exc:
            return _tool_text(str(exc), is_error=True)
        except Exception:
            logger.exception("MCP tool %s failed", name)
            return _tool_text(f"{name} failed. The app log has the details.",
                              is_error=True)
        result = _tool_text(json.dumps(data, ensure_ascii=False, allow_nan=False,
                                       separators=(",", ":")))
        result["structuredContent"] = data
        return result


def _unsupported(version: Any) -> RpcError:
    return RpcError(UNSUPPORTED_VERSION, "Unsupported protocol version",
                    {"supported": list(SUPPORTED_VERSIONS), "requested": version})


def _tool_text(text: str, is_error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def _error(request_id, code: int, message: str, data: Any = None) -> dict:
    error = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    out = {"jsonrpc": "2.0", "error": error}
    if request_id is not None:
        out["id"] = request_id
    return out


class _HttpServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    # On Windows SO_REUSEADDR lets two programs share a port, so a second one
    # could answer in our place. Ask for exclusive use there instead.
    allow_reuse_address = sys.platform != "win32"

    def server_bind(self):
        if sys.platform == "win32":
            self.socket.setsockopt(socket.SOL_SOCKET,
                                   socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def handle_error(self, request, client_address):
        # The default prints a traceback to stderr; a client hanging up is
        # routine.
        logger.debug("MCP connection error", exc_info=True)


class McpServer:
    """The HTTP endpoint on its own thread. ``start`` raises OSError when the
    port is taken."""

    def __init__(self, protocol: McpProtocol, token: str, port: int,
                 on_stop: Optional[Callable[[], None]] = None):
        if not token:
            raise ValueError("the MCP server needs an access token")
        self._protocol = protocol
        self._token = token.encode("utf-8")
        self._port = int(port)
        self._on_stop = on_stop
        self._httpd: Optional[_HttpServer] = None

    @property
    def port(self) -> int:
        return self._httpd.server_address[1] if self._httpd else self._port

    @property
    def url(self) -> str:
        return f"http://{HOST}:{self.port}{ENDPOINT}"

    def start(self) -> None:
        owner = self

        class Handler(_Handler):
            server_ref = owner

        self._httpd = _HttpServer((HOST, self._port), Handler)
        threading.Thread(target=self._httpd.serve_forever,
                         kwargs={"poll_interval": 0.1},
                         name="mcp-server", daemon=True).start()
        logger.info("MCP server listening on %s", self.url)

    def stop(self) -> None:
        httpd, self._httpd = self._httpd, None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
            if self._on_stop is not None:
                self._on_stop()
            logger.info("MCP server stopped")

    # ── request checks ───────────────────────────────────────────────────
    def refusal(self, headers) -> Optional[tuple[int, str]]:
        """(status, reason) for a request that may not be served, else None."""
        if not _is_loopback(f"//{headers.get('Host', '')}"):
            return 403, "Host not allowed"
        origin = headers.get("Origin")
        if origin is not None and not _is_loopback(origin):
            return 403, "Origin not allowed"
        scheme, _, given = headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(
                given.strip().encode("utf-8"), self._token):
            return 401, "A valid access token is required"
        return None

    def respond(self, body: bytes, headers) -> tuple[int, Optional[dict]]:
        try:
            message = json.loads(body)
        except (ValueError, RecursionError):
            return 400, _error(None, PARSE_ERROR, "Body is not valid JSON")
        return self._protocol.handle(message, headers)


def _is_loopback(url: str) -> bool:
    try:
        return urlsplit(url).hostname in ("127.0.0.1", "localhost")
    except ValueError:
        return False


class _Handler(BaseHTTPRequestHandler):
    server_ref: McpServer
    protocol_version = "HTTP/1.1"
    server_version = "Open-Motion"
    sys_version = ""
    timeout = SOCKET_TIMEOUT_S

    def do_POST(self):
        refused = self.server_ref.refusal(self.headers)
        if refused is not None:
            return self._refuse(*refused)
        if urlsplit(self.path).path != ENDPOINT:
            return self._refuse(404, "Not found")
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            length = -1
        if length < 0:
            return self._refuse(411, "Content-Length is required")
        if length > MAX_BODY_BYTES:
            return self._refuse(413, "Request too large")
        self._send(*self.server_ref.respond(self.rfile.read(length),
                                            self.headers))

    def _not_allowed(self):
        self._refuse(405, "Method not allowed", {"Allow": "POST"})

    do_GET = do_DELETE = do_PUT = do_PATCH = do_OPTIONS = do_HEAD = _not_allowed

    def _refuse(self, status: int, reason: str, extra: Optional[dict] = None):
        # The body was not read, so the connection cannot be reused.
        self.close_connection = True
        extra = dict(extra or {}, Connection="close")
        if status == 401:
            extra["WWW-Authenticate"] = "Bearer"
        self._send(status, _error(None, INVALID_REQUEST, reason), extra)

    def _send(self, status: int, payload: Optional[dict],
              extra: Optional[dict] = None):
        data = b"" if payload is None else json.dumps(payload).encode("utf-8")
        self.send_response(status)
        for name, value in (extra or {}).items():
            self.send_header(name, value)
        if data:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def log_message(self, format, *args):
        logger.debug("MCP %s", format % args)
