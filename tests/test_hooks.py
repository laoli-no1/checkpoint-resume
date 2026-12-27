"""Hook-level tests for checkpoint-resume 0.3.0 (stdlib only, no Hermes runtime needed).

0.3.0 contract: boundary hooks arm a small pending FLAG (no commands run there); pre_llm_call runs the
configured commands at inject time and injects their live output exactly once.

Run: python3 tests/test_hooks.py            # stub state
     python3 tests/test_hooks.py --real     # also exercise Hermes' own PluginState if importable
"""

from __future__ import annotations

import importlib.util
import pathlib
import shutil
import sys
import tempfile
import time
from typing import Any, Callable

PLUGIN_DIR = pathlib.Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("checkpoint_resume", PLUGIN_DIR / "__init__.py")
assert _spec is not None and _spec.loader is not None
plugin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plugin)


class FakeState:
    def __init__(self) -> None:
        self.data: dict[str, Any] = {}
        self.path = pathlib.Path("/tmp/fake-plugin-state.json")

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)

    def set(self, key: str, value: Any) -> None:
        self.data[key] = value


class FakeCtx:
    def __init__(self, config: dict[str, Any]) -> None:
        self._config = config
        self._state = FakeState()
        self.hooks: dict[str, Callable[..., Any]] = {}

    @property
    def state(self) -> FakeState:  # matches the real cached_property shape (not a method)
        return self._state

    def get_config(self, key: str, default: Any = None) -> Any:
        return self._config.get(key, default)

    def register_hook(self, name: str, fn: Callable[..., Any]) -> None:
        self.hooks[name] = fn

    def in_delegated_child(self) -> bool:
        return False


def echo_command(text: str) -> dict[str, Any]:
    return {"label": "status", "argv": [sys.executable, "-c", "print(%r)" % text]}


def build(config: dict[str, Any]) -> FakeCtx:
    ctx = FakeCtx(config)
    plugin._CTX["ctx"] = ctx
    plugin.register(ctx)
    return ctx


def test_arm_flag_then_inject_live_once() -> None:
    ctx = build({"inject_commands": [echo_command("STATUS: 2 items in progress")]})
    ctx.hooks["post_compaction"](session_id="s1", kind="summarize", reason="manual",
                                 before_tokens=900, after_tokens=300)
    pending = ctx.state.get(plugin.PENDING_SLOT, {})
    assert "s1" in pending and not pending["s1"].get("text"), \
        "compaction must arm a flag without storing digest text"
    first = ctx.hooks["pre_llm_call"](session_id="s1", user_message="go", model="m", platform="cli")
    assert first and "STATUS: 2 items in progress" in first["context"], "first turn must receive live output"
    assert ctx.state.get(plugin.PENDING_SLOT, {}).get("s1") is None, "the flag must be consumed at inject"
    assert ctx.hooks["pre_llm_call"](session_id="s1", user_message="go", model="m", platform="cli") is None, \
        "injection must happen once per boundary"
    assert ctx.hooks["pre_llm_call"](session_id="s2", user_message="go", model="m", platform="cli") is None, \
        "another session must not consume this session's flag"
    print("[stub] arm flag -> live inject once -> second None -> other session None ... OK")


def test_inject_reflects_changes_after_arm() -> None:
    """Regression for the staleness bug: what the commands print is what gets injected, even if the
    underlying data changed between the compaction that armed and the turn that consumed."""
    tmp = tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False)
    try:
        tmp.write("V1"); tmp.close()
        ctx = build({"inject_commands": [{"label": "cat", "argv": [sys.executable, "-c",
                          "import sys; print(open(sys.argv[1]).read())", tmp.name]}]})
        ctx.hooks["post_compaction"](session_id="s6", kind="summarize", reason="manual",
                                     before_tokens=900, after_tokens=300)
        time.sleep(1.1)  # stay clear of the 120 s overlap guard and make the ordering unambiguous
        with open(tmp.name, "w") as fh:
            fh.write("V2")
        got = ctx.hooks["pre_llm_call"](session_id="s6", user_message="go", model="m", platform="cli")
        assert got and "V2" in got["context"] and "V1" not in got["context"], \
            "the digest must be recomputed at inject time, not replayed from arm time"
        print("[stub] ledger changed after arm -> inject carries the new value ... OK")
    finally:
        pathlib.Path(tmp.name).unlink(missing_ok=True)


