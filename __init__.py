"""checkpoint-resume: re-inject a live working-status digest after a compaction or new session.

Flow (0.3.0: arm is a flag, the digest is computed at inject time)
  post_compaction / on_session_open / on_session_start  ->  mark this session pending (a small flag,
      no commands run here).
  pre_llm_call                                          ->  if this session has a pending flag, run the
      configured local commands NOW and return {"context": ...} so Hermes appends their live output to
      the current turn's user message, exactly once.

Why the digest is computed at inject time and not at arm time: a digest armed at compaction can be
consumed hours later, and an arm-time snapshot injects a stale ledger (observed 2026-12-01: injected
text was the 00:34 ledger while the ledger itself had changed at 00:44). Recomputing removes the class
of bug and keeps the persisted state to a tiny flag, so surviving a process boundary only requires the
flag to survive. The cost is a few seconds of command latency on the first turn after a boundary; the
total is bounded by inject_budget_seconds so a hung command cannot wedge the turn.

Unconfigured this plugin is inert: no flag is armed, no commands run, nothing is injected, so it costs
zero tokens and zero subprocesses.

Why it is shaped this way (read from hermes-agent source on 2026-12-01, re-verified 2026-12-27, not
from memory):
  * `post_compaction` fires for every committed compaction (agent/compaction_events.py
    `fire_post_compaction`) but it is an observer — its return value is ignored, so it cannot put
    anything into the model's context.
  * `pre_llm_call` is the hook that can: returning {"context": "..."} appends the text to the turn's
    user message (agent/turn_context.py `_collect_pre_llm_call_context`).
  * `_collect_pre_llm_call_context` runs once per turn and BEFORE `run_turn_start_compaction`
    (agent/turn_context.py, comment "Before turn-start compaction"), so a digest armed by a compaction
    lands on the NEXT turn, not on the turn that compacted. That one-turn gap is core ordering and not
    fixable from a plugin.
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
    "command_timeout_seconds": 25,   # per-command timeout (commands run inside pre_llm_call now)
    "inject_budget_seconds": 30,     # total wall-clock cap for one inject-time digest run
    "max_age_seconds": 21600,        # drop a pending flag never consumed within 6 h
    "arm_kinds": ["summarize"],      # post_compaction kinds that arm; [] = arm every kind
    "skip_platforms": [],            # platforms that never get armed/injected, e.g. ["cron"]
    "skip_subagents": True,          # delegated children do not get their own injection
    "require_nonempty": True,        # inject nothing when no command produced output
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
    """Run the configured commands under a total wall-clock budget and build the inject text."""
    cmds = _commands()
    if not cmds:
        return ""
    per_timeout = int(_cfg("command_timeout_seconds"))
    budget = float(_cfg("inject_budget_seconds"))
    deadline = time.monotonic() + budget
    parts = []
    for cmd in cmds:
        left = deadline - time.monotonic()
        if left <= 0:
            parts.append("### %s\n(inject budget of %ss exhausted; command not run)" % (cmd["label"], int(budget)))
            break
        out = _run(cmd["argv"], max(1, min(per_timeout, int(left))), cmd["cwd"]).strip()
        if out:
            parts.append("### %s\n%s" % (cmd["label"], out))
    if not parts and bool(_cfg("require_nonempty")):
        return ""
    body = [
        "【checkpoint-resume】working status re-armed at a compaction / new-session boundary (trigger: %s); "
        "digest recomputed at inject time." % reason,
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
    in-process dict: fine inside one process, lost across processes — which is exactly the case a
    pending flag armed by a compaction needs to survive. Resolve the property first, tolerate a
    callable stand-in, and make the degradation visible in the log.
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
    now = time.time()
    max_age = float(_cfg("max_age_seconds"))
    # drop expired flags eagerly: a dead session never reaches pre_llm_call, so lazy expiry at inject
    # would never fire and stale entries would squat in state until the slot cap evicts them
    data = {k: v for k, v in sorted(data.items(), key=lambda kv: float(kv[1].get("at", 0)))
            if now - float(v.get("at", 0)) <= max_age}
    data = {k: v for k, v in sorted(data.items(), key=lambda kv: float(kv[1].get("at", 0)))[-MAX_PENDING_SESSIONS:]}
    if store is None:
        _fallback_state[PENDING_SLOT] = data
        return
    try:
        store.set(PENDING_SLOT, data)
    except Exception as exc:
        logger.info("%s: state write failed %s", PLUGIN_ID, exc)


def _arm(session_id: str, reason: str) -> None:
    """Mark the session pending with a small flag; the commands run later, at inject time."""
    ctx = _CTX.get("ctx")
    try:
        if not session_id:
            return
        if not _commands():
            return  # unconfigured: arms nothing, costs nothing
        store = _state(ctx)
        data = _pending_read(store)
        prev = data.get(session_id)
        now = time.time()
        if prev and now - float(prev.get("at", 0)) < 120.0:
            return  # on_session_open and on_session_start fire on worker threads and can overlap
        data[session_id] = {"at": now, "reason": reason}
        _pending_write(store, data)
        logger.info("%s: armed pending flag for session %s (store=%s, %s)", PLUGIN_ID, session_id,
                    "PluginState" if store is not None else "in-process", reason)
    except Exception as exc:
        logger.info("%s: arm failed %s", PLUGIN_ID, exc, exc_info=True)


def _on_compaction(**kw: Any) -> None:
    kind = str(kw.get("kind") or "")
    arm_kinds = _cfg("arm_kinds")
    if arm_kinds and kind not in set(arm_kinds):
        logger.info("%s: compaction kind %r not in arm_kinds — not armed", PLUGIN_ID, kind)
        return
    _arm(str(kw.get("session_id") or ""), "compaction kind=%s reason=%s tokens %s->%s" % (
        kind, kw.get("reason"), kw.get("before_tokens"), kw.get("after_tokens")))


def _on_session_open(**kw: Any) -> None:
    platform = str(kw.get("platform") or "")
    if platform in set(_cfg("skip_platforms") or []):
        return
    _arm(str(kw.get("session_id") or ""), "session open platform=%s reason=%s" % (platform, kw.get("reason")))


def _on_session_start(**kw: Any) -> None:
    platform = str(kw.get("platform") or "")
    if platform in set(_cfg("skip_platforms") or []):
        return
    _arm(str(kw.get("session_id") or ""), "session start platform=%s" % platform)


def _in_child(ctx: Any) -> bool:
    try:
        return bool(ctx.in_delegated_child()) if ctx is not None else False
    except Exception:
        return False


def _pre_llm_call(**kw: Any) -> Optional[dict[str, str]]:
    """If a pending flag exists for this session, compute the digest NOW (live) and inject it once."""
    ctx = _CTX.get("ctx")
    session_id = str(kw.get("session_id") or "")
    if not session_id:
        return None
    try:
        if bool(_cfg("skip_subagents")) and _in_child(ctx):
            return None
        platform = str(kw.get("platform") or "")
        store = _state(ctx)
        data = _pending_read(store)
        entry = data.get(session_id)
        if not entry:
            return None
        if platform in set(_cfg("skip_platforms") or []):
            data.pop(session_id, None)
            _pending_write(store, data)
            logger.info("%s: skipped injection for platform %s (session %s)", PLUGIN_ID, platform, session_id)
            return None
        if time.time() - float(entry.get("at", 0)) > float(_cfg("max_age_seconds")):
            data.pop(session_id, None)
            _pending_write(store, data)
            logger.info("%s: expired stale pending flag for %s", PLUGIN_ID, session_id)
            return None
        data.pop(session_id, None)  # consume once per boundary, before running the commands
        _pending_write(store, data)
        text = _digest(str(entry.get("reason", "")))
        if not text:
            logger.info("%s: pending flag consumed but no command output; injected nothing for %s",
                        PLUGIN_ID, session_id)
            return None
        logger.info("%s: injected %d chars (computed at inject time) into session %s",
                    PLUGIN_ID, len(text), session_id)
        return {"context": text}
    except Exception as exc:
        logger.info("%s: inject failed %s", PLUGIN_ID, exc, exc_info=True)
        return None


def register(ctx: Any) -> None:
    _CTX["ctx"] = ctx
    store = _state(ctx)
    logger.info("%s: state handle=%s path=%s", PLUGIN_ID, type(store).__name__,
                getattr(store, "path", "fallback(in-process)"))
    logger.info("%s: %d inject_commands configured (digest computed at inject time)", PLUGIN_ID, len(_commands()))
    ctx.register_hook("post_compaction", _on_compaction)
    ctx.register_hook("on_session_open", _on_session_open)
    ctx.register_hook("on_session_start", _on_session_start)
    ctx.register_hook("pre_llm_call", _pre_llm_call)
    logger.info("%s: armed (pending-flag boundaries -> inject-time digest in pre_llm_call)", PLUGIN_ID)
