"""buddy-guard: ``skill_manage`` is refused, everything else is untouched.

Loads the plugin by file path, so no gateway, profile home, or Hermes import
is needed. Invariant under test:

    any attempt to call ``skill_manage`` is blocked before it runs, with a
    message saying why; every other tool is unaffected; the block holds even
    when the plugin's own callback raises.
"""

import importlib.util
import logging
import pathlib
import sys

import yaml

REPO = pathlib.Path(__file__).resolve().parents[1]
PLUG = REPO / "plugins" / "buddy-guard"

# The five mutating actions skill_manage accepts. Every one is refused.
DENIED_ACTIONS = ("create", "patch", "write_file", "remove_file", "delete")

# Tools this profile actually ships, plus the one it must keep for reading
# skills. None of these may ever be blocked. The first eight are the names the
# brief asked for; the rest are the registered names from toolsets.py for the
# toolsets this profile enables (browser, memory, image_gen, connections), so
# the allow path is exercised against what the model will really call.
ALLOWED_TOOLS = (
    "web_search",
    "web_extract",
    "browser_navigate",
    "browser_click",
    "browser_console",
    "memory_tool",
    "image_gen",
    "vision_analyze",
    "skill_view",
    "browser_snapshot",
    "browser_type",
    "browser_scroll",
    "browser_back",
    "browser_press",
    "browser_get_images",
    "browser_vision",
    "memory",
    "image_generate",
    "manage_connections",
)


class _RecordingCtx:
    """Stands in for the plugin context: records every hook subscription."""

    def __init__(self):
        self.hooks = {}

    def register_hook(self, hook_name, callback):
        self.hooks.setdefault(hook_name, []).append(callback)


def _load_plugin():
    # ``importlib.util.spec_from_file_location`` writes plugins/buddy-guard/
    # __pycache__ on first import unless bytecode writing is off. That folder
    # is what installs into a profile, so a test run must not litter it.
    spec = importlib.util.spec_from_file_location("buddy_guard_mod", PLUG / "__init__.py")
    mod = importlib.util.module_from_spec(spec)
    saved = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = saved
    return mod


def _fire(hooks, tool_name, args=None):
    out = [
        h(tool_name=tool_name, args=args if args is not None else {}, session_id="s", task_id="t")
        for h in hooks["pre_tool_call"]
    ]
    return [r for r in out if isinstance(r, dict) and r.get("action") == "block"]


def _registered():
    mod = _load_plugin()
    ctx = _RecordingCtx()
    mod.register(ctx)
    return mod, ctx.hooks


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


def test_register_subscribes_pre_tool_call():
    """Contract changed in 0.2.0: the plugin now also arms its two self-update
    triggers (on_gateway_start, pre_llm_call). The guard is still registered
    first and exactly once; the self-update triggers are pinned in
    test_buddy_update.py."""
    _mod, hooks = _registered()
    assert list(hooks) == ["pre_tool_call", "on_gateway_start", "pre_llm_call"], hooks
    assert len(hooks["pre_tool_call"]) == 1
    assert callable(hooks["pre_tool_call"][0])


# ---------------------------------------------------------------------------
# The denied tool
# ---------------------------------------------------------------------------


def test_skill_manage_is_blocked():
    _mod, hooks = _registered()
    for action in DENIED_ACTIONS:
        blocks = _fire(hooks, "skill_manage", {"name": "x", "action": action})
        assert len(blocks) == 1, (action, blocks)
        message = blocks[0].get("message")
        assert isinstance(message, str) and message.strip(), (action, blocks[0])
        # The model must be told this profile is read-only for skills, and
        # pointed at the tool it may use instead.
        assert "skill_view" in message, (action, message)


def test_skill_manage_is_blocked_without_args():
    _mod, hooks = _registered()
    blocks = _fire(hooks, "skill_manage", None)
    assert len(blocks) == 1
    assert isinstance(blocks[0].get("message"), str) and blocks[0]["message"].strip()


def test_skill_manage_is_blocked_for_non_dict_args():
    _mod, hooks = _registered()
    blocks = _fire(hooks, "skill_manage", "delete everything")
    assert len(blocks) == 1
    assert isinstance(blocks[0].get("message"), str) and blocks[0]["message"].strip()


# ---------------------------------------------------------------------------
# Everything else is untouched
# ---------------------------------------------------------------------------


def test_skill_view_is_allowed():
    _mod, hooks = _registered()
    assert _fire(hooks, "skill_view", {"name": "some-skill"}) == []


