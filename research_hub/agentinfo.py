"""What a runner can tell people about an agent: which model and thinking level its last turn ran on, how full its
context is, and which models and levels its tool can switch to.

Each tool already records this; nothing here asks a model anything:

- Claude Code: the session transcript ``~/.claude/projects/*/<session>.jsonl`` (model and tokens of each reply) and
  the turn's own result (the model's context window).
- Codex: the session file ``~/.codex/sessions/**/rollout-*-<thread>.jsonl`` (model, thinking level, tokens of the
  last request, context window) and ``~/.codex/models_cache.json`` (models and the levels each supports).
- Usage limits of the login a tool runs on: Claude Code reports them in each turn's output (``rate_limit_event``),
  Codex in the session file (``rate_limits``). Gemini CLI reports none. Between turns the same figures are read
  from what the tools keep on the machine for any of their sessions: Claude Code's ``~/.claude.json``
  (``cachedUsageUtilization``) and the newest Codex session files. On request the tools are asked directly, which
  takes no model call: ``claude -p /usage`` (it refreshes that file) and Codex's ``account/rateLimits/read``.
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
import threading
from datetime import datetime, timezone
from pathlib import Path

CLAUDE_MODELS = ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-fable-5-2")
CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
TAIL = 4 * 1024 * 1024  # read at most the last 4 MB of a session file: the newest entries are at the end


def machine() -> str:
    return socket.gethostname()


def _home(*parts) -> str:
    return os.path.join(os.path.expanduser("~"), *parts)


def _tail_lines(path: str, tail: int = TAIL) -> list[dict]:
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - tail))
            data = f.read().decode("utf-8", "replace")
    except OSError:
        return []
    lines = data.splitlines()[1:] if size > tail else data.splitlines()  # the first line may be cut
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


# ---- how much of its login's usage limits are spent

WINDOW_MINUTES = {"five_hour": 300, "seven_day": 10080}


def _iso(ts) -> str:
    try:
        return datetime.fromtimestamp(float(ts), timezone.utc).isoformat(timespec="seconds")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _window(key, minutes, used, resets, status="") -> dict | None:
    """One limit window: ``used`` in percent (0-100), ``resets`` as a UTC time."""
    try:
        used = round(min(max(float(used), 0.0), 100.0), 1)
    except (TypeError, ValueError):
        return None
    try:
        minutes = int(minutes) if minutes else None
    except (TypeError, ValueError):
        minutes = None
    return {"key": str(key)[:40], "minutes": minutes, "used": used, "resets": _iso(resets) if resets else "",
            "status": str(status or "")[:20]}


def claude_limits(info, at: str = "") -> dict:
    """The limits Claude Code reports with a turn (``rate_limit_info`` of its ``rate_limit_event``), as
    {status, windows: [{key, minutes, used, resets, status}], at}; {} when it reports no windows."""
    if not isinstance(info, dict):
        return {}
    stamp = at or datetime.now(timezone.utc).isoformat(timespec="seconds")
    if not isinstance(info.get("unifiedWindows"), dict):
        # a turn refused at the limit names only the window that ran out
        if info.get("status") == "rejected" and info.get("rateLimitType"):
            key = str(info["rateLimitType"])
            win = _window(key, WINDOW_MINUTES.get(key), 100, info.get("resetsAt"), "rejected")
            return {"status": "rejected", "windows": [win], "at": stamp, "partial": True} if win else {}
        return {}
    windows = []
    for key, w in info["unifiedWindows"].items():
        if not isinstance(w, dict) or isinstance(w.get("utilization"), bool):
            continue
        try:
            used = float(w.get("utilization")) * 100  # reported as a share of the limit, 0 to 1
        except (TypeError, ValueError):
            continue
        win = _window(key, WINDOW_MINUTES.get(key), used, w.get("resetsAt"), w.get("status"))
        if win:
            windows.append(win)
    if not windows:
        return {}
    windows.sort(key=lambda w: (w["minutes"] is None, w["minutes"] or 0, w["key"]))
    return {"status": str(info.get("status") or "")[:20], "windows": windows, "at": stamp}


def codex_limits(rate_limits, at: str = "") -> dict:
    """The same from the ``rate_limits`` Codex writes to its session file after each request."""
    if not isinstance(rate_limits, dict):
        return {}
    windows = []
    for key in ("primary", "secondary"):
        w = rate_limits.get(key)
        if not isinstance(w, dict) or isinstance(w.get("used_percent"), bool):
            continue
        win = _window(key, w.get("window_minutes"), w.get("used_percent"), w.get("resets_at"))
        if win:
            windows.append(win)
    if not windows:
        return {}
    windows.sort(key=lambda w: (w["minutes"] is None, w["minutes"] or 0, w["key"]))
    out = {"status": "rejected" if rate_limits.get("rate_limit_reached_type") else "allowed", "windows": windows,
           "at": (at or datetime.now(timezone.utc).isoformat(timespec="seconds"))}
    if rate_limits.get("plan_type"):
        out["plan"] = str(rate_limits["plan_type"])[:40]
    return out


def _stamp(text) -> str:
    try:
        return datetime.fromisoformat(re.sub(r"\.\d+", "", str(text)).replace("Z", "+00:00")).astimezone(timezone.utc).isoformat(
            timespec="seconds")
    except ValueError:
        return ""


def _epoch(text) -> float | None:
    try:  # fractions of a second are dropped: older Pythons read only some ways of writing them
        return datetime.fromisoformat(re.sub(r"\.\d+", "", str(text)).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def claude_cached_limits(data) -> dict:
    """The limits Claude Code last fetched for its login and keeps in ``~/.claude.json``. Any Claude Code session on
    the machine refreshes them, so they also cover use outside the hub's agents. {} when they belong to another
    account than the one signed in, or are not there (a login by API key has none)."""
    if not isinstance(data, dict):
        return {}
    cached, account = data.get("cachedUsageUtilization"), data.get("oauthAccount")
    if not isinstance(cached, dict) or not isinstance(cached.get("utilization"), dict):
        return {}
    signed_in = account.get("accountUuid") if isinstance(account, dict) else None
    if cached.get("accountUuid") and signed_in and cached["accountUuid"] != signed_in:
        return {}
    try:
        at = _iso(float(cached.get("fetchedAtMs")) / 1000)
    except (TypeError, ValueError):
        at = ""
    if not at:
        return {}
    windows = []
    for key, minutes in WINDOW_MINUTES.items():
        w = cached["utilization"].get(key)
        if not isinstance(w, dict):
            continue
        used = w.get("utilization_precise")
        used = w.get("utilization") if used is None or isinstance(used, bool) else used  # in percent here
        if used is None or isinstance(used, bool):
            continue
        win = _window(key, minutes, used, _epoch(w.get("resets_at")) if w.get("resets_at") else None)
        if win:
            win["status"] = "rejected" if win["used"] >= 100 else "allowed"
            windows.append(win)
    if not windows:
        return {}
    return {"status": "rejected" if any(w["status"] == "rejected" for w in windows) else "allowed",
            "windows": windows, "at": at}


def _codex_file_limits(path: str, tail: int = TAIL) -> dict:
    for e in reversed(_tail_lines(path, tail)):
        p = e.get("payload") or {}
        if isinstance(p, dict) and p.get("type") == "token_count" and p.get("rate_limits"):
            limits = codex_limits(p["rate_limits"], _stamp(e.get("timestamp") or ""))
            if limits and limits.get("at"):  # some entries name another limit and carry no windows
                return limits
    return {}


_seen: dict[str, tuple] = {}  # runtime -> (what the files looked like, the limits read from them)


def login_limits(runtime: str) -> dict:
    """The limits of the login ``runtime`` uses on this machine, as its tool last wrote them down for any session,
    the hub's or not. Reads files only, and only again once they changed. {} when nothing is known."""
    try:
        if runtime == "claude":
            path = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~"), ".claude.json")
            mark = (path, os.path.getmtime(path))
            if _seen.get(runtime, (None,))[0] != mark:
                with open(path, encoding="utf-8") as f:
                    _seen[runtime] = (mark, claude_cached_limits(json.load(f)))
        elif runtime == "codex":
            found = glob.glob(_home(".codex", "sessions", "*", "*", "*", "rollout-*.jsonl"))
            stamps = []
            for p in found:
                try:
                    stamps.append((os.path.getmtime(p), p))
                except OSError:
                    pass
            newest = sorted(stamps, reverse=True)[:3]  # sessions in use right now
            mark = tuple(newest)
            if _seen.get(runtime, (None,))[0] != mark:
                read = [_codex_file_limits(p, 512 * 1024) for _, p in newest]
                _seen[runtime] = (mark, max((r for r in read if r), key=lambda r: r["at"], default={}))
        else:
            return {}
    except (OSError, ValueError):  # no such file, or caught half-written: keep what was read before
        pass
    return dict(_seen.get(runtime, (None, {}))[1])


