#!/usr/bin/env python3
"""
Antigravity Lifecycle Hook for Honcho (v3 API).

Automatically captures messages exchanged in Antigravity (user and agent)
at the end of each turn (`Stop`) and injects accumulated memory at the start
of new conversations (`SessionStart`).

Features:
- Zero external dependencies (uses only Python 3.10+ standard library).
- Fail-open: exits quickly without blocking Antigravity if Honcho is offline.
- Incremental conversation cursor (`~/.honcho/antigravity_state.json`) to prevent duplicating messages.
- Automatic secret/token redaction and code block collapsing.
- Compatible with environment variables (`HONCHO_*`) and `~/.honcho/config.json`.
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import ipaddress
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

HOST = "antigravity"
PLUGIN_NAME = "antigravity-honcho"
PLUGIN_VERSION = "0.1.0"

DEFAULT_LOCAL_BASE_URL = "http://127.0.0.1:8000"
DEFAULT_CLOUD_BASE_URL = "https://api.honcho.dev"
DEFAULT_BASE_URL = DEFAULT_LOCAL_BASE_URL
DEFAULT_WORKSPACE = "antigravity"
DEFAULT_AI_PEER = "antigravity"

MAX_MESSAGE_CHARS = 6_000
MAX_CODE_BLOCK_LINES = 20
MAX_REPRESENTATION_CHARS = 3_000
MAX_SUMMARY_CHARS = 4_500
BATCH_SIZE = 100
SEMANTIC_MAX_DISTANCE = 0.45

DEFAULT_REASONING_INSTRUCTIONS = (
    "You are observing software engineering and technical problem-solving sessions in Google Antigravity IDE. "
    "Extract ONLY durable, high-value facts about the user: "
    "(1) programming languages, frameworks, libraries, and coding conventions they prefer; "
    "(2) lasting system architecture principles, domain modeling conventions, and persistent shared infrastructure "
    "(e.g., permanent server hostnames, static service IPs/ports, deployment targets); "
    "(3) recurring workflow habits, learning goals, tooling preferences, and standing instructions for agents. "
    "DO NOT extract: "
    "- transient task requests from a single turn (e.g., 'wants to analyze X', 'asked to test Y', 'wants to create a file'); "
    "- changelogs of completed issues/tickets/milestones or granular implementation recaps that already live in Git/summaries; "
    "- screen-specific UI layout tweaks or intermediate implementation steps that may be revised in later iterations; "
    "- temporary debugging hypotheses, ephemeral troubleshooting states, or client/LAN IPs inspected during one-off network checks; "
    "- vague or context-free fragments (e.g., 'has a skill', 'has a private key file'); "
    "- vague relative references lacking standalone context (e.g., 'item 4', 'option B', 'step 2', 'the previous plan'); "
    "- redundant duplicates of already known facts (e.g., repeating the same stack, Docker workflow, or server IP unless changed); "
    "- line-by-line configuration properties (MAC addresses, interface names, boilerplate flags) when a config or log is shared; "
    "- NEVER extract passwords, secrets, tokens, API keys, or credentials of any kind. "
    "Write conclusions concisely in the language predominantly used by the user, keeping peer name capitalization consistent."
)

DEFAULT_PEER_CARD_INSTRUCTIONS = (
    "Maintain a concise developer profile covering: primary tech stack, infrastructure/homelab environment, "
    "coding style and architectural preferences, and preferred communication language. Omit transient tasks and secrets."
)

DEFAULT_DREAM_INSTRUCTIONS = (
    "Consolidate redundant or overly granular explicit observations into concise architectural or preference conclusions. "
    "When a newer decision supersedes an older one (such as UI navigation changes or updated conventions), keep only the latest fact. "
    "Deduplicate repeated facts (such as Docker Compose usage, stack choices, static server IPs, and workspace configurations). "
    "Discard obsolete debugging states, completed ticket changelogs, one-off task prompts, and relative or context-free fragments."
)

DEFAULT_SUMMARY_INSTRUCTIONS = (
    "Maintain an executive summary of the project session focusing on: (1) core architecture and domain model, "
    "(2) current functional state and recent meaningful changes, and (3) open product/engineering decisions or next steps. "
    "Compact older closed issues into a brief baseline rather than listing every historical ticket in full, "
    "and omit resolved environment/network troubleshooting logs, secrets, and credentials."
)

USER_REQUEST_RE = re.compile(
    r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>",
    re.DOTALL,
)

SECRET_RULES: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        "[private key redacted]",
    ),
    (
        re.compile(
            r"\b([\w-]*(?:PASSWORD|PASSWD|PWD|PASSPHRASE|PSK|SECRET|TOKEN|API_?KEY|ACCESS_?KEY|PRIVATE_?KEY|CLIENT_?SECRET|CREDENTIALS?)[\w-]*)"
            r"\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s;|&\"']+)",
            re.IGNORECASE,
        ),
        r"\1=[redacted]",
    ),
    (
        re.compile(
            r"([\"']?\b[\w-]*(?:password|passwd|pwd|passphrase|psk|secret|token|api_?key|access_?key|access_?token|refresh_?token|private_?key|client_?secret)[\w-]*[\"']?\s*:\s*)"
            r"(\"[^\"]+\"|'[^']+')",
            re.IGNORECASE,
        ),
        r"\1\"[redacted]\"",
    ),
    (
        re.compile(
            r"([\"']?\b[\w-]*(?:password|passwd|pwd|passphrase|psk|secret|token|api_?key|access_?key|access_?token|refresh_?token|private_?key|client_?secret)[\w-]*[\"']?[ \t]*:[ \t]*)"
            r"(?!null\b|true\b|false\b|yes\b|no\b|none\b|\[redacted\]|[~{\[\n#'\"])([^\s#,'\"\[\]{}]+)",
            re.IGNORECASE,
        ),
        r"\1[redacted]",
    ),
    (
        re.compile(
            r"(--(?:password|passwd|pwd|passphrase|psk|token|api-?key|access-?token|auth-?token|secret|auth)[= ])"
            r"(?:\"[^\"]*\"|'[^']*'|[^\s;|&\"']+)",
            re.IGNORECASE,
        ),
        r"\1[redacted]",
    ),
    (
        re.compile(
            r"((?:authorization:\s*(?:bearer|basic|token)|x-api-key:|x-auth-token:|x-codeium-csrf-token:)\s*)[^\s\"']+",
            re.IGNORECASE,
        ),
        r"\1[redacted]",
    ),
    (
        re.compile(r"([a-z][a-z0-9+.-]*://[^/\s:@]+:)[^@\s]+@", re.IGNORECASE),
        r"\1[redacted]@",
    ),
    (
        re.compile(
            r"\b(?:hch[_-]?[A-Za-z0-9_-]{16,}|(?:AKIA|ASIA)[0-9A-Z]{16}|sk-[A-Za-z0-9_-]{16,}"
            r"|AIza[0-9A-Za-z_-]{35}|(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
            r"|xox[baprs]-[A-Za-z0-9-]{10,}|glpat-[A-Za-z0-9_-]{20,}|npm_[A-Za-z0-9]{36}"
            r"|pypi-[A-Za-z0-9_-]{32,}|hf_[A-Za-z0-9]{30,}|tskey-[A-Za-z0-9_-]{16,}"
            r"|eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})\b"
        ),
        "[redacted]",
    ),
]

FENCED_CODE_RE = re.compile(r"```[^\n]*\n([\s\S]*?)```")


def log_debug(message: str) -> None:
    if os.environ.get("HONCHO_HOOK_DEBUG"):
        sys.stderr.write(f"[{PLUGIN_NAME}] {redact_secrets(message)}\n")


def sanitize_id(value: str, fallback: str = "default") -> str:
    cleaned = re.sub(r"[^a-z0-9_-]+", "-", value.lower())
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip("-")[:100]
    return cleaned or fallback


def sanitize_explicit_id(value: str, fallback: str = "default") -> str:
    """Sanitize explicit session IDs/prefixes while preserving case for cross-plugin compatibility."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", value.strip())
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip("-")[:100]
    return cleaned or fallback