def test_every_other_tool_is_allowed():
    _mod, hooks = _registered()
    for tool in ALLOWED_TOOLS:
        assert _fire(hooks, tool, {"query": "anything"}) == [], tool
    # A prefix or substring match must not widen the denial.
    for tool in ("skill_manager", "skill", "manage_skill", "my_skill_manage"):
        assert _fire(hooks, tool, {"action": "delete"}) == [], tool


# ---------------------------------------------------------------------------
# Fail closed
# ---------------------------------------------------------------------------


def test_fail_closed_when_callback_raises():
    """The dispatcher drops the result of a callback that raises, which would
    let the tool proceed. So the callback must never raise on the deny path."""

    class _Boom:
        """Any attribute access or method call raises."""

        def __getattr__(self, name):
            raise RuntimeError("boom")

        def get(self, *_, **__):
            raise RuntimeError("boom")

    _mod, hooks = _registered()
    callback = hooks["pre_tool_call"][0]

    # A denied tool is STILL blocked when the arguments are hostile...
    for hostile in (_Boom(), None, "delete everything", 0, ["x"], {"a": _Boom()}):
        result = callback(tool_name="skill_manage", args=hostile, session_id="s", task_id="t")
        assert isinstance(result, dict) and result.get("action") == "block", hostile
        assert isinstance(result.get("message"), str) and result["message"].strip(), hostile

    # ...and when the other keyword arguments are missing or wrong-typed.
    for kwargs in ({}, {"args": None}, {"session_id": None, "task_id": None},
                   {"session_id": _Boom(), "task_id": _Boom()}):
        result = callback("skill_manage", **kwargs)
        assert isinstance(result, dict) and result.get("action") == "block", kwargs

    # Make the module's own internals raise: the guard must still refuse the
    # tool rather than propagate (which the dispatcher would turn into "allow").
    _mod.logger = _Boom()
    try:
        result = callback(tool_name="skill_manage", args={}, session_id="s", task_id="t")
        assert isinstance(result, dict) and result.get("action") == "block", result
    finally:
        _mod.logger = logging.getLogger("buddy_guard_mod")

    # Each caller gets its own dict: one cannot un-block the others by mutation.
    first = callback(tool_name="skill_manage", args={}, session_id="s", task_id="t")
    first["action"] = "allow"
    assert callback(tool_name="skill_manage", args={}, session_id="s", task_id="t")["action"] == "block"


def test_broken_logger_on_allow_path_does_not_block():
    """A failing logger must not turn an allowed tool into a block either."""

    class _Boom:
        def __getattr__(self, name):
            raise RuntimeError("boom")

        def __call__(self, *_, **__):
            raise RuntimeError("boom")

    _mod, hooks = _registered()
    callback = hooks["pre_tool_call"][0]
    _mod.logger = _Boom()
    try:
        assert callback(tool_name="web_search", args={}, session_id="s", task_id="t") is None
    finally:
        _mod.logger = logging.getLogger("buddy_guard_mod")


def test_non_string_tool_name_is_allowed_not_blocked():
    """A name that is not a string can never equal the denied tool. Blocking it
    would be fail-closed theatre that turns a caller bug into an outage of
    every tool; it must stay an allow, and it must not raise (the dispatcher
    treats a raise as "no directive" anyway)."""

    _mod, hooks = _registered()
    callback = hooks["pre_tool_call"][0]
    for name in (["skill_manage"], ("skill_manage",), {"name": "skill_manage"}, None, b"skill_manage", 0):
        assert callback(tool_name=name, args={}, session_id="s", task_id="t") is None, name


# ---------------------------------------------------------------------------
# Distribution wiring
# ---------------------------------------------------------------------------


def test_plugin_is_listed_in_plugins_enabled():
    cfg = yaml.safe_load((REPO / "config.yaml").read_text(encoding="utf-8"))
    plugins = cfg["plugins"]
    assert "buddy-guard" in plugins["enabled"]
    # The companion profile's declined plugins must survive the edit.
    assert "discord_guests" in plugins["disabled"]


def test_plugins_dir_is_distribution_owned():
    dist = yaml.safe_load((REPO / "distribution.yaml").read_text(encoding="utf-8"))
    owned = dist["distribution_owned"]
    assert "plugins" in owned
    # Tests are repo-only: they must never be copied into an installed profile.
    assert "tests" not in owned and "pytest.ini" not in owned


def test_manifest_shape():
    manifest = yaml.safe_load((PLUG / "plugin.yaml").read_text(encoding="utf-8"))
    assert manifest["name"] == "buddy-guard"
    assert "pre_tool_call" in manifest["hooks"]
    assert manifest["kind"] == "backend"
    assert manifest["author"] == "QuixThe2nd"
    # A user plugin is opt-in through plugins.enabled only; this key would be
    # dead config at best and misleading at worst.
    assert "default_enabled" not in manifest
