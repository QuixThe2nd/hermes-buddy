"""buddy-guard plugin — keep this profile read-only for skills.

Wires one behaviour:

* ``pre_tool_call`` hook — blocks every call to ``skill_manage`` and lets
  every other tool through untouched.

Why a hook and not a disabled-toolset entry: the companion profile keeps the
``skills`` platform toolset because it needs ``skill_view`` to read its one
skill, and that toolset brings ``skill_manage`` along with it. The fork has
no per-tool opt-out inside a toolset, so the ``pre_tool_call`` hook (the
mechanism the central tool executor already consults before running a tool)
is what enforces the refusal. The model still sees ``skill_manage`` in its
schema, so the block message says plainly that the profile is read-only for
skills and names ``skill_view`` as the tool to use instead.

Fails closed. The hook dispatcher isolates a callback that raises and drops
its result, which on its own would let the tool proceed. So once a call is
recognised as denied, nothing can take that back:

* the arguments are never inspected, so no hostile ``args`` can raise;
* the deny branch is wrapped, and its handler returns the block again;
* the block is a module constant built at import, so building it in the
  handler cannot raise (a bare name lookup and a ``dict()`` copy).

Non-string tool names are allowed, deliberately. A name that is not a
``str`` can never equal ``"skill_manage"``, so it is not the denied tool;
blocking it would turn a caller bug into an outage of every tool, which
would break the "every other tool is unaffected" half of the contract.
That test lives outside the guarded region on purpose: an unrecognised name
is an allow, and a guard must not turn it into a block.

No config is read: the plugin is only installed to be on.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

# The only tool this plugin refuses. Exact names; no prefixes or patterns.
_DENIED_TOOLS = frozenset({"skill_manage"})

# Built once at import from string literals: this cannot raise. A copy is
# returned per call so no caller can mutate the shared value.
_BLOCK = {
    "action": "block",
    "message": (
        "skill_manage is not available on this profile: skills are read-only "
        "here. Use skill_view to read a skill. Do not retry skill_manage with "
        "other arguments; the answer will be the same."
    ),
}


def _on_pre_tool_call(tool_name: str = "", args=None, session_id: str = "", **_):
    """Refuse ``skill_manage``; allow everything else. Never raises."""
    if not (isinstance(tool_name, str) and tool_name in _DENIED_TOOLS):
        return None
    try:
        logger.debug("buddy-guard: blocking %s (session %s)", tool_name, session_id)
        return dict(_BLOCK)
    except Exception:
        # The only calls above that can raise are the logging call and the
        # copy; neither failure may turn a refused tool into a permitted one.
        return dict(_BLOCK)


def register(ctx) -> None:
    """Subscribe the guard to ``pre_tool_call``."""
    ctx.register_hook("pre_tool_call", _on_pre_tool_call)
