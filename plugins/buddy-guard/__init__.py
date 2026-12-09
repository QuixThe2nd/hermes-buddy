"""buddy-guard plugin — read-only skills, and a profile that updates itself.

The plugin owns two responsibilities. The first is a fail-closed guard; the
second (added in 0.2.0) keeps the profile's ``buddy-update`` cron job
registered. They are independent: the guard never does cron work, and the
self-update hooks never touch tool policy.

The guard
=========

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

Self-update job registration
============================

The same profile also ships ``scripts/buddy-update.sh``, and this plugin
keeps a cron job named ``buddy-update`` pointing at it: every 6 hours, no
model turn, one fixed ``hermes profile update <profile> --yes`` run (the
script's own header documents its contract). ``ensure_update_job()`` is the
idempotent reconciler; it resolves the profile home at call time, refuses
to act outside the plugin's own profile, repairs drift, respects a pause,
and rate-limits itself so the per-turn trigger stays cheap. It never
raises: every outcome is one of ``created``, ``unchanged``, ``repaired``,
``paused``, ``skipped``, ``error``.

Why the triggers are ``on_gateway_start`` AND ``pre_llm_call``:

* ``on_gateway_start`` fires once per gateway process, but only in the
  LAUNCH profile's scope. A buddy profile that is merely served by a
  multiplexed gateway never sees it, so it cannot be the only trigger.
* ``pre_llm_call`` fires on every real turn and does deliver to this
  plugin with the buddy profile's own home active — that is the multiplex
  path. It is a bounded fail-open observer hook (a slow callback is
  abandoned and the turn proceeds), so it may carry bookkeeping; the rate
  limiter keeps a steady-state call down to a single ``stat()``.
* ``pre_tool_call`` is the fail-closed policy hook: a slow or skipped
  callback blocks the user's tool. No registration work ever happens
  there.

The guard and the self-update triggers are always subscribed together:
they ship as one plugin, so ``register()`` arms all three hooks on every
context. The self-update hooks do nothing unless the active profile home
is the plugin's own home — that is the own-home guard in
``ensure_update_job()``.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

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

# --- Self-update job spec -------------------------------------------------
#
# The cron job this plugin reconciles. The schedule is stored as the string
# the cron API parses; the minutes constant doubles as the drift check.
_JOB_NAME = "buddy-update"
_JOB_SCHEDULE = "every 6h"
_JOB_SCRIPT = "buddy-update.sh"
_JOB_INTERVAL_MINUTES = 360

# Minimum seconds between two real reconciles for one resolved home. Per-turn
# hook fires are far more frequent than this; the limiter makes the surplus
# cost one stat call instead of a jobs.json load.
_ENSURE_MIN_INTERVAL_SECONDS = 60.0

# The profile this plugin file is installed in: <home>/plugins/buddy-guard/
# __init__.py. Static per install, so it is resolved once at import; the
# ACTIVE home (what get_hermes_home() returns) is what must be re-resolved
# per call, and it is compared against this.
_OWN_HOME = Path(__file__).resolve().parent.parent.parent

# Rate-limit cache: resolved-home string -> (monotonic seconds of the last
# successful ensure, (st_mtime_ns, st_size) of that home's jobs.json, or None
# when the store does not exist yet). Module-level so every call site (the
# gateway-start hook and the per-turn hook) shares one budget per profile.
_ensure_state: dict = {}


def _reset_ensure_state() -> None:
    """Forget the rate-limit cache. Test seam; never needed in production."""
    _ensure_state.clear()


def _jobs_stamp(path: Path):
    """``(st_mtime_ns, st_size)`` for *path*, or None when it is not statable."""
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def _job_is_paused(job: dict) -> bool:
    """Any operator-facing pause marker: the job must then be left alone."""
    return (
        job.get("enabled") is False
        or str(job.get("state") or "").strip() == "paused"
        or bool(job.get("paused_at"))
    )


def _spec_drift(job: dict) -> dict:
    """Fields in which *job* differs from the wanted spec, as ``update_job`` keys.

    Only the differing fields are returned: a repair passes them (and them
    alone) so every other field of the record — id included — survives."""
    schedule = job.get("schedule")
    updates: dict = {}
    if not (
        isinstance(schedule, dict)
        and schedule.get("kind") == "interval"
        and schedule.get("minutes") == _JOB_INTERVAL_MINUTES
    ):
        updates["schedule"] = _JOB_SCHEDULE
    if job.get("script") != _JOB_SCRIPT:
        updates["script"] = _JOB_SCRIPT
    if job.get("no_agent") is not True:
        updates["no_agent"] = True
    return updates


def _ensure_update_job_inner() -> str:
    # Imports are late so the active profile's stores are resolved at call
    # time (never captured at import) and so tests can stand in for both
    # modules.
    from hermes_constants import get_hermes_home

    home = get_hermes_home().resolve()

    # Own-home guard: if this hook fires in another profile's scope (a
    # multiplexed gateway runs many profiles in one process), this plugin
    # must not touch that profile's cron store.
    if home != _OWN_HOME:
        logger.debug(
            "buddy-guard: active home %s is not this plugin's home; skipping",
            home,
        )
        return "skipped"

    jobs_file = home / "cron" / "jobs.json"

    # Rate limiter. A steady-state call pays exactly one stat: if the last
    # successful ensure for this home is younger than the minimum interval
    # AND jobs.json has not moved since, there is nothing new to learn. A
    # changed stamp defeats the limiter on purpose — an external edit (a
    # pause, a manual delete) is reconciled immediately, not up to a minute
    # later.
    stamp = _jobs_stamp(jobs_file)
    cached = _ensure_state.get(str(home))
    if cached is not None:
        last_when, last_stamp = cached
        if time.monotonic() - last_when < _ENSURE_MIN_INTERVAL_SECONDS and stamp == last_stamp:
            return "skipped"

    # A job whose script is missing would fail every tick; the installer
    # ships scripts/ with the plugin, so this only guards a broken install.
    if not (home / "scripts" / _JOB_SCRIPT).is_file():
        logger.debug(
            "buddy-guard: %s is missing; not registering the buddy-update job",
            home / "scripts" / _JOB_SCRIPT,
        )
        return "skipped"

    from cron import jobs as cron_jobs

    matches = [
        job
        for job in cron_jobs.load_jobs()
        if isinstance(job, dict) and str(job.get("name") or "").strip() == _JOB_NAME
    ]
    if not matches:
        # The full spec, nothing more: deliver and repeat stay at their API
        # defaults, and the empty prompt is accepted because a script is set.
        cron_jobs.create_job(
            prompt="", schedule=_JOB_SCHEDULE, name=_JOB_NAME,
            script=_JOB_SCRIPT, no_agent=True,
        )
        result = "created"
    elif len(matches) > 1:
        # Two jobs with one name is a store someone hand-edited; picking one
        # would guess. Say so and touch nothing.
        logger.warning(
            "buddy-guard: %d jobs named %r exist; leaving them alone",
            len(matches), _JOB_NAME,
        )
        result = "skipped"
    elif _job_is_paused(matches[0]):
        # An operator paused this job (hermes -p <name> cron pause
        # buddy-update). Respect it absolutely: no repair, no re-create.
        result = "paused"
    else:
        updates = _spec_drift(matches[0])
        if updates:
            cron_jobs.update_job(matches[0]["id"], updates)
            result = "repaired"
        else:
            # Matching record: write nothing. jobs.json is not rewritten.
            result = "unchanged"

    if result in {"created", "unchanged", "repaired", "paused"}:
        # Remember the reconcile against the store's post-run stamp, so the
        # next per-turn call can skip on a cheap stat comparison. Failures
        # and skips are not remembered: the next call re-checks them.
        _ensure_state[str(home)] = (time.monotonic(), _jobs_stamp(jobs_file))
    return result


def ensure_update_job() -> str:
    """Reconcile this profile's ``buddy-update`` cron job; never raises.

    Idempotent, call-time profile-home resolution, own-home guard, paused
    respected, drift repaired, matching records left unwritten. Returns one
    of ``created``, ``unchanged``, ``repaired``, ``paused``, ``skipped``,
    ``error``.
    """
    try:
        return _ensure_update_job_inner()
    except Exception:
        # Registration is bookkeeping, never policy: a broken cron store must
        # not take a hook down with it.
        logger.warning("buddy-guard: buddy-update job registration failed", exc_info=True)
        return "error"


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


def _on_gateway_start(**_kwargs) -> None:
    """Immediate registration: the dedicated-gateway / launch-profile path."""
    # ensure_update_job() never raises by contract; this wrapper exists so a
    # future refactor of one of them cannot break the other's guarantee.
    try:
        ensure_update_job()
    except Exception:
        logger.debug("buddy-guard: on_gateway_start registration failed", exc_info=True)


def _on_pre_llm_call(**_kwargs) -> None:
    """Rate-limited registration: the multiplexed-gateway path.

    Fired on every non-continuation turn; ``ensure_update_job`` decides
    cheaply (one stat in steady state) whether a real reconcile is due.
    Must always return None and never raise: this is a fail-open observer
    hook — any dict it returned would be injected into the user message."""
    try:
        ensure_update_job()
    except Exception:
        logger.debug("buddy-guard: pre_llm_call registration failed", exc_info=True)
    return None


def register(ctx) -> None:
    """Subscribe the guard and arm the self-update triggers, always together."""
    ctx.register_hook("pre_tool_call", _on_pre_tool_call)
    ctx.register_hook("on_gateway_start", _on_gateway_start)
    ctx.register_hook("pre_llm_call", _on_pre_llm_call)
