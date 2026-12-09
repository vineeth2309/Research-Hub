"""What a runner can tell people about an agent: which model and thinking level its last turn ran on, how full its
context is, and which models and levels its tool can switch to.

Each tool already records this; nothing here asks a model anything:

- Claude Code: the session transcript ``~/.claude/projects/*/<session>.jsonl`` (model and tokens of each reply) and
  the turn's own result (the model's context window).
- Codex: the session file ``~/.codex/sessions/**/rollout-*-<thread>.jsonl`` (model, thinking level, tokens of the
  last request, context window) and ``~/.codex/models_cache.json`` (models and the levels each supports).
- Gemini CLI: the chat file ``~/.gemini/tmp/*/chats/session-*-<id8>.jsonl`` (model and tokens of each reply) and
  ``gemini --list-models`` (models and their context windows).
"""

from __future__ import annotations

import glob
import json
import os
import re
import socket
import subprocess
from pathlib import Path

CLAUDE_MODELS = ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-fable-5-2")
CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
TAIL = 4 * 1024 * 1024  # read at most the last 4 MB of a session file: the newest entries are at the end


def machine() -> str:
    return socket.gethostname()


def _home(*parts) -> str:
    return os.path.join(os.path.expanduser("~"), *parts)


def _tail_lines(path: str) -> list[dict]:
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - TAIL))
            data = f.read().decode("utf-8", "replace")
    except OSError:
        return []
    lines = data.splitlines()[1:] if size > TAIL else data.splitlines()  # the first line may be cut
    out = []
    for line in lines:
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _newest(pattern: str) -> str | None:
    found = glob.glob(pattern)
    return max(found, key=lambda p: os.path.getmtime(p)) if found else None


# ---- the models a tool can switch to

_catalogs: dict[str, list[dict]] = {}


def catalog(runtime: str) -> list[dict]:
    """[{id, efforts, window?}] the tool on this machine offers. Cached for the runner's lifetime."""
    if runtime in _catalogs:
        return _catalogs[runtime]
    out: list[dict] = []
    try:
        if runtime == "claude":
            out = [{"id": m, "efforts": list(CLAUDE_EFFORTS)} for m in CLAUDE_MODELS]
        elif runtime == "codex":
            data = json.loads(Path(_home(".codex", "models_cache.json")).read_text())
            for m in data.get("models", data) if isinstance(data, dict) else data:
                slug = m.get("slug") or m.get("id")
                if slug and m.get("visibility", "list") != "hide":
                    out.append({"id": slug, "efforts": [r.get("effort") for r in m.get("supported_reasoning_levels") or []
                                                        if r.get("effort")]})
        elif runtime == "gemini":
            text = subprocess.run(["gemini", "--list-models"], capture_output=True, text=True, timeout=60).stdout
            for m in re.finditer(r"^(\S+) \(([^)]*)\)\s*\n(?:.*\n)*?\s*Context limit:\s*([\d,]+)", text, re.M):
                if m.group(1) != "auto":
                    out.append({"id": m.group(1), "efforts": [], "window": int(m.group(3).replace(",", ""))})
    except (OSError, ValueError, subprocess.SubprocessError, AttributeError, TypeError):
        out = []
    _catalogs[runtime] = out
    return out


# ---- what the last turn ran on

def last_turn(runtime: str, session: str | None, result_usage: dict | None = None) -> dict:
    """{model, effort, context: {used, window}} from the tool's own records of ``session``; {} if unknown."""
    if not session:
        return {}
    try:
        if runtime == "claude":
            return _claude(session, result_usage or {})
        if runtime == "codex":
            return _codex(session)
        if runtime == "gemini":
            return _gemini(session)
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    return {}


def _claude(session: str, result_usage: dict) -> dict:
    path = _newest(_home(".claude", "projects", "*", f"{session}.jsonl"))
    if not path:
        return {}
    model, used, effort = "", None, ""
    for e in reversed(_tail_lines(path)):
        msg = e.get("message") if isinstance(e.get("message"), dict) else {}
        if (not model and e.get("type") == "assistant" and msg.get("usage") and msg.get("model")
                and not msg["model"].startswith("<")):
            u = msg["usage"]
            model = msg["model"]
            used = int(u.get("input_tokens", 0)) + int(u.get("cache_read_input_tokens", 0)) + \
                int(u.get("cache_creation_input_tokens", 0)) + int(u.get("output_tokens", 0))
        elif e.get("type") == "api-request-blob" and (msg.get("output_config") or {}).get("effort"):
            effort = str(msg["output_config"]["effort"])  # the request that produced that reply
            if model:
                break
        elif not model and e.get("type") == "system" and e.get("subtype") == "compact_boundary":
            break  # compacted since its last reply: the size is known after the next one
    window = ((result_usage.get("modelUsage") or {}).get(model) or {}).get("contextWindow")
    out = {"model": model, "context": {"used": used, "window": window}}
    if effort:
        out["effort"] = effort
    return out


def _codex(session: str) -> dict:
    path = _newest(_home(".codex", "sessions", "*", "*", "*", f"rollout-*-{session}.jsonl"))
    if not path:
        return {}
    model = effort = ""
    used = window = None
    for e in reversed(_tail_lines(path)):
        p = e.get("payload") or {}
        if used is None and p.get("type") == "token_count" and p.get("info"):
            last = p["info"].get("last_token_usage") or {}
            used = int(last.get("input_tokens", 0)) + int(last.get("output_tokens", 0))
            window = p["info"].get("model_context_window")
        if not model and e.get("type") == "turn_context":
            model = p.get("model") or ""
        if not effort and p.get("type") == "thread_settings_applied":
            effort = (p.get("thread_settings") or {}).get("reasoning_effort") or ""
        if model and effort and used is not None:
            break
    return {"model": model, "effort": effort, "context": {"used": used, "window": window}}


def _gemini(session: str) -> dict:
    path = _newest(_home(".gemini", "tmp", "*", "chats", f"session-*-{session[:8]}.json*"))
    if not path:
        return {}
    for e in reversed(_tail_lines(path)):
        if e.get("type") == "gemini" and e.get("tokens"):
            t, model = e["tokens"], e.get("model") or ""
            window = next((m.get("window") for m in catalog("gemini") if m["id"] == model), None)
            return {"model": model, "context": {"used": int(t.get("input", 0)) + int(t.get("output", 0)),
                                                "window": window}}
    return {}