def test_unconfigured_is_inert() -> None:
    ctx = build({"inject_commands": []})
    ctx.hooks["on_session_open"](session_id="s3", platform="cli", reason="create")
    assert "s3" not in ctx.state.get(plugin.PENDING_SLOT, {}), "no inject_commands means nothing is armed"
    assert ctx.hooks["pre_llm_call"](session_id="s3", user_message="go", model="m", platform="cli") is None
    print("[stub] unconfigured plugin arms nothing and injects nothing ... OK")


def test_empty_output_consumes_flag_injects_nothing() -> None:
    ctx = build({"inject_commands": [{"label": "quiet", "argv": [sys.executable, "-c", "pass"]}]})
    ctx.hooks["on_session_start"](session_id="s4", platform="cli")
    assert "s4" in ctx.state.get(plugin.PENDING_SLOT, {}), "the flag is armed before commands are known to be empty"
    assert ctx.hooks["pre_llm_call"](session_id="s4", user_message="go", model="m", platform="cli") is None
    assert "s4" not in ctx.state.get(plugin.PENDING_SLOT, {}), "an empty digest consumes the flag (no re-inject next turn)"
    print("[stub] empty command output consumes the flag and injects nothing ... OK")


def test_arm_kinds_default_skips_prune() -> None:
    ctx = build({"inject_commands": [echo_command("STATUS: one item")]})
    ctx.hooks["post_compaction"](session_id="s7", kind="prune_tool_results", reason="proactive_prune",
                                 before_tokens=900, after_tokens=800)
    assert "s7" not in ctx.state.get(plugin.PENDING_SLOT, {}), "prunes must not arm by default"
    ctx.hooks["post_compaction"](session_id="s7", kind="summarize", reason="manual",
                                 before_tokens=900, after_tokens=300)
    assert "s7" in ctx.state.get(plugin.PENDING_SLOT, {}), "summarize arms"
    ctx2 = build({"inject_commands": [echo_command("x")], "arm_kinds": []})
    ctx2.hooks["post_compaction"](session_id="s8", kind="prune_tool_results", reason="x",
                                  before_tokens=1, after_tokens=1)
    assert "s8" in ctx2.state.get(plugin.PENDING_SLOT, {}), "arm_kinds=[] must arm on every kind"
    print("[stub] arm_kinds filter (default summarize, [] = all kinds) ... OK")


def test_skip_platforms() -> None:
    ctx = build({"inject_commands": [echo_command("x")], "skip_platforms": ["cron"]})
    ctx.hooks["on_session_open"](session_id="c1", platform="cron", reason="scheduled")
    assert "c1" not in ctx.state.get(plugin.PENDING_SLOT, {}), "skipped platforms must not arm at all"
    # a compaction (which carries no platform) can still arm; the inject-time platform check stops it
    ctx.hooks["post_compaction"](session_id="c2", kind="summarize", reason="manual",
                                 before_tokens=900, after_tokens=300)
    assert "c2" in ctx.state.get(plugin.PENDING_SLOT, {})
    assert ctx.hooks["pre_llm_call"](session_id="c2", user_message="go", model="m", platform="cron") is None
    assert "c2" not in ctx.state.get(plugin.PENDING_SLOT, {}), "the skipped flag must not squat in state"
    print("[stub] skip_platforms blocks arming and inject-time consumption ... OK")