def _ask_codex(cwd: str | None, timeout: float) -> dict:
    """Ask Codex itself (its app server, over stdin and stdout) for the login's limits."""
    proc = subprocess.Popen(["codex", "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True, cwd=cwd, start_new_session=True)
    timer = threading.Timer(timeout, proc.kill)
    timer.start()
    try:
        for msg in ({"id": 1, "method": "initialize",
                     "params": {"clientInfo": {"name": "research-hub", "title": "Research Hub", "version": "1"}}},
                    {"method": "initialized"}, {"id": 2, "method": "account/rateLimits/read"}):
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", **msg}) + "\n")
        proc.stdin.flush()
        for line in proc.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if isinstance(msg, dict) and msg.get("id") == 2:
                got = (msg.get("result") or {}).get("rateLimits")
                if not isinstance(got, dict):
                    return {}
                side = lambda w: ({"used_percent": w.get("usedPercent"), "window_minutes": w.get("windowDurationMins"),  # noqa: E731
                                   "resets_at": w.get("resetsAt")} if isinstance(w, dict) else None)
                return codex_limits({"primary": side(got.get("primary")), "secondary": side(got.get("secondary")),
                                     "plan_type": got.get("planType"),
                                     "rate_limit_reached_type": got.get("rateLimitReachedType")})
        return {}
    finally:
        timer.cancel()
        proc.kill()
        proc.wait()


def ask_limits(runtime: str, cwd: str | None = None, timeout: float = 45) -> dict:
    """Ask the tool for the current limits of its login. No model is called, so it costs no usage; it takes a few
    seconds. {} when the tool cannot say."""
    try:
        if runtime == "claude":
            # /usage answers on the machine and leaves the figures it fetched in ~/.claude.json
            subprocess.run(["claude", "-p", "/usage", "--no-session-persistence", "--strict-mcp-config",
                            "--setting-sources", "project", "--output-format", "json"], cwd=cwd, timeout=timeout,
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           start_new_session=True)
            return login_limits(runtime)
        if runtime == "codex":
            return _ask_codex(cwd, timeout)
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return {}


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
    limits: dict = {}
    for e in reversed(_tail_lines(path)):
        p = e.get("payload") or {}
        if not limits and p.get("type") == "token_count" and p.get("rate_limits"):
            limits = codex_limits(p["rate_limits"], _stamp(e.get("timestamp") or ""))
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
    out = {"model": model, "effort": effort, "context": {"used": used, "window": window}}
    if limits:
        out["limits"] = limits
    return out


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