def _conclusion_fingerprint(text: str) -> str:
    """Normalized content hash used to deduplicate conclusions across SessionStart and PreInvocation."""
    cleaned = re.sub(r"^(?:\[[^\]]+\]\s*)+", "", text.strip())
    cleaned = re.sub(r"^-\s+", "", cleaned).strip().lower()
    cleaned = re.sub(r"\s+", " ", cleaned)
    if not cleaned:
        return ""
    return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:16]


def redact_secrets(text: str) -> str:
    out = text
    for pattern, replacement in SECRET_RULES:
        out = pattern.sub(replacement, out)
    return out


def collapse_code_blocks(text: str, max_lines: int = MAX_CODE_BLOCK_LINES) -> str:
    def _replace(match: re.Match[str]) -> str:
        body = match.group(1)
        line_count = body.count("\n") + 1
        if line_count > max_lines:
            return f"[code block omitted, {line_count} lines]"
        return match.group(0)

    return FENCED_CODE_RE.sub(_replace, text)


def clip(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    truncated = text[:max_chars]
    cutoff = max(
        truncated.rfind("\n\n"),
        truncated.rfind(". "),
        truncated.rfind(".\n"),
    )
    if cutoff > int(max_chars * 0.75):
        return truncated[: cutoff + 1].strip()
    last_space = truncated.rfind(" ")
    if last_space > int(max_chars * 0.75):
        return truncated[:last_space].rstrip() + "…"
    return truncated.rstrip() + "…"


def trim_representation_keep_newest(rep_text: str, max_chars: int) -> str:
    """
    Honcho's `/representation` formats observations in ascending chronological order
    (oldest at the top, newest at the bottom). When the representation exceeds
    `max_chars`, drop the oldest observation lines from the top of each section
    so the most recent conclusions at the bottom are preserved intact.
    """
    text = rep_text.strip()
    if len(text) <= max_chars:
        return text

    sections: list[tuple[str, list[str]]] = []
    current_header = ""
    current_items: list[str] = []

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#"):
            if current_header or current_items:
                sections.append((current_header, current_items))
            current_header = line
            current_items = []
        else:
            current_items.append(line)

    if current_header or current_items:
        sections.append((current_header, current_items))

    def _render(sec_list: list[tuple[str, list[str]]]) -> str:
        blocks: list[str] = []
        for header, items in sec_list:
            if not items:
                continue
            if header:
                blocks.append(f"{header}\n\n" + "\n".join(items))
            else:
                blocks.append("\n".join(items))
        return "\n\n".join(blocks).strip()

    rendered = _render(sections)
    while len(rendered) > max_chars:
        # Drop the oldest item (index 0) from the section with the most items
        best_idx = -1
        best_len = 0
        for idx, (_, items) in enumerate(sections):
            if len(items) > best_len:
                best_len = len(items)
                best_idx = idx
        if best_idx < 0 or best_len <= 1 and sum(len(it) for _, it in sections) <= 1:
            break
        sections[best_idx][1].pop(0)
        rendered = _render(sections)

    return clip(rendered, max_chars) if len(rendered) > max_chars else rendered


class ResolvedConfig:
    def __init__(
        self,
        *,
        enabled: bool,
        base_url: str,
        mcp_url: str | None,
        api_key: str | None,
        workspace: str,
        user_peer: str,
        ai_peer: str,
        session_strategy: str,
        timeout_sec: float,
        custom_instructions: str | None = None,
        cross_project_memory: bool = False,
        sync_workspace_config: bool = True,
        per_turn_recall: bool = True,
        session_prefix: str = HOST,
        sessions_map: dict[str, str] | None = None,
    ) -> None:
        self.enabled = enabled
        self.base_url = base_url.rstrip("/")
        self.mcp_url = mcp_url
        self.api_key = api_key
        self.workspace = sanitize_id(workspace, DEFAULT_WORKSPACE)
        self.user_peer = sanitize_id(user_peer, "user")
        self.ai_peer = sanitize_id(ai_peer, DEFAULT_AI_PEER)
        self.session_strategy = session_strategy
        self.timeout_sec = timeout_sec
        self.custom_instructions = custom_instructions
        self.cross_project_memory = cross_project_memory
        self.sync_workspace_config = sync_workspace_config
        self.per_turn_recall = per_turn_recall
        self.session_prefix = session_prefix
        self.sessions_map = sessions_map or {}


def build_workspace_configuration(custom_instructions: str | None = None) -> dict[str, Any]:
    reasoning_instr = (
        custom_instructions.strip()
        if isinstance(custom_instructions, str) and custom_instructions.strip()
        else DEFAULT_REASONING_INSTRUCTIONS
    )
    return {
        "reasoning": {
            "enabled": True,
            "custom_instructions": reasoning_instr,
        },
        "peer_card": {
            "use": True,
            "create": True,
            "custom_instructions": DEFAULT_PEER_CARD_INSTRUCTIONS,
        },
        "dream": {
            "enabled": True,
            "custom_instructions": DEFAULT_DREAM_INSTRUCTIONS,
        },
        "summary": {
            "enabled": True,
            "custom_instructions": DEFAULT_SUMMARY_INSTRUCTIONS,
        },
    }


def workspace_config_hash(custom_instructions: str | None = None) -> str:
    payload = json.dumps(
        build_workspace_configuration(custom_instructions),
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _default_scheme_for_host(raw_netloc: str) -> str:
    host = raw_netloc.split("/")[0].strip()
    if host.startswith("[") and "]" in host:
        host = host[1 : host.index("]")]
    else:
        host = host.split(":")[0].lower()
    if host in ("localhost", "127.0.0.1", "::1") or host.endswith(".local"):
        return "http"
    try:
        ipaddress.ip_address(host)
        return "http"
    except ValueError:
        return "https"


def normalize_base_url(raw_url: str, fallback_url: str) -> str:
    url = raw_url.strip().rstrip("/")
    if not url:
        return fallback_url
    if "://" not in url:
        url = f"{_default_scheme_for_host(url)}://{url}"
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        log_debug(f"Invalid URL scheme rejected, falling back to {fallback_url}")
        return fallback_url
    clean_path = re.sub(r"/v3/?$", "", parsed.path, flags=re.IGNORECASE).rstrip("/")
    return urllib.parse.urlunparse((parsed.scheme.lower(), parsed.netloc, clean_path, "", "", ""))


def normalize_mcp_url(raw_url: str) -> str | None:
    url = raw_url.strip().rstrip("/")
    if not url:
        return None
    if "://" not in url:
        url = f"{_default_scheme_for_host(url)}://{url}"
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        log_debug("Invalid MCP URL scheme rejected")
        return None
    clean_path = parsed.path.rstrip("/") or "/mcp"
    return urllib.parse.urlunparse((parsed.scheme.lower(), parsed.netloc, clean_path, "", "", ""))


def load_config() -> ResolvedConfig:
    file_cfg: dict[str, Any] = {}
    cfg_path = Path.home() / ".honcho" / "config.json"
    if cfg_path.is_file():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                file_cfg = raw
        except Exception as exc:
            log_debug(f"Falha ao ler {cfg_path}: {exc}")

    hosts = file_cfg.get("hosts") if isinstance(file_cfg.get("hosts"), dict) else {}
    host_cfg = hosts.get(HOST) if isinstance(hosts.get(HOST), dict) else {}

    def pick_str(env_keys: list[str], keys: str | list[str], default: str) -> str:
        for env_key in env_keys:
            val = os.environ.get(env_key)
            if val and val.strip():
                return val.strip()
        cfg_keys = [keys] if isinstance(keys, str) else keys
        for block in (host_cfg, file_cfg):
            for key in cfg_keys:
                val = block.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
        return default

    enabled = True
    env_enabled = os.environ.get("HONCHO_ENABLED")
    if env_enabled is not None:
        enabled = env_enabled.strip().lower() not in ("0", "false", "no", "off")
    else:
        for block in (host_cfg, file_cfg):
            if isinstance(block.get("enabled"), bool):
                enabled = block["enabled"]
                break

    api_key = (os.environ.get("HONCHO_API_KEY") or "").strip() or None
    if not api_key:
        for block in (host_cfg, file_cfg):
            auth = block.get("auth")
            if isinstance(auth, dict):
                if isinstance(auth.get("apiKey"), str) and auth["apiKey"].strip():
                    api_key = auth["apiKey"].strip()
                    break
                oauth = auth.get("oauth")
                if isinstance(oauth, dict) and isinstance(oauth.get("accessToken"), str) and oauth["accessToken"].strip():
                    api_key = oauth["accessToken"].strip()
                    break
            if isinstance(block.get("apiKey"), str) and block["apiKey"].strip():
                api_key = block["apiKey"].strip()
                break

    env_name = pick_str(["HONCHO_ENVIRONMENT"], "environment", "").lower()
    if env_name == "local":
        fallback_url = DEFAULT_LOCAL_BASE_URL
    elif env_name == "demo":
        fallback_url = "https://demo.honcho.dev"
    elif env_name in ("production", "prod", "cloud"):
        fallback_url = DEFAULT_CLOUD_BASE_URL
    else:
        fallback_url = DEFAULT_CLOUD_BASE_URL if api_key else DEFAULT_LOCAL_BASE_URL

    raw_base_url = ""
    for env_key in ("HONCHO_URL", "HONCHO_BASE_URL", "HONCHO_API_URL"):
        env_val = os.environ.get(env_key)
        if env_val and env_val.strip():
            raw_base_url = env_val.strip()
            break
    if not raw_base_url:
        for block in (host_cfg, file_cfg):
            for key in ("baseUrl", "environmentUrl", "endpoint"):
                val = block.get(key)
                if isinstance(val, str) and val.strip():
                    raw_base_url = val.strip()
                    break
                if key == "endpoint" and isinstance(val, dict):
                    nested = val.get("baseUrl")
                    if isinstance(nested, str) and nested.strip():
                        raw_base_url = nested.strip()
                        break
            if raw_base_url:
                break
    if not raw_base_url:
        raw_base_url = fallback_url
    base_url = normalize_base_url(raw_base_url, fallback_url)

    raw_mcp_url = pick_str(["HONCHO_MCP_URL"], ["mcpUrl", "mcpServerUrl"], "")
    mcp_url = normalize_mcp_url(raw_mcp_url) if raw_mcp_url else None

    try:
        default_user = getpass.getuser()
    except Exception:
        default_user = "user"

    workspace = pick_str(["HONCHO_WORKSPACE_ID", "HONCHO_WORKSPACE"], "workspace", DEFAULT_WORKSPACE)
    user_peer = pick_str(["HONCHO_PEER_NAME", "HONCHO_USER_PEER"], "peerName", default_user)
    ai_peer = pick_str(["HONCHO_AI_PEER"], "aiPeer", DEFAULT_AI_PEER)
    session_strategy = pick_str(["HONCHO_SESSION_STRATEGY"], "sessionStrategy", "project").lower()
    raw_custom_instr = pick_str(
        ["HONCHO_CUSTOM_INSTRUCTIONS"],
        ["customInstructions", "reasoningInstructions"],
        "",
    )
    custom_instructions = raw_custom_instr if raw_custom_instr else None

    timeout_sec = 4.0
    env_timeout = os.environ.get("HONCHO_TIMEOUT_SEC")
    if env_timeout:
        try:
            timeout_sec = max(0.5, float(env_timeout))
        except ValueError:
            pass

    cross_project_memory = pick_str(
        ["HONCHO_CROSS_PROJECT", "HONCHO_CROSS_PROJECT_MEMORY"],
        ["crossProjectMemory", "crossProject"],
        "false",
    ).lower() in ("1", "true", "yes", "on")

    # Avoid overwriting shared workspace instructions (e.g. claude_code) unless explicitly opted in.
    default_sync_ws = sanitize_id(workspace, DEFAULT_WORKSPACE) == DEFAULT_WORKSPACE
    sync_ws_env = os.environ.get("HONCHO_SYNC_WORKSPACE_CONFIG")
    if sync_ws_env is not None:
        sync_workspace_config = sync_ws_env.strip().lower() in ("1", "true", "yes", "on")
    else:
        sync_workspace_config = default_sync_ws
        for block in (host_cfg, file_cfg):
            if isinstance(block.get("syncWorkspaceConfig"), bool):
                sync_workspace_config = block["syncWorkspaceConfig"]
                break

    per_turn_recall = True
    ptr_env = os.environ.get("HONCHO_PER_TURN_RECALL")
    if ptr_env is not None:
        per_turn_recall = ptr_env.strip().lower() not in ("0", "false", "no", "off")
    else:
        for block in (host_cfg, file_cfg):
            if isinstance(block.get("perTurnRecall"), bool):
                per_turn_recall = block["perTurnRecall"]
                break

    raw_prefix = HOST
    sp_env = os.environ.get("HONCHO_SESSION_PREFIX")
    if sp_env is not None:
        raw_prefix = sp_env.strip()
    else:
        for block in (host_cfg, file_cfg):
            if isinstance(block.get("sessionPrefix"), str):
                raw_prefix = block["sessionPrefix"].strip()
                break
    raw_prefix = raw_prefix.rstrip("-")
    session_prefix = sanitize_explicit_id(raw_prefix, "") if raw_prefix else ""

    sessions_map: dict[str, str] = {}
    for block in (file_cfg, host_cfg):
        raw_sessions = block.get("sessions")
        if isinstance(raw_sessions, dict):
            for k, v in raw_sessions.items():
                if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip():
                    sessions_map[os.path.normpath(os.path.expanduser(k.strip()))] = v.strip()

    return ResolvedConfig(
        enabled=enabled,
        base_url=base_url,
        mcp_url=mcp_url,
        api_key=api_key,
        workspace=workspace,
        user_peer=user_peer,
        ai_peer=ai_peer,
        session_strategy=session_strategy,
        timeout_sec=timeout_sec,
        custom_instructions=custom_instructions,
        cross_project_memory=cross_project_memory,
        sync_workspace_config=sync_workspace_config,
        per_turn_recall=per_turn_recall,
        session_prefix=session_prefix,
        sessions_map=sessions_map,
    )


def git_origin_slug(root: str) -> str | None:
    try:
        root_path = Path(root)
        if not root_path.is_dir():
            return None
        proc = subprocess.run(
            ["git", "-C", str(root_path), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        if proc.returncode != 0:
            return None
        url = proc.stdout.strip()
        # Strip embedded URL credentials (e.g. https://token@host/... or https://user:pass@host/...)
        url = re.sub(r"^([a-z][a-z0-9+.-]*://)[^@/]+@", r"\1", url, flags=re.IGNORECASE)
        match = re.search(r"[:/]([^/:@]+)/([^/]+?)(?:\.git)?/?$", url)
        if match:
            return f"{sanitize_id(match.group(1))}-{sanitize_id(match.group(2))}"
    except Exception:
        pass
    return None


def resolve_session_id(payload: dict[str, Any], cfg: ResolvedConfig) -> str:
    prefix = f"{cfg.session_prefix}-" if cfg.session_prefix else ""
    conv_id = str(payload.get("conversationId") or "").strip()
    if cfg.session_strategy == "conversation" and conv_id:
        return f"{prefix}{sanitize_id(conv_id, 'session')}"

    workspaces = payload.get("workspacePaths")
    root = ""
    if isinstance(workspaces, list) and workspaces:
        root = str(workspaces[0] or "").strip()
    if not root:
        root = str(payload.get("cwd") or "").strip()

    if root and cfg.sessions_map:
        norm_root = os.path.normpath(os.path.expanduser(root))
        best_match = ""
        best_sid = ""
        for mapped_dir, mapped_sid in cfg.sessions_map.items():
            if norm_root == mapped_dir or norm_root.startswith(mapped_dir + os.sep):
                if len(mapped_dir) > len(best_match):
                    best_match = mapped_dir
                    best_sid = mapped_sid
        if best_sid:
            return sanitize_explicit_id(best_sid, "default")

    if root:
        slug = git_origin_slug(root) or sanitize_id(Path(root).name, "project")
        return f"{prefix}{slug}"

    if conv_id:
        return f"{prefix}{sanitize_id(conv_id[:16], 'session')}"
    return f"{prefix}default"


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        parsed_new = urllib.parse.urlparse(newurl)
        if parsed_new.scheme.lower() not in ("http", "https"):
            raise urllib.error.URLError(f"Blocked redirect to unsupported scheme: {parsed_new.scheme}")
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None:
            parsed_orig = urllib.parse.urlparse(req.full_url)
            cross_origin = parsed_orig.netloc.lower() != parsed_new.netloc.lower()
            downgraded = parsed_orig.scheme.lower() == "https" and parsed_new.scheme.lower() == "http"
            if cross_origin or downgraded:
                new_req.headers.pop("Authorization", None)
                new_req.unredirected_hdrs.pop("Authorization", None)
        return new_req


_SAFE_OPENER = urllib.request.build_opener(_SafeRedirectHandler())


class HonchoRestClient:
    def __init__(self, cfg: ResolvedConfig, model_name: str | None = None) -> None:
        self.cfg = cfg
        self.model_name = model_name

    def _request(
        self,
        method: str,
        path: str,
        body: Any | None = None,
        query: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        url = f"{self.cfg.base_url}{path}"
        if query:
            clean_q = {k: str(v) for k, v in query.items() if v is not None}
            if clean_q:
                url = f"{url}?{urllib.parse.urlencode(clean_q)}"

        headers: dict[str, str] = {
            "Accept": "application/json",
            "User-Agent": f"{PLUGIN_NAME}/{PLUGIN_VERSION}",
            "X-Honcho-Host": HOST,
            "X-Honcho-Plugin": f"{PLUGIN_NAME}/{PLUGIN_VERSION}",
        }
        if self.model_name:
            headers["X-Honcho-Agent-Model"] = self.model_name
        if self.cfg.api_key:
            headers["Authorization"] = f"Bearer {self.cfg.api_key}"

        data: bytes | None = None
        if body is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with _SAFE_OPENER.open(req, timeout=timeout or self.cfg.timeout_sec) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else None

    def health(self) -> bool:
        try:
            self._request("GET", "/health", timeout=2.0)
            return True
        except Exception as exc:
            log_debug(f"Healthcheck falhou: {exc}")
            return False

    def ensure_session_and_peers(self, session_id: str) -> None:
        ws = urllib.parse.quote(self.cfg.workspace, safe="")
        sid = urllib.parse.quote(session_id, safe="")

        # 1. Ensure the workspace exists; only overwrite its configuration if syncWorkspaceConfig is enabled
        if self.cfg.sync_workspace_config:
            default_ws_cfg = build_workspace_configuration(self.cfg.custom_instructions)
            self._request(
                "POST",
                "/v3/workspaces",
                body={"id": self.cfg.workspace, "configuration": default_ws_cfg},
            )
            try:
                self._request(
                    "PUT",
                    f"/v3/workspaces/{ws}",
                    body={"configuration": default_ws_cfg},
                )
            except Exception as exc:
                log_debug(f"Workspace configuration update skipped: {exc}")
        else:
            self._request(
                "POST",
                "/v3/workspaces",
                body={"id": self.cfg.workspace},
            )

        # 2. Garante os peers e a sessão com configuração de observação:
        #    observe_me=True apenas para o usuário humano, focando a memória nele.
        peers_cfg = {
            self.cfg.user_peer: {"observe_me": True, "observe_others": False},
            self.cfg.ai_peer: {"observe_me": False, "observe_others": False},
        }
        self._request(
            "POST",
            f"/v3/workspaces/{ws}/peers",
            body={"id": self.cfg.user_peer, "configuration": {"observe_me": True}},
        )
        self._request(
            "POST",
            f"/v3/workspaces/{ws}/peers",
            body={"id": self.cfg.ai_peer, "configuration": {"observe_me": False}},
        )
        self._request(
            "POST",
            f"/v3/workspaces/{ws}/sessions",
            body={"id": session_id, "peers": peers_cfg},
        )
        # Garante vínculo mesmo se a sessão já existia antes sem os peers
        self._request(
            "POST",
            f"/v3/workspaces/{ws}/sessions/{sid}/peers",
            body=peers_cfg,
        )
        # POST /sessions/{sid}/peers não sobrescreve a config de peers já ativos na sessão;
        # PUT /peers/{peer_id}/config garante que sessões pré-existentes recebam a config.
        for peer_id, p_cfg in peers_cfg.items():
            pid = urllib.parse.quote(peer_id, safe="")
            self._request(
                "PUT",
                f"/v3/workspaces/{ws}/sessions/{sid}/peers/{pid}/config",
                body=p_cfg,
            )

    def add_messages(self, session_id: str, messages: list[dict[str, Any]]) -> int:
        if not messages:
            return 0
        ws = urllib.parse.quote(self.cfg.workspace, safe="")
        sid = urllib.parse.quote(session_id, safe="")
        total = 0
        for idx in range(0, len(messages), BATCH_SIZE):
            chunk = messages[idx : idx + BATCH_SIZE]
            self._request(
                "POST",
                f"/v3/workspaces/{ws}/sessions/{sid}/messages",
                body={"messages": chunk},
            )
            total += len(chunk)
        return total

    def get_peer_context(
        self,
        max_conclusions: int = 12,
        search_query: str | None = None,
    ) -> dict[str, Any] | None:
        ws = urllib.parse.quote(self.cfg.workspace, safe="")
        pid = urllib.parse.quote(self.cfg.user_peer, safe="")
        query: dict[str, Any] = {"max_conclusions": max_conclusions}
        if search_query:
            query["search_query"] = search_query
            query["search_top_k"] = max_conclusions
            query["include_most_frequent"] = "true"
        try:
            res = self._request(
                "GET",
                f"/v3/workspaces/{ws}/peers/{pid}/context",
                query=query,
            )
            return res if isinstance(res, dict) else None
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise

    def get_peer_card(self) -> list[str]:
        ws = urllib.parse.quote(self.cfg.workspace, safe="")
        pid = urllib.parse.quote(self.cfg.user_peer, safe="")
        try:
            res = self._request("GET", f"/v3/workspaces/{ws}/peers/{pid}/card")
            if isinstance(res, dict) and isinstance(res.get("peer_card"), list):
                return [
                    line.strip()
                    for line in res["peer_card"]
                    if isinstance(line, str) and line.strip()
                ]
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                log_debug(f"get_peer_card HTTP error: {exc}")
        except Exception as exc:
            log_debug(f"get_peer_card failed: {exc}")
        return []

    def get_session_representation(self, session_id: str) -> str:
        ws = urllib.parse.quote(self.cfg.workspace, safe="")
        pid = urllib.parse.quote(self.cfg.user_peer, safe="")
        try:
            res = self._request(
                "POST",
                f"/v3/workspaces/{ws}/peers/{pid}/representation",
                body={"session_id": session_id},
            )
            if isinstance(res, dict) and isinstance(res.get("representation"), str):
                return res["representation"].strip()
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                log_debug(f"get_session_representation HTTP error: {exc}")
        except Exception as exc:
            log_debug(f"get_session_representation failed: {exc}")
        return ""

    def list_global_conclusions(self, size: int = 25) -> list[dict[str, Any]]:
        ws = urllib.parse.quote(self.cfg.workspace, safe="")
        try:
            res = self._request(
                "POST",
                f"/v3/workspaces/{ws}/conclusions/list",
                body={
                    "filters": {
                        "observer_id": self.cfg.user_peer,
                        "observed_id": self.cfg.user_peer,
                        "session_id": None,
                    }
                },
                query={"page": 1, "size": size},
            )
            if isinstance(res, dict) and isinstance(res.get("items"), list):
                return [
                    item
                    for item in res["items"]
                    if isinstance(item, dict) and not item.get("session_id")
                ]
        except Exception as exc:
            log_debug(f"list_global_conclusions failed: {exc}")
        return []

    def query_related_conclusions(
        self,
        query: str,
        top_k: int = 6,
        max_distance: float = SEMANTIC_MAX_DISTANCE,
        session_id: str | None = None,
        raise_on_error: bool = False,
    ) -> list[dict[str, Any]]:
        ws = urllib.parse.quote(self.cfg.workspace, safe="")
        filters: dict[str, Any] = {
            "observer_id": self.cfg.user_peer,
            "observed_id": self.cfg.user_peer,
        }
        if session_id:
            filters["session_id"] = session_id
        try:
            res = self._request(
                "POST",
                f"/v3/workspaces/{ws}/conclusions/query",
                body={
                    "query": query,
                    "top_k": top_k,
                    "distance": max_distance,
                    "filters": filters,
                },
            )
            if isinstance(res, list):
                return [item for item in res if isinstance(item, dict)]
        except Exception as exc:
            log_debug(f"query_related_conclusions failed: {exc}")
            if raise_on_error:
                raise
        return []

    def get_session_summaries(self, session_id: str) -> dict[str, Any] | None:
        ws = urllib.parse.quote(self.cfg.workspace, safe="")
        sid = urllib.parse.quote(session_id, safe="")
        try:
            res = self._request("GET", f"/v3/workspaces/{ws}/sessions/{sid}/summaries")
            return res if isinstance(res, dict) else None
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise


def state_file_path() -> Path:
    return Path.home() / ".honcho" / "antigravity_state.json"


def load_state() -> dict[str, Any]:
    default_state: dict[str, Any] = {
        "cursors": {},
        "initialized_sessions": [],
        "workspace_configs": {},
        "recalled_prompts": {},
        "injected_conclusions": {},
    }
    path = state_file_path()
    if not path.is_file():
        return default_state
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("cursors", {})
            data.setdefault("initialized_sessions", [])
            data.setdefault("workspace_configs", {})
            data.setdefault("recalled_prompts", {})
            data.setdefault("injected_conclusions", {})
            return data
    except Exception as exc:
        log_debug(f"Erro ao carregar estado: {exc}")
    return default_state


def save_state(state: dict[str, Any]) -> None:
    path = state_file_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Mantém o arquivo enxuto (últimas 500 conversas)
        cursors = state.get("cursors", {})
        if isinstance(cursors, dict) and len(cursors) > 500:
            keys = list(cursors.keys())[-500:]
            state["cursors"] = {k: cursors[k] for k in keys}
        init_sessions = state.get("initialized_sessions", [])
        if isinstance(init_sessions, list) and len(init_sessions) > 200:
            state["initialized_sessions"] = init_sessions[-200:]
        recalled = state.get("recalled_prompts", {})
        if isinstance(recalled, dict) and len(recalled) > 500:
            keys = list(recalled.keys())[-500:]
            state["recalled_prompts"] = {k: recalled[k] for k in keys}
        injected = state.get("injected_conclusions", {})
        if isinstance(injected, dict):
            if len(injected) > 300:
                keys = list(injected.keys())[-300:]
                injected = {k: injected[k] for k in keys}
            state["injected_conclusions"] = {
                k: (v[-250:] if isinstance(v, list) else [])
                for k, v in injected.items()
            }

        tmp_path = path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        tmp_path.replace(path)
    except Exception as exc:
        log_debug(f"Erro ao salvar estado: {exc}")


def extract_user_prompt(raw_content: str) -> str:
    match = USER_REQUEST_RE.search(raw_content)
    if match:
        return match.group(1).strip()
    return raw_content.strip()


def resolve_transcript_file(transcript_path_str: str) -> Path | None:
    if not transcript_path_str:
        return None
    p = Path(transcript_path_str)
    if p.suffix.lower() != ".jsonl":
        return None
    # Prefere transcript_full.jsonl quando disponível para evitar campos truncados
    full_candidate = p.with_name("transcript_full.jsonl")
    if full_candidate.is_file():
        return full_candidate
    if p.is_file():
        return p
    return None


def extract_new_messages(
    transcript_file: Path,
    last_step_index: int,
    cfg: ResolvedConfig,
    conversation_id: str,
    model_name: str | None,
) -> tuple[list[dict[str, Any]], int]:
    """
    Lê o JSONL do Antigravity e extrai apenas mensagens novas (step_index > last_step_index)
    de entrada explícita do usuário e respostas finais do modelo ao usuário.
    """
    messages: list[dict[str, Any]] = []
    max_step = last_step_index

    with transcript_file.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                step = json.loads(line)
            except json.JSONDecodeError:
                continue

            if not isinstance(step, dict):
                continue
            if step.get("status") != "DONE":
                continue

            step_idx = step.get("step_index")
            if not isinstance(step_idx, int) or step_idx <= last_step_index:
                continue

            source = step.get("source")
            step_type = step.get("type")
            raw_content = step.get("content")
            created_at = step.get("created_at")

            if not isinstance(raw_content, str) or not raw_content.strip():
                max_step = max(max_step, step_idx)
                continue

            peer_id: str | None = None
            cleaned_text = ""

            if source == "USER_EXPLICIT" and step_type == "USER_INPUT":
                peer_id = cfg.user_peer
                cleaned_text = redact_secrets(collapse_code_blocks(extract_user_prompt(raw_content)))
            elif source == "MODEL" and step_type == "PLANNER_RESPONSE":
                peer_id = cfg.ai_peer
                cleaned_text = redact_secrets(collapse_code_blocks(raw_content.strip()))

            if peer_id and cleaned_text:
                meta: dict[str, Any] = {
                    "source": PLUGIN_NAME,
                    "host": HOST,
                    "step_index": step_idx,
                }
                if conversation_id:
                    meta["conversation_id"] = conversation_id
                if model_name and peer_id == cfg.ai_peer:
                    meta["model"] = model_name

                msg_payload: dict[str, Any] = {
                    "peer_id": peer_id,
                    "content": clip(cleaned_text, MAX_MESSAGE_CHARS),
                    "metadata": meta,
                }
                if isinstance(created_at, str) and created_at.strip():
                    msg_payload["created_at"] = created_at.strip()

                messages.append(msg_payload)

            max_step = max(max_step, step_idx)

    return messages, max_step


def _build_project_search_query(
    payload: dict[str, Any],
    session_id: str,
    session_prefix: str = HOST,
) -> str:
    tokens: list[str] = []
    workspaces = payload.get("workspacePaths")
    if isinstance(workspaces, list) and workspaces:
        root = str(workspaces[0] or "").strip()
        if root:
            tokens.append(Path(root).name)
    clean_sid = session_id
    for pref in filter(None, {session_prefix, HOST}):
        clean_sid = re.sub(rf"^{re.escape(pref)}-", "", clean_sid)
    if clean_sid and clean_sid not in tokens:
        tokens.append(clean_sid)
    return " ".join(tokens) or session_id


def handle_session_start(payload: dict[str, Any], cfg: ResolvedConfig) -> dict[str, Any]:
    if not cfg.enabled:
        return {}

    session_id = resolve_session_id(payload, cfg)
    conv_id = str(payload.get("conversationId") or "").strip()
    model_name = payload.get("modelName") if isinstance(payload.get("modelName"), str) else None
    client = HonchoRestClient(cfg, model_name=model_name)

    try:
        state = load_state()
        ws_key = f"{cfg.base_url}|{cfg.workspace}"
        session_key = f"{ws_key}:{session_id}"
        cfg_hash = workspace_config_hash(cfg.custom_instructions)
        ws_configs = state.setdefault("workspace_configs", {})
        need_ws_sync = cfg.sync_workspace_config and ws_configs.get(ws_key) != cfg_hash
        if session_key not in state["initialized_sessions"] or need_ws_sync:
            client.ensure_session_and_peers(session_id)
            if session_key not in state["initialized_sessions"]:
                state["initialized_sessions"].append(session_key)
            if cfg.sync_workspace_config:
                ws_configs[ws_key] = cfg_hash
            save_state(state)

        card_items = client.get_peer_card()
        raw_session_rep = redact_secrets(client.get_session_representation(session_id))
        session_rep = trim_representation_keep_newest(raw_session_rep, MAX_REPRESENTATION_CHARS)
        search_query = _build_project_search_query(payload, session_id, cfg.session_prefix)

        # Conclusões específicas da sessão deste projeto
        project_items = client.query_related_conclusions(
            query=search_query,
            top_k=8,
            session_id=session_id,
        )

        # Conclusões verdadeiramente globais (sem session_id: persona, preferências e infra compartilhada)
        global_items = client.list_global_conclusions(size=25)

        # Cross-project opcional: estritamente delimitado e desligado por padrão para evitar ruído entre repositórios
        cross_items: list[dict[str, Any]] = []
        if cfg.cross_project_memory:
            cross_items = client.query_related_conclusions(
                query=search_query,
                top_k=6,
                max_distance=SEMANTIC_MAX_DISTANCE,
            )

        summaries = client.get_session_summaries(session_id) or {}
    except Exception as exc:
        log_debug(f"SessionStart ignorado (Honcho indisponível): {exc}")
        return {}

    seen_contents: set[str] = set()
    for line in session_rep.splitlines():
        if line.strip().startswith("#"):
            continue
        cleaned = re.sub(r"^\[[^\]]+\]\s*", "", line).strip()
        if cleaned:
            seen_contents.add(cleaned.lower())

    # Extrai conclusões adicionais da própria sessão que não constem na janela recente da representação
    extra_project_lines: list[str] = []
    max_extra_chars = 900
    current_extra_chars = 0
    for item in project_items:
        content = redact_secrets(str(item.get("content") or "").strip())
        if not content or content.lower() in seen_contents:
            continue
        created = str(item.get("created_at") or "")[:19].replace("T", " ")
        prefix = f"[{created}] " if created else "- "
        formatted_line = f"{prefix}{content}"
        if extra_project_lines and current_extra_chars + len(formatted_line) + 1 > max_extra_chars:
            break
        seen_contents.add(content.lower())
        extra_project_lines.append(formatted_line)
        current_extra_chars += len(formatted_line) + 1

    # Conclusões estritamente globais (session_id ausente/None)
    global_lines: list[str] = []
    for item in global_items:
        if item.get("session_id"):
            continue
        content = redact_secrets(str(item.get("content") or "").strip())
        if not content or content.lower() in seen_contents:
            continue
        seen_contents.add(content.lower())
        created = str(item.get("created_at") or "")[:19].replace("T", " ")
        prefix = f"[{created}] " if created else "- "
        global_lines.append(f"{prefix}{content}")
        if len(global_lines) >= 8:
            break

    # Conclusões cross-project (somente de outras sessões, apenas se explicitamente habilitado)
    cross_lines: list[str] = []
    if cfg.cross_project_memory and cross_items:
        for item in cross_items:
            sid = item.get("session_id")
            if not sid or sid == session_id:
                continue
            content = redact_secrets(str(item.get("content") or "").strip())
            if not content or content.lower() in seen_contents:
                continue
            seen_contents.add(content.lower())
            created = str(item.get("created_at") or "")[:19].replace("T", " ")
            prefix = f"[{created}] [{sid}] " if created else f"[{sid}] "
            cross_lines.append(f"{prefix}{content}")
            if len(cross_lines) >= 6:
                break

    long_sum = summaries.get("long_summary") if isinstance(summaries.get("long_summary"), dict) else None
    short_sum = summaries.get("short_summary") if isinstance(summaries.get("short_summary"), dict) else None
    long_text = (
        redact_secrets(long_sum["content"].strip())
        if long_sum and isinstance(long_sum.get("content"), str)
        else ""
    )
    short_text = (
        redact_secrets(short_sum["content"].strip())
        if short_sum and isinstance(short_sum.get("content"), str)
        else ""
    )
    # Prefere long_summary apenas quando cabe inteiro no orçamento; caso contrário,
    # usa short_summary para preservar a síntese completa até o estado mais recente.
    if long_text and len(long_text) <= MAX_SUMMARY_CHARS:
        summary_text = long_text
    elif short_text:
        summary_text = short_text
    else:
        summary_text = long_text

    if extra_project_lines:
        extra_block = "## Project Decisions & Conclusions\n" + "\n".join(extra_project_lines)
        rep_budget = max(1_200, MAX_REPRESENTATION_CHARS - len(extra_block) - 2)
        trimmed_rep = trim_representation_keep_newest(session_rep, rep_budget)
        proj_body = f"{trimmed_rep}\n\n{extra_block}".strip() if trimmed_rep else extra_block
    else:
        proj_body = session_rep

    if not (card_items or proj_body or global_lines or cross_lines or summary_text):
        log_debug(f"No prior memory for {cfg.user_peer} in session {session_id}.")
        return {}

    if conv_id:
        injected_hashes: list[str] = []
        seen_hashes: set[str] = set()
        for source_line in (
            list(card_items)
            + proj_body.splitlines()
            + global_lines
            + cross_lines
        ):
            stripped = source_line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            fp = _conclusion_fingerprint(stripped)
            if fp and fp not in seen_hashes:
                seen_hashes.add(fp)
                injected_hashes.append(fp)
        if injected_hashes:
            latest_state = load_state()
            latest_state.setdefault("injected_conclusions", {})[conv_id] = injected_hashes
            save_state(latest_state)

    parts = [
        f"[Honcho Memory — user: {cfg.user_peer} | workspace: {cfg.workspace} | session: {session_id}]",
        "Consider the notes below as accumulated context from previous sessions (verify against current code if there is conflict).",
        "Automatic capture via hook is active for this conversation.",
    ]
    if card_items:
        parts.append("Peer Card:\n" + "\n".join(f"- {redact_secrets(item)}" for item in card_items))
    if proj_body:
        parts.append(
            f"Project Memory ({session_id}):\n" + clip(proj_body, MAX_REPRESENTATION_CHARS)
        )
    if global_lines:
        parts.append(
            "Global Developer Memory (Preferences & Shared Infra):\n"
            + clip("\n".join(global_lines), MAX_REPRESENTATION_CHARS)
        )
    if cross_lines:
        parts.append(
            "Cross-Project Context (Related Sessions):\n"
            + clip("\n".join(cross_lines), MAX_REPRESENTATION_CHARS)
        )
    if summary_text:
        parts.append("Recent summary for this project:\n" + clip(summary_text, MAX_SUMMARY_CHARS))

    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": "\n\n".join(parts),
                }
            }
        ]
    }


def handle_stop(payload: dict[str, Any], cfg: ResolvedConfig) -> dict[str, Any]:
    # Resposta padrão para permitir que o Antigravity finalize o turno normalmente
    allow_stop = {"decision": "stop"}

    if not cfg.enabled:
        return allow_stop

    transcript_file = resolve_transcript_file(str(payload.get("transcriptPath") or ""))
    conversation_id = str(payload.get("conversationId") or "").strip()
    if not transcript_file or not conversation_id:
        log_debug("transcriptPath ou conversationId ausente no payload.")
        return allow_stop

    state = load_state()
    cursors: dict[str, int] = state.setdefault("cursors", {})
    last_step = int(cursors.get(conversation_id, -1))

    model_name = payload.get("modelName") if isinstance(payload.get("modelName"), str) else None
    messages, new_max_step = extract_new_messages(
        transcript_file=transcript_file,
        last_step_index=last_step,
        cfg=cfg,
        conversation_id=conversation_id,
        model_name=model_name,
    )

    if not messages:
        if new_max_step > last_step:
            cursors[conversation_id] = new_max_step
            save_state(state)
        return allow_stop

    session_id = resolve_session_id(payload, cfg)
    client = HonchoRestClient(cfg, model_name=model_name)
    ws_key = f"{cfg.base_url}|{cfg.workspace}"
    session_key = f"{ws_key}:{session_id}"
    cfg_hash = workspace_config_hash(cfg.custom_instructions)
    ws_configs = state.setdefault("workspace_configs", {})
    need_ws_sync = cfg.sync_workspace_config and ws_configs.get(ws_key) != cfg_hash

    try:
        if session_key not in state.get("initialized_sessions", []) or need_ws_sync:
            client.ensure_session_and_peers(session_id)
            if session_key not in state.setdefault("initialized_sessions", []):
                state["initialized_sessions"].append(session_key)
            if cfg.sync_workspace_config:
                ws_configs[ws_key] = cfg_hash

        try:
            sent = client.add_messages(session_id, messages)
        except urllib.error.HTTPError as http_err:
            if http_err.code == 404:
                client.ensure_session_and_peers(session_id)
                sent = client.add_messages(session_id, messages)
            else:
                raise

        cursors[conversation_id] = new_max_step
        save_state(state)
        log_debug(f"Sincronizadas {sent} mensagens na sessão '{session_id}' (até step {new_max_step}).")
    except Exception as exc:
        # Não avança o cursor em caso de falha de rede: na próxima execução ele recupera!
        log_debug(f"Falha ao enviar mensagens ao Honcho (será tentado novamente no próximo turno): {exc}")

    return allow_stop


def _is_meaningful_recall_query(text: str) -> bool:
    """Skip short conversational acknowledgements that carry no semantic search signal."""
    if len(text) < 18:
        return False
    words = re.findall(r"\w+", text, flags=re.UNICODE)
    return any(len(w) >= 5 for w in words)


def handle_pre_invocation(payload: dict[str, Any], cfg: ResolvedConfig) -> dict[str, Any]:
    """Query-driven per-turn memory recall using `lastUserInput` (once per turn, unseen facts only)."""
    inv_num = payload.get("invocationNum")
    if isinstance(inv_num, int) and inv_num > 0:
        return {}

    if not cfg.enabled or not cfg.per_turn_recall:
        return {}

    raw_prompt = str(payload.get("lastUserInput") or "").strip()
    prompt = collapse_code_blocks(extract_user_prompt(raw_prompt), max_lines=6).strip()
    if not _is_meaningful_recall_query(prompt):
        return {}

    conv_id = str(payload.get("conversationId") or "").strip()
    prompt_hash = hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]
    state = load_state()
    recalled: dict[str, str] = state.setdefault("recalled_prompts", {})
    if conv_id and recalled.get(conv_id) == prompt_hash:
        return {}

    session_id = resolve_session_id(payload, cfg)
    model_name = payload.get("modelName") if isinstance(payload.get("modelName"), str) else None
    client = HonchoRestClient(cfg, model_name=model_name)

    try:
        items = client.query_related_conclusions(
            query=clip(prompt, 500),
            top_k=5,
            max_distance=SEMANTIC_MAX_DISTANCE,
            session_id=None if cfg.cross_project_memory else session_id,
            raise_on_error=True,
        )
    except Exception as exc:
        log_debug(f"PreInvocation recall skipped (Honcho unavailable): {exc}")
        return {}

    injected_map: dict[str, list[str]] = state.setdefault("injected_conclusions", {})
    existing_hashes = list(injected_map.get(conv_id) or []) if conv_id else []
    seen_hashes: set[str] = set(existing_hashes)

    lines: list[str] = []
    for item in items:
        content = redact_secrets(str(item.get("content") or "").strip())
        if not content:
            continue
        fp = _conclusion_fingerprint(content)
        if not fp or fp in seen_hashes:
            continue
        seen_hashes.add(fp)
        existing_hashes.append(fp)
        sid = str(item.get("session_id") or "").strip()
        prefix = f"[{sid}] " if (cfg.cross_project_memory and sid and sid != session_id) else ""
        lines.append(f"- {prefix}{content}")
        if len(lines) >= 5:
            break

    if conv_id:
        recalled[conv_id] = prompt_hash
        if lines:
            injected_map[conv_id] = existing_hashes
        save_state(state)

    if not lines:
        return {}

    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": (
                        f"[Honcho Recall — session: {session_id}]\n"
                        + "\n".join(lines)
                    )
                }
            }
        ]
    }


