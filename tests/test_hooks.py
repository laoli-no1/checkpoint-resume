"""Hook-level tests for checkpoint-resume (stdlib only, no Hermes runtime needed).

Run: python3 tests/test_hooks.py            # stub state
     python3 tests/test_hooks.py --real     # also exercise Hermes' own PluginState if importable
"""

from __future__ import annotations

import importlib.util
import pathlib
import shutil
import sys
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


def test_arm_then_inject_once() -> None:
    ctx = build({"inject_commands": [echo_command("STATUS: 2 items in progress")]})
    ctx.hooks["post_compaction"](session_id="s1", kind="summarize", reason="manual",
                                 before_tokens=900, after_tokens=300)
    pending = ctx.state.get(plugin.PENDING_SLOT, {})
    assert pending.get("s1", {}).get("text"), "digest should be stored after compaction"
    first = ctx.hooks["pre_llm_call"](session_id="s1", user_message="go", model="m", platform="cli")
    assert first and "STATUS: 2 items in progress" in first["context"], "first turn must receive the digest"
    assert ctx.hooks["pre_llm_call"](session_id="s1", user_message="go", model="m", platform="cli") is None, \
        "injection must happen once per boundary"
    assert ctx.hooks["pre_llm_call"](session_id="s2", user_message="go", model="m", platform="cli") is None, \
        "another session must not consume this session's digest"
    print("[stub] arm -> inject once -> second None -> other session None ... OK")


def test_unconfigured_is_inert() -> None:
    ctx = build({"inject_commands": []})
    ctx.hooks["on_session_open"](session_id="s3", platform="cli", reason="create")
    pending = ctx.state.get(plugin.PENDING_SLOT, {})
    assert "s3" not in pending, "no inject_commands means nothing is armed"
    assert ctx.hooks["pre_llm_call"](session_id="s3", user_message="go", model="m", platform="cli") is None
    print("[stub] unconfigured plugin arms nothing and injects nothing ... OK")


def test_empty_output_does_not_arm() -> None:
    ctx = build({"inject_commands": [{"label": "quiet", "argv": [sys.executable, "-c", "pass"]}]})
    ctx.hooks["on_session_start"](session_id="s4", platform="cli")
    assert "s4" not in ctx.state.get(plugin.PENDING_SLOT, {}), "an empty command output must not arm a digest"
    print("[stub] empty command output arms nothing ... OK")


def test_overlapping_arms_compute_once() -> None:
    calls: list[int] = []
    original = getattr(plugin, "_digest")

    def counting_digest(reason: str) -> str:
        calls.append(1)
        time.sleep(0.05)  # widen the window the two worker threads would race in
        return original(reason)

    ctx = build({"inject_commands": [echo_command("STATUS: one item")]})
    setattr(plugin, "_digest", counting_digest)
    ctx.hooks["on_session_open"](session_id="s5", platform="cli", reason="create")
    ctx.hooks["on_session_start"](session_id="s5", platform="cli")
    setattr(plugin, "_digest", original)
    assert len(calls) == 1, "the second overlapping boundary event must skip the ~1-2 s of command work"
    result = ctx.hooks["pre_llm_call"](session_id="s5", user_message="go", model="m", platform="cli")
    assert result and "STATUS: one item" in result["context"]
    assert ctx.hooks["pre_llm_call"](session_id="s5", user_message="go", model="m", platform="cli") is None
    print("[stub] overlapping on_session_open + on_session_start compute the digest once ... OK")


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
    assert pending.get("probe", {}).get("text"), "PluginState must persist the digest"
    print("[real] PluginState round-trip ... OK (path=%s size=%d quota=%d)"
          % (store.path, store.path.stat().st_size, store.quota_bytes))
    store.set(plugin.PENDING_SLOT, {})
    shutil.rmtree(store.data_dir, ignore_errors=True)  # the host leaves a .state.json.lock beside state.json


if __name__ == "__main__":
    test_arm_then_inject_once()
    test_unconfigured_is_inert()
    test_empty_output_does_not_arm()
    test_overlapping_arms_compute_once()
    if "--real" in sys.argv:
        test_real_plugin_state()
    print("ALL OK")
