"""checkpoint-resume: re-inject a live working-status digest after a compaction or new session.

Flow
  post_compaction / on_session_open / on_session_start  ->  run the configured local commands, store
      their real output as pending per-session state.
  pre_llm_call                                          ->  if this session has a pending digest, return
      {"context": ...} so Hermes appends it to the current turn's user message, exactly once.

Unconfigured this plugin is inert: no commands run and nothing is injected, so it costs zero tokens.

Why it is shaped this way (read from hermes-agent source on 2026-12-01, not from memory):
  * `post_compaction` fires for every committed compaction (agent/compaction_events.py
    `fire_post_compaction`) but it is an observer — its return value is ignored, so it cannot put
    anything into the model's context.
  * `pre_llm_call` is the hook that can: returning {"context": "..."} appends the text to the turn's
    user message (agent/turn_context.py `_collect_pre_llm_call_context`).
  * In a turn that starts above the compression threshold, `_collect_pre_llm_call_context` runs BEFORE
    `run_turn_start_compaction` (agent/turn_context.py, comment "Before turn-start compaction"), so a
    digest armed by that compaction lands on the NEXT turn, not on the turn that compacted.
"""

from __future__ import annotations

import logging
import shlex
import subprocess
import time
from typing import Any, Optional

logger = logging.getLogger("hermes.plugins.checkpoint_resume")

PLUGIN_ID = "checkpoint-resume"
# PluginState key regex allows letters/digits/_-.: only and rejects '..'; keep the '*' out of the name.
PENDING_SLOT = "pending" + "-sessions"
MAX_PENDING_SESSIONS = 4
DEFAULTS: dict[str, Any] = {
    "inject_commands": [],           # argv lists, or {"label","argv"|"command","cwd"}
    "max_commands": 6,               # bound the cost of one digest
    "max_chars": 2600,               # cap of the injected text
    "command_timeout_seconds": 25,   # stay under the core hook callback timeout (30 s default)
    "max_age_seconds": 21600,        # drop a digest that was never consumed within 6 h
    "skip_subagents": True,          # delegated children do not get their own injection
    "require_nonempty": True,        # arm only when at least one command produced output
    "note": "",                      # optional line injected above the command output
}

_CTX: dict[str, Any] = {}
_fallback_state: dict[str, Any] = {}


def _cfg(key: str) -> Any:
    ctx = _CTX.get("ctx")
    try:
        if ctx is not None:
            val = ctx.get_config(key, None)
            if val is not None:
                return val
    except Exception:
        pass
    return DEFAULTS[key]


def _commands() -> list[dict[str, Any]]:
    """Normalise `inject_commands` into [{"label","argv","cwd"}].

    Accepted shapes: a list of argv lists (["/usr/bin/python3", "script.py"]), a list of command strings
    (shell-word split), or a list of objects {"label": "...", "argv": [...] | "command": "...", "cwd": "..."}.
    """
    raw = _cfg("inject_commands")
    if isinstance(raw, (str, dict)):
        raw = [raw]
    out: list[dict[str, Any]] = []
    for item in raw or []:
        if isinstance(item, dict):
            argv = item.get("argv") or item.get("command")
            if isinstance(argv, str):
                argv = shlex.split(argv)
            if not isinstance(argv, list) or not argv:
                continue
            out.append({
                "label": str(item.get("label") or " ".join(str(a) for a in argv))[:60],
                "argv": [str(a) for a in argv],
                "cwd": item.get("cwd") or None,
            })
        elif isinstance(item, list) and item:
            out.append({"label": " ".join(str(a) for a in item)[:60], "argv": [str(a) for a in item], "cwd": None})
        elif isinstance(item, str) and item.strip():
            parts = shlex.split(item)
            if parts:
                out.append({"label": item.strip()[:60], "argv": parts, "cwd": None})
    return out[: max(0, int(_cfg("max_commands")))]


def _run(argv: list[str], timeout: int, cwd: Optional[str]) -> str:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, cwd=cwd)
        out = (proc.stdout or "").strip()
        if proc.returncode != 0:
            err = (proc.stderr or "").strip().splitlines()
            out += "\n(exit=%d%s)" % (proc.returncode, (" " + err[-1][:160]) if err else "")
        return out
    except subprocess.TimeoutExpired:
        return "(command timed out after %ss)" % timeout
    except Exception as exc:  # fail-open: a broken command never breaks the turn
        logger.info("%s: command failed %s", PLUGIN_ID, exc)
        return "(command could not run: %s)" % exc


def _digest(reason: str) -> str:
    cmds = _commands()
    if not cmds:
        return ""
    timeout = int(_cfg("command_timeout_seconds"))
    parts = []
    for cmd in cmds:
        out = _run(cmd["argv"], timeout, cmd["cwd"]).strip()
        if out:
            parts.append("### %s\n%s" % (cmd["label"], out))
    if not parts and bool(_cfg("require_nonempty")):
        return ""
    body = [
        "【checkpoint-resume】working status re-armed at a compaction / new-session boundary (trigger: %s)." % reason,
        "Treat this as an index, not as ground truth: re-check the files and git state before acting, "
        "and do not re-run steps it reports as finished.",
    ]
    note = str(_cfg("note") or "").strip()
    if note:
        body.append(note)
    if parts:
        body.append("\n\n".join(parts))
    return "\n\n".join(body)[: int(_cfg("max_chars"))]