def test_inject_budget_bounded() -> None:
    slow = {"label": "slow", "argv": [sys.executable, "-c", "import time; time.sleep(5); print('late')"]}
    ctx = build({"inject_commands": [slow, echo_command("STATUS: fast")], "inject_budget_seconds": 1,
                 "max_commands": 2})
    ctx.hooks["post_compaction"](session_id="s9", kind="summarize", reason="manual",
                                 before_tokens=900, after_tokens=300)
    t0 = time.monotonic()
    got = ctx.hooks["pre_llm_call"](session_id="s9", user_message="go", model="m", platform="cli")
    elapsed = time.monotonic() - t0
    assert got and ("timed out" in got["context"] or "budget" in got["context"]), \
        "the budget overrun must be reported loudly inside the digest"
    assert elapsed < 3.0, "inject must stay bounded by inject_budget_seconds (%.1fs observed)" % elapsed
    print("[stub] inject budget caps wall time and reports the overrun in-band (%.1fs) ... OK" % elapsed)


def test_overlap_dedup_and_eager_expiry() -> None:
    ctx = build({"inject_commands": [echo_command("STATUS: one item")], "max_age_seconds": 60})
    ctx.hooks["on_session_open"](session_id="s5", platform="cli", reason="create")
    ctx.hooks["on_session_start"](session_id="s5", platform="cli")
    pending = ctx.state.get(plugin.PENDING_SLOT, {})
    assert list(pending) == ["s5"], "the overlapping start must not add a second entry"
    # squatting entries from dead sessions must be evicted eagerly on the next arm write
    ctx.state.set(plugin.PENDING_SLOT, {"old": {"at": time.time() - 9999, "reason": "stale"}, **pending})
    ctx.hooks["on_session_open"](session_id="t1", platform="cli", reason="create")
    pending = ctx.state.get(plugin.PENDING_SLOT, {})
    assert "old" not in pending and "t1" in pending and "s5" in pending, "expired entries are dropped at write"
    print("[stub] overlapping boundaries dedup; expired entries evicted at arm write ... OK")


def test_real_plugin_state() -> None:
    try:
        sys.path.insert(0, str(pathlib.Path.home() / ".hermes" / "hermes-agent"))
        from hermes_cli.plugins_state import PluginState  # type: ignore[import-not-found]
    except Exception as exc:
        print("[real] skipped: %s" % exc)
        return
    store = PluginState("checkpoint-resume-test")   # namespace-isolated under ~/.hermes/plugin-data/
    ctx = build({"inject_commands": [echo_command("STATUS: real state")]})
    ctx._state = store
    ctx.hooks["post_compaction"](session_id="probe", kind="summarize", reason="test",
                                 before_tokens=500, after_tokens=200)
    pending = store.get(plugin.PENDING_SLOT, {})
    assert "probe" in pending and not pending["probe"].get("text"), "PluginState must persist only the flag"
    got = ctx.hooks["pre_llm_call"](session_id="probe", user_message="go", model="m", platform="cli")
    assert got and "STATUS: real state" in got["context"], "inject-time run must execute through the real store"
    print("[real] PluginState flag round-trip + inject-time execution ... OK (path=%s size=%d quota=%d)"
          % (store.path, store.path.stat().st_size, store.quota_bytes))
    store.set(plugin.PENDING_SLOT, {})
    shutil.rmtree(store.data_dir, ignore_errors=True)  # the host leaves a .state.json.lock beside state.json


if __name__ == "__main__":
    test_arm_flag_then_inject_live_once()
    test_inject_reflects_changes_after_arm()
    test_unconfigured_is_inert()
    test_empty_output_consumes_flag_injects_nothing()
    test_arm_kinds_default_skips_prune()
    test_skip_platforms()
    test_inject_budget_bounded()
    test_overlap_dedup_and_eager_expiry()
    if "--real" in sys.argv:
        test_real_plugin_state()
    print("ALL OK")
