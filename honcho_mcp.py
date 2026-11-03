#!/usr/bin/env python3
"""
Local stdio MCP server for the Honcho plugin in Antigravity.

Communicates directly with the Honcho v3 API (e.g. http://127.0.0.1:8000) using
only Python standard library modules, sharing the same configuration as
`honcho_hook.py` (`~/.honcho/config.json` and `HONCHO_*` environment variables).

Benefit: starts up instantly even if the Honcho Docker container is not yet
running when Antigravity opens.
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from honcho_hook import (  # noqa: E402
    PLUGIN_NAME,
    PLUGIN_VERSION,
    HonchoRestClient,
    ResolvedConfig,
    _SAFE_OPENER,
    load_config,
    log_debug,
    redact_secrets,
    sanitize_id,
)

SUPPORTED_PROTOCOLS = ("2025-03-26", "2024-11-05")
MAX_RPC_BODY_BYTES = 10 * 1024 * 1024

TOOLS: list[dict[str, Any]] = [
    {
        "name": "get_peer_context",
        "description": (
            "Returns the Peer Card and consolidated Representation that Honcho has learned "
            "about the user (or another peer). Use at the start of tasks or when reviewing preferences."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "peer_id": {
                    "type": "string",
                    "description": "Peer ID (optional; defaults to configured user peer).",
                },
                "search_query": {
                    "type": "string",
                    "description": "Optional semantic filter to focus the representation on a specific topic.",
                },
                "max_conclusions": {
                    "type": "integer",
                    "description": "Maximum number of conclusions to include (1-100, default: 20).",
                },
            },
        },
    },
    {
        "name": "chat",
        "description": (
            "Ask a natural language question to Honcho's dialectic reasoning agent about the user "
            "(e.g., 'What are the user's architectural and tool preferences?')."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Natural language question.",
                },
                "peer_id": {
                    "type": "string",
                    "description": "Queried peer ID (optional; defaults to user peer).",
                },
                "session_id": {
                    "type": "string",
                    "description": "Optional: restrict the answer to a specific session.",
                },
                "reasoning_level": {
                    "type": "string",
                    "enum": ["minimal", "low", "medium", "high", "max"],
                    "description": "Reasoning depth level (default: low).",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "workspace_chat",
        "description": (
            "Ask a cross-cutting question across the entire Honcho workspace (spanning multiple projects/sessions)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Natural language question about the workspace/projects.",
                },
                "reasoning_level": {
                    "type": "string",
                    "enum": ["minimal", "low", "medium", "high", "max"],
                    "description": "Reasoning depth level (default: low).",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "search",
        "description": (
            "Hybrid search (semantic + keywords) across stored messages from previous conversations."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search query or term to find in past conversations.",
                },
                "session_id": {
                    "type": "string",
                    "description": "Optional: filter only within a specific session.",
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of messages returned (1-50, default: 10).",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "query_conclusions",
        "description": (
            "Semantic search across conclusions/facts derived by Honcho about the user."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Semantic query (e.g., 'code style', 'database preferences').",
                },
                "top_k": {
                    "type": "integer",
                    "description": "Maximum number of conclusions (1-50, default: 10).",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "list_conclusions",
        "description": "List the most recent conclusions extracted about the user.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "size": {
                    "type": "integer",
                    "description": "Number of items per page (1-100, default: 20).",
                },
                "session_id": {
                    "type": "string",
                    "description": "Optional: list only conclusions linked to this session.",
                },
            },
        },
    },
    {
        "name": "create_conclusions",
        "description": (
            "Immediately saves one or more durable conclusions/preferences about the user in Honcho."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "conclusions": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of concise, self-contained facts or preferences to memorize.",
                },
                "session_id": {
                    "type": "string",
                    "description": "Optional: session ID where the preference originated.",
                },
            },
            "required": ["conclusions"],
        },
    },
]


def _text_result(payload: Any, is_error: bool = False) -> dict[str, Any]:
    if isinstance(payload, str):
        text = redact_secrets(payload)
    else:
        text = redact_secrets(json.dumps(payload, indent=2, ensure_ascii=False))
    return {
        "content": [{"type": "text", "text": text}],
        "isError": is_error,
    }


def dispatch_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    cfg = load_config()
    client = HonchoRestClient(cfg)
    ws = urllib.parse.quote(cfg.workspace, safe="")

    try:
        # Garante workspace ativo antes de operações de escrita/consulta
        client._request("POST", "/v3/workspaces", body={"id": cfg.workspace}, timeout=5.0)

        if name == "get_peer_context":
            peer_id = sanitize_id(str(args.get("peer_id") or cfg.user_peer), cfg.user_peer)
            pid = urllib.parse.quote(peer_id, safe="")
            max_conc = max(1, min(100, int(args.get("max_conclusions") or 20)))
            query: dict[str, Any] = {
                "max_conclusions": max_conc,
            }
            if args.get("search_query"):
                query["search_query"] = str(args["search_query"])
            try:
                res = client._request("GET", f"/v3/workspaces/{ws}/peers/{pid}/context", query=query, timeout=15.0)
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    return _text_result({"peer_id": peer_id, "peer_card": [], "representation": ""})
                raise
            return _text_result(res)

        if name == "chat":
            peer_id = sanitize_id(str(args.get("peer_id") or cfg.user_peer), cfg.user_peer)
            pid = urllib.parse.quote(peer_id, safe="")
            body: dict[str, Any] = {
                "query": str(args["query"]),
                "stream": False,
            }
            if args.get("session_id"):
                body["session_id"] = str(args["session_id"])
            if args.get("reasoning_level"):
                body["reasoning_level"] = str(args["reasoning_level"])
            res = client._request("POST", f"/v3/workspaces/{ws}/peers/{pid}/chat", body=body, timeout=120.0)
            return _text_result(res)

        if name == "workspace_chat":
            body = {
                "query": str(args["query"]),
                "stream": False,
            }
            if args.get("reasoning_level"):
                body["reasoning_level"] = str(args["reasoning_level"])
            res = client._request("POST", f"/v3/workspaces/{ws}/chat", body=body, timeout=120.0)
            return _text_result(res)

        if name == "search":
            limit = max(1, min(50, int(args.get("limit") or 10)))
            body = {"query": str(args["query"]), "limit": limit}
            session_id = args.get("session_id")
            if session_id:
                sid = urllib.parse.quote(str(session_id), safe="")
                path = f"/v3/workspaces/{ws}/sessions/{sid}/search"
            else:
                path = f"/v3/workspaces/{ws}/search"
            res = client._request("POST", path, body=body, timeout=20.0)
            return _text_result(res)

        if name == "query_conclusions":
            top_k = max(1, min(50, int(args.get("top_k") or 10)))
            body = {
                "query": str(args["query"]),
                "top_k": top_k,
                "filters": {
                    "observer_id": cfg.user_peer,
                    "observed_id": cfg.user_peer,
                },
            }
            res = client._request("POST", f"/v3/workspaces/{ws}/conclusions/query", body=body, timeout=20.0)
            return _text_result(res)

        if name == "list_conclusions":
            size = max(1, min(100, int(args.get("size") or 20)))
            filters: dict[str, Any] = {
                "observer_id": cfg.user_peer,
                "observed_id": cfg.user_peer,
            }
            if args.get("session_id"):
                filters["session_id"] = str(args["session_id"])
            res = client._request(
                "POST",
                f"/v3/workspaces/{ws}/conclusions/list",
                body={"filters": filters},
                query={"page": 1, "size": size},
                timeout=15.0,
            )
            return _text_result(res)

        if name == "create_conclusions":
            raw_items = args.get("conclusions") or []
            if not isinstance(raw_items, list) or not raw_items:
                return _text_result("The 'conclusions' list cannot be empty.", is_error=True)

            # Ensure user peer exists before creating conclusions
            client._request("POST", f"/v3/workspaces/{ws}/peers", body={"id": cfg.user_peer}, timeout=10.0)

            session_id = str(args["session_id"]).strip() if args.get("session_id") else None
            items_payload: list[dict[str, Any]] = []
            for item in raw_items:
                text = redact_secrets(str(item).strip())
                if not text:
                    continue
                entry: dict[str, Any] = {
                    "observer_id": cfg.user_peer,
                    "observed_id": cfg.user_peer,
                    "content": text,
                }
                if session_id:
                    entry["session_id"] = session_id
                items_payload.append(entry)

            res = client._request(
                "POST",
                f"/v3/workspaces/{ws}/conclusions",
                body={"conclusions": items_payload},
                timeout=20.0,
            )
            return _text_result(res)

        return _text_result(f"Unknown tool: {name}", is_error=True)

    except urllib.error.HTTPError as http_err:
        detail = ""
        try:
            detail = http_err.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        safe_url = redact_secrets(cfg.base_url)
        safe_detail = redact_secrets(detail or str(http_err.reason))
        return _text_result(
            f"Honcho HTTP error {http_err.code} ({safe_url}): {safe_detail}",
            is_error=True,
        )
    except Exception as exc:
        safe_url = redact_secrets(cfg.base_url)
        safe_exc = redact_secrets(str(exc))
        return _text_result(
            f"Unable to connect to Honcho at {safe_url}. "
            f"Ensure the server is running. Details: {safe_exc}",
            is_error=True,
        )


_PEER_DEFAULT_TOOLS = frozenset(
    {
        "get_peer_context",
        "chat",
        "get_peer_card",
        "set_peer_card",
        "get_representation",
        "list_conclusions",
        "query_conclusions",
        "create_conclusions",
        "delete_conclusion",
        "schedule_dream",
    }
)
_TARGET_PEER_DEFAULT_TOOLS = frozenset({"create_conclusions", "delete_conclusion"})


def _parse_mcp_http_body(raw_text: str, content_type: str, expected_id: Any = None) -> dict[str, Any] | None:
    stripped = raw_text.strip()
    if not stripped:
        return None
    if "text/event-stream" in content_type.lower():
        last_msg: dict[str, Any] | None = None
        for line in stripped.splitlines():
            if not line.startswith("data:"):
                continue
            data_str = line[5:].strip()
            if not data_str:
                continue
            try:
                parsed = json.loads(data_str)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                last_msg = parsed
                if expected_id is not None and parsed.get("id") == expected_id:
                    return parsed
        return last_msg
    parsed = json.loads(stripped)
    return parsed if isinstance(parsed, dict) else None


class RemoteMcpProxy:
    """Bridges Antigravity stdio MCP to a remote Streamable HTTP Honcho MCP server."""

    def __init__(self) -> None:
        self.mcp_url: str | None = None
        self.workspace: str | None = None
        self.auth_token: str | None = None
        self.session_id: str | None = None
        self.protocol_version: str = SUPPORTED_PROTOCOLS[0]
        self.client_info: dict[str, Any] = {"name": "antigravity", "version": PLUGIN_VERSION}

    def _sync_target(self, cfg: ResolvedConfig) -> None:
        token = cfg.api_key or "local"
        if (
            self.mcp_url != cfg.mcp_url
            or self.workspace != cfg.workspace
            or self.auth_token != token
        ):
            self.mcp_url = cfg.mcp_url
            self.workspace = cfg.workspace
            self.auth_token = token
            self.session_id = None

    def _post(
        self,
        cfg: ResolvedConfig,
        payload: dict[str, Any],
        *,
        timeout: float,
        include_session: bool = True,
    ) -> tuple[int, dict[str, str], dict[str, Any] | None]:
        self._sync_target(cfg)
        assert cfg.mcp_url is not None
        headers: dict[str, str] = {
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json, text/event-stream",
            "User-Agent": f"{PLUGIN_NAME}/{PLUGIN_VERSION}",
            "X-Honcho-Plugin": f"{PLUGIN_NAME}/{PLUGIN_VERSION}",
            "X-Honcho-Workspace-ID": cfg.workspace,
            "Authorization": f"Bearer {cfg.api_key or 'local'}",
        }
        if include_session and self.session_id:
            headers["mcp-session-id"] = self.session_id

        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(cfg.mcp_url, data=data, headers=headers, method="POST")
        with _SAFE_OPENER.open(req, timeout=timeout) as resp:
            status = resp.status
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            raw = resp.read().decode("utf-8", errors="replace")
            content_type = resp_headers.get("content-type", "application/json")
            body = _parse_mcp_http_body(raw, content_type, expected_id=payload.get("id"))
            return status, resp_headers, body

    def initialize(self, cfg: ResolvedConfig, req_id: Any, params: dict[str, Any]) -> dict[str, Any]:
        client_proto = str(params.get("protocolVersion") or "")
        if client_proto in SUPPORTED_PROTOCOLS:
            self.protocol_version = client_proto
        if isinstance(params.get("clientInfo"), dict):
            self.client_info = params["clientInfo"]

        init_payload = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "initialize",
            "params": {
                "protocolVersion": self.protocol_version,
                "capabilities": params.get("capabilities") if isinstance(params.get("capabilities"), dict) else {},
                "clientInfo": self.client_info,
            },
        }
        _, resp_headers, body = self._post(cfg, init_payload, timeout=5.0, include_session=False)
        sid = resp_headers.get("mcp-session-id")
        if sid:
            self.session_id = sid.strip()
        if isinstance(body, dict) and "result" in body:
            res = dict(body["result"]) if isinstance(body["result"], dict) else {}
            res["protocolVersion"] = self.protocol_version
            return {"jsonrpc": "2.0", "id": req_id, "result": res}
        raise RuntimeError("Invalid initialize response from remote MCP server")

    def _ensure_session(self, cfg: ResolvedConfig) -> None:
        self._sync_target(cfg)
        if self.session_id:
            return
        self.initialize(
            cfg,
            "honcho-auto-init",
            {"protocolVersion": self.protocol_version, "capabilities": {}, "clientInfo": self.client_info},
        )
        try:
            self._post(
                cfg,
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                timeout=3.0,
                include_session=True,
            )
        except Exception:
            pass

    def forward_notification(self, cfg: ResolvedConfig, msg: dict[str, Any]) -> None:
        self._sync_target(cfg)
        if not self.session_id:
            return
        try:
            self._post(cfg, msg, timeout=3.0, include_session=True)
        except Exception as exc:
            log_debug(f"Notification forward ignored: {exc}")

    def _request_with_reinit(
        self,
        cfg: ResolvedConfig,
        payload: dict[str, Any],
        *,
        timeout: float,
    ) -> dict[str, Any]:
        self._ensure_session(cfg)
        try:
            _, _, body = self._post(cfg, payload, timeout=timeout, include_session=True)
        except urllib.error.HTTPError as http_err:
            if http_err.code == 404:
                self.session_id = None
                self._ensure_session(cfg)
                _, _, body = self._post(cfg, payload, timeout=timeout, include_session=True)
            else:
                raise
        if isinstance(body, dict):
            return body
        raise RuntimeError("Empty JSON-RPC response from remote MCP server")

    def list_tools(self, cfg: ResolvedConfig, req_id: Any) -> dict[str, Any]:
        body = self._request_with_reinit(
            cfg,
            {"jsonrpc": "2.0", "id": req_id, "method": "tools/list", "params": {}},
            timeout=10.0,
        )
        if "result" in body and isinstance(body["result"], dict):
            tools = body["result"].get("tools")
            if isinstance(tools, list):
                adapted: list[dict[str, Any]] = []
                for tool in tools:
                    if not isinstance(tool, dict):
                        continue
                    t_copy = dict(tool)
                    t_name = str(t_copy.get("name") or "")
                    schema = t_copy.get("inputSchema")
                    if isinstance(schema, dict) and isinstance(schema.get("required"), list):
                        s_copy = dict(schema)
                        req_fields = list(schema["required"])
                        if t_name in _PEER_DEFAULT_TOOLS and "peer_id" in req_fields:
                            req_fields.remove("peer_id")
                        if t_name in _TARGET_PEER_DEFAULT_TOOLS and "target_peer_id" in req_fields:
                            req_fields.remove("target_peer_id")
                        s_copy["required"] = req_fields
                        t_copy["inputSchema"] = s_copy
                    adapted.append(t_copy)
                return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": adapted}}
        return {"jsonrpc": "2.0", "id": req_id, "result": body.get("result", {"tools": TOOLS})}

    def call_tool(self, cfg: ResolvedConfig, req_id: Any, name: str, args: dict[str, Any]) -> dict[str, Any]:
        call_args = dict(args)
        if name in _PEER_DEFAULT_TOOLS and not str(call_args.get("peer_id") or "").strip():
            call_args["peer_id"] = cfg.user_peer
        if name in _TARGET_PEER_DEFAULT_TOOLS and not str(call_args.get("target_peer_id") or "").strip():
            call_args["target_peer_id"] = cfg.user_peer

        if name == "create_conclusions" and isinstance(call_args.get("conclusions"), list):
            call_args["conclusions"] = [
                redact_secrets(str(item).strip())
                for item in call_args["conclusions"]
                if redact_secrets(str(item).strip())
            ]
        elif name == "add_messages_to_session" and isinstance(call_args.get("messages"), list):
            cleaned_msgs = []
            for m in call_args["messages"]:
                if isinstance(m, dict):
                    m_copy = dict(m)
                    if "content" in m_copy:
                        m_copy["content"] = redact_secrets(str(m_copy["content"]))
                    cleaned_msgs.append(m_copy)
            call_args["messages"] = cleaned_msgs

        try:
            body = self._request_with_reinit(
                cfg,
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": call_args},
                },
                timeout=120.0,
            )
            if "error" in body:
                return {"jsonrpc": "2.0", "id": req_id, "error": body["error"]}
            res_obj = body.get("result", _text_result(""))
            if isinstance(res_obj, dict) and isinstance(res_obj.get("content"), list):
                cleaned_content = []
                for item in res_obj["content"]:
                    if isinstance(item, dict) and isinstance(item.get("text"), str):
                        item_copy = dict(item)
                        item_copy["text"] = redact_secrets(item_copy["text"])
                        cleaned_content.append(item_copy)
                    else:
                        cleaned_content.append(item)
                res_obj = dict(res_obj)
                res_obj["content"] = cleaned_content
            return {"jsonrpc": "2.0", "id": req_id, "result": res_obj}
        except urllib.error.HTTPError as http_err:
            detail = ""
            try:
                detail = http_err.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            safe_url = redact_secrets(cfg.mcp_url or "")
            safe_detail = redact_secrets(detail or str(http_err.reason))
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": _text_result(
                    f"Honcho MCP HTTP error {http_err.code} ({safe_url}): {safe_detail}",
                    is_error=True,
                ),
            }
        except Exception as exc:
            safe_url = redact_secrets(cfg.mcp_url or "")
            safe_exc = redact_secrets(str(exc))
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": _text_result(
                    f"Unable to connect to Honcho MCP at {safe_url}. "
                    f"Ensure the MCP server is running. Details: {safe_exc}",
                    is_error=True,
                ),
            }


_REMOTE_PROXY = RemoteMcpProxy()


def handle_rpc(msg: dict[str, Any]) -> dict[str, Any] | None:
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
    cfg = load_config()

    # Notificações JSON-RPC não possuem "id" e não devem gerar resposta
    if req_id is None:
        if cfg.mcp_url:
            _REMOTE_PROXY.forward_notification(cfg, msg)
        return None

    if method == "initialize":
        if cfg.mcp_url:
            try:
                return _REMOTE_PROXY.initialize(cfg, req_id, params)
            except Exception as exc:
                log_debug(f"Remote MCP initialize fallback (offline at boot): {exc}")
        client_proto = str(params.get("protocolVersion") or "")
        proto = client_proto if client_proto in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0]
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": proto,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "honcho", "version": PLUGIN_VERSION},
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        if cfg.mcp_url:
            try:
                return _REMOTE_PROXY.list_tools(cfg, req_id)
            except Exception as exc:
                log_debug(f"Remote MCP tools/list fallback: {exc}")
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

    if method == "tools/call":
        tool_name = str(params.get("name") or "")
        tool_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        if cfg.mcp_url:
            return _REMOTE_PROXY.call_tool(cfg, req_id, tool_name, tool_args)
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": dispatch_tool(tool_name, tool_args),
        }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def main() -> int:
    in_buf = sys.stdin.buffer
    out_buf = sys.stdout.buffer

    while True:
        line = in_buf.readline()
        if not line:
            break

        stripped = line.strip()
        if not stripped:
            continue

        # Suporta tanto JSON-lines (padrão MCP Stdio) quanto framing Content-Length
        use_content_length = False
        if stripped.lower().startswith(b"content-length:"):
            use_content_length = True
            try:
                length = int(stripped.split(b":", 1)[1].strip())
            except ValueError:
                continue
            while True:
                hdr = in_buf.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            if length < 0 or length > MAX_RPC_BODY_BYTES:
                continue
            raw_body = in_buf.read(length)
        else:
            if len(stripped) > MAX_RPC_BODY_BYTES:
                continue
            raw_body = stripped

        try:
            msg = json.loads(raw_body.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            continue

        if not isinstance(msg, dict):
            continue

        resp = handle_rpc(msg)
        if resp is not None:
            encoded = json.dumps(resp, ensure_ascii=False).encode("utf-8")
            if use_content_length:
                out_buf.write(f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii") + encoded)
            else:
                out_buf.write(encoded + b"\n")
            out_buf.flush()

    return 0


if __name__ == "__main__":
    sys.exit(main())