def _state(ctx: Any) -> Any:
    """ctx.state is a cached_property returning PluginState (hermes_cli/plugins_context.py).

    Calling it as a method raises TypeError. If that is swallowed, the plugin silently degrades to an
    in-process dict: fine inside one process, lost across processes — which is exactly the case a digest
    armed by a compaction needs to survive. Resolve the property first, tolerate a callable stand-in, and
    make the degradation visible in the log.
    """
    try:
        if ctx is None:
            return None
        obj = ctx.state
        if not (hasattr(obj, "get") and hasattr(obj, "set")):
            obj = obj()  # method-style stand-in
        if hasattr(obj, "get") and hasattr(obj, "set"):
            return obj
    except Exception as exc:
        logger.info("%s: state handle failed (%s) — falling back to in-process storage, which does not "
                    "survive a process boundary", PLUGIN_ID, exc)
    return None


def _pending_read(store: Any) -> dict[str, Any]:
    if store is None:
        return dict(_fallback_state.get(PENDING_SLOT) or {})
    try:
        val = store.get(PENDING_SLOT, {})
        return val if isinstance(val, dict) else {}
    except Exception as exc:
        logger.info("%s: state read failed %s", PLUGIN_ID, exc)
        return {}


def _pending_write(store: Any, data: dict[str, Any]) -> None:
    data = {k: v for k, v in sorted(data.items(), key=lambda kv: kv[1].get("at", 0))[-MAX_PENDING_SESSIONS:]}
    if store is None:
        _fallback_state[PENDING_SLOT] = data
        return
    try:
        store.set(PENDING_SLOT, data)
    except Exception as exc:
        logger.info("%s: state write failed %s", PLUGIN_ID, exc)


def _arm(session_id: str, reason: str) -> None:
    ctx = _CTX.get("ctx")
    try:
        if not session_id:
            return
        store = _state(ctx)
        data = _pending_read(store)
        prev = data.get(session_id)
        now = time.time()
        if prev and now - float(prev.get("at", 0)) < 120.0:
            return  # on_session_open and on_session_start fire on worker threads and can overlap
        data[session_id] = {"at": now, "reason": reason, "text": ""}
        _pending_write(store, data)  # claim before the ~1-2 s of command work, so an overlapping caller skips
        text = _digest(reason)
        if not text:
            data.pop(session_id, None)
            _pending_write(store, data)
            logger.info("%s: no command output; nothing armed for %s", PLUGIN_ID, session_id)
            return
        data = _pending_read(store)
        entry = data.get(session_id) or {"at": now, "reason": reason}
        entry["text"] = text
        data[session_id] = entry
        _pending_write(store, data)
        logger.info("%s: armed digest for session %s (%d chars, store=%s, %s)", PLUGIN_ID, session_id, len(text),
                    "PluginState" if store is not None else "in-process", reason)
    except Exception as exc:
        logger.info("%s: arm failed %s", PLUGIN_ID, exc, exc_info=True)


def _on_compaction(**kw: Any) -> None:
    _arm(str(kw.get("session_id") or ""), "compaction kind=%s reason=%s tokens %s->%s" % (
        kw.get("kind"), kw.get("reason"), kw.get("before_tokens"), kw.get("after_tokens")))


def _on_session_open(**kw: Any) -> None:
    _arm(str(kw.get("session_id") or ""), "session open platform=%s reason=%s" % (
        kw.get("platform"), kw.get("reason")))


def _on_session_start(**kw: Any) -> None:
    _arm(str(kw.get("session_id") or ""), "session start platform=%s" % kw.get("platform"))


def _in_child(ctx: Any) -> bool:
    try:
        return bool(ctx.in_delegated_child()) if ctx is not None else False
    except Exception:
        return False


def _pre_llm_call(**kw: Any) -> Optional[dict[str, str]]:
    ctx = _CTX.get("ctx")
    session_id = str(kw.get("session_id") or "")
    if not session_id:
        return None
    try:
        if bool(_cfg("skip_subagents")) and _in_child(ctx):
            return None
        store = _state(ctx)
        data = _pending_read(store)
        entry = data.get(session_id)
        if not entry:
            return None
        if not entry.get("text"):
            return None  # a claim written by an overlapping arm that has not filled its digest yet
        if time.time() - float(entry.get("at", 0)) > float(_cfg("max_age_seconds")):
            data.pop(session_id, None)
            _pending_write(store, data)
            logger.info("%s: expired stale digest for %s", PLUGIN_ID, session_id)
            return None
        data.pop(session_id, None)  # inject once per boundary
        _pending_write(store, data)
        logger.info("%s: injected %d chars into session %s", PLUGIN_ID, len(entry.get("text", "")), session_id)
        return {"context": entry.get("text", "")}
    except Exception as exc:
        logger.info("%s: inject failed %s", PLUGIN_ID, exc, exc_info=True)
        return None


def register(ctx: Any) -> None:
    _CTX["ctx"] = ctx
    store = _state(ctx)
    logger.info("%s: state handle=%s path=%s", PLUGIN_ID, type(store).__name__,
                getattr(store, "path", "fallback(in-process)"))
    logger.info("%s: %d inject_commands configured", PLUGIN_ID, len(_commands()))
    ctx.register_hook("post_compaction", _on_compaction)
    ctx.register_hook("on_session_open", _on_session_open)
    ctx.register_hook("on_session_start", _on_session_start)
    ctx.register_hook("pre_llm_call", _pre_llm_call)
    logger.info("%s: armed (post_compaction + on_session_open + on_session_start -> pre_llm_call injection)",
                PLUGIN_ID)