def detect_event(payload: dict[str, Any], explicit_event: str | None) -> str:
    if explicit_event and explicit_event != "auto":
        return explicit_event
    hook_name = str(payload.get("hookEventName") or "").strip()
    if hook_name == "PreInvocation":
        return "pre-invocation"
    if hook_name == "Stop" or "terminationReason" in payload or "executionNum" in payload:
        return "stop"
    return "session-start"


def check_mcp_health(mcp_url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(mcp_url)
        health_url = urllib.parse.urlunparse((parsed.scheme, parsed.netloc, "/health", "", "", ""))
        req = urllib.request.Request(
            health_url,
            headers={"Accept": "application/json", "User-Agent": f"{PLUGIN_NAME}/{PLUGIN_VERSION}"},
            method="GET",
        )
        with _SAFE_OPENER.open(req, timeout=2.0) as resp:
            return 200 <= resp.status < 300
    except Exception as exc:
        log_debug(f"MCP healthcheck falhou: {exc}")
        return False


def run_self_test(cfg: ResolvedConfig, sample_transcript: str | None) -> int:
    print("=== Antigravity <-> Honcho Diagnostics ===")
    print(f"Active (enabled)  : {cfg.enabled}")
    print(f"Honcho Base URL   : {redact_secrets(cfg.base_url)}")
    print(f"Honcho MCP URL    : {redact_secrets(cfg.mcp_url) if cfg.mcp_url else '(built-in REST bridge)'}")
    print(f"Auth Configured   : {'YES (Bearer token)' if cfg.api_key else 'NO (unauthenticated)'}")
    print(f"Workspace ID      : {cfg.workspace}")
    print(f"Sync WS Config    : {cfg.sync_workspace_config}")
    print(f"User Peer         : {cfg.user_peer}")
    print(f"Agent Peer        : {cfg.ai_peer}")
    print(f"Session Strategy  : {cfg.session_strategy}")
    print(f"Session Prefix    : {cfg.session_prefix or '(none)'}")
    print(f"Per-Turn Recall   : {cfg.per_turn_recall}")
    print(f"State File        : {state_file_path()}")

    client = HonchoRestClient(cfg)
    healthy = client.health()
    print(f"API Server Online : {'YES' if healthy else 'NO (verify if container/API is running)'}")
    if cfg.mcp_url:
        mcp_ok = check_mcp_health(cfg.mcp_url)
        print(f"MCP Server Online : {'YES' if mcp_ok else 'NO (verify if MCP container is running)'}")

    if sample_transcript:
        t_file = resolve_transcript_file(sample_transcript)
        if not t_file:
            print(f"\nTranscript file not found: {sample_transcript}")
            return 1
        msgs, max_step = extract_new_messages(
            transcript_file=t_file,
            last_step_index=-1,
            cfg=cfg,
            conversation_id="test-conv",
            model_name="test-model",
        )
        print(f"\nTest run ({t_file.name}): {len(msgs)} messages extracted (up to step {max_step}).")
        for idx, m in enumerate(msgs[:4], 1):
            preview = m["content"].replace("\n", " ")[:90]
            print(f"  {idx}. [{m['peer_id']}] {preview}...")

    return 0


def main() -> int:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="Honcho memory hook for Antigravity")
    parser.add_argument(
        "--event",
        choices=["auto", "session-start", "pre-invocation", "stop"],
        default="auto",
        help="Antigravity lifecycle event type (default: auto)",
    )
    parser.add_argument(
        "--test",
        action="store_true",
        help="Run configuration and connectivity diagnostics with Honcho",
    )
    parser.add_argument(
        "--transcript",
        help="Optional path to a transcript.jsonl to test extraction with --test",
    )
    args = parser.parse_args()

    if args.test:
        return run_self_test(load_config(), args.transcript)

    raw_stdin = ""
    if not sys.stdin.isatty():
        try:
            raw_stdin = sys.stdin.read()
        except Exception:
            raw_stdin = ""

    payload: dict[str, Any] = {}
    if raw_stdin.strip():
        try:
            parsed = json.loads(raw_stdin)
            if isinstance(parsed, dict):
                payload = parsed
        except json.JSONDecodeError:
            pass

    event = detect_event(payload, args.event)
    inv_num = payload.get("invocationNum")
    if event == "pre-invocation" and isinstance(inv_num, int) and inv_num > 0:
        sys.stdout.write("{}\n")
        sys.stdout.flush()
        return 0

    cfg = load_config()
    if event == "stop":
        result = handle_stop(payload, cfg)
    elif event == "pre-invocation":
        result = handle_pre_invocation(payload, cfg)
    else:
        result = handle_session_start(payload, cfg)

    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
