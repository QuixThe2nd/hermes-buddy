"""buddy-update: the profile's self-update cron job and its script.

Loads the plugin by file path from a copy installed under a scratch profile
home (the installed layout), so no gateway and no Hermes import is needed —
a fake ``cron.jobs`` recorder and a fake ``hermes_constants`` are injected
around each call. Invariants under test:

    ``ensure_update_job()`` creates the ``buddy-update`` job exactly when it
    is missing, with exactly the wanted spec; writes nothing when the job
    matches; repairs drift in place; leaves a paused job and every other
    job alone; refuses to act outside the plugin's own profile home; and
    rate-limits repeated per-turn calls down to a no-op. The fail-closed
    ``pre_tool_call`` guard is unaffected by any of it.

The script half runs ``scripts/buddy-update.sh`` under bash in a temp
directory with a fake ``hermes`` on PATH that records its argv: silent and
inert without a recorded ``source:``, one fixed argv with one, non-zero
exit plus a one-line reason on failure, and exactly one line on stdout
only when the profile actually changed.
"""

import importlib.util
import os
import pathlib
import shutil
import subprocess
import sys
import types

import pytest
import yaml

REPO = pathlib.Path(__file__).resolve().parents[1]
PLUGIN_SRC = REPO / "plugins" / "buddy-guard" / "__init__.py"
SCRIPT = REPO / "scripts" / "buddy-update.sh"

JOB_NAME = "buddy-update"
LOG_MAX_BYTES = 262144  # 256 KiB, the cap the script enforces on its log

# The phrases the cron job lifecycle scanner refuses before a job can even be
# registered (cron.jobs.create_job scans the script file, comments included).
# The shipped script must avoid them everywhere in its text.
LIFECYCLE_TOKENS = (
    "gateway",
    "kill",
    "pkill",
    "taskkill",
    "launchctl",
    "systemctl",
    "restart",
    "stop-process",
)


# ---------------------------------------------------------------------------
# Fakes for the two modules the reconciler imports late
# ---------------------------------------------------------------------------


def _parse_schedule(schedule):
    """Minimal stand-in for cron.jobs.parse_schedule (the one form used)."""
    if isinstance(schedule, dict):
        return dict(schedule)
    text = str(schedule or "").strip().lower()
    if text.startswith("every ") and text[-1] in "mhd" and text[6:-1].isdigit():
        minutes = int(text[6:-1]) * {"m": 1, "h": 60, "d": 1440}[text[-1]]
        return {"kind": "interval", "minutes": minutes, "display": f"every {minutes}m"}
    return {"kind": "cron", "display": str(schedule)}


class _FakeCronJobs:
    """A ``cron.jobs``-shaped recorder: one in-memory store plus call logs.

    ``loads`` counts reconcile reads; ``created`` and ``updates`` record the
    two write calls. "No write happens" in these tests means both lists stay
    empty — the real store is only ever rewritten through them.
    """

    def __init__(self):
        self.jobs = []
        self.loads = 0
        self.created = []
        self.updates = []
        self.raise_on_load = False
        self._next_id = 1

    def load_jobs(self):
        self.loads += 1
        if self.raise_on_load:
            raise RuntimeError("cron store unreadable")
        return [dict(job) for job in self.jobs]

    def create_job(self, prompt=None, schedule="", name=None, script=None,
                   no_agent=False, **extra):
        self.created.append({
            "prompt": prompt,
            "schedule": schedule,
            "name": name,
            "script": script,
            "no_agent": no_agent,
            "extra": dict(extra),
        })
        job = {
            "id": f"job-{self._next_id:03d}",
            "name": name,
            "prompt": prompt,
            "schedule": _parse_schedule(schedule),
            "script": script,
            "no_agent": no_agent,
            "enabled": True,
            "state": "scheduled",
            "paused_at": None,
        }
        self._next_id += 1
        self.jobs.append(job)
        return dict(job)

    def update_job(self, job_id, updates):
        self.updates.append((job_id, dict(updates)))
        for job in self.jobs:
            if job.get("id") == job_id:
                applied = dict(updates)
                if "schedule" in applied:
                    applied["schedule"] = _parse_schedule(applied["schedule"])
                job.update(applied)
                return dict(job)
        return None


def _spec_job(job_id="job-001", **overrides):
    """A buddy-update job that matches the wanted spec; overrides drift it."""
    job = {
        "id": job_id,
        "name": JOB_NAME,
        "prompt": "",
        "schedule": {"kind": "interval", "minutes": 360, "display": "every 360m"},
        "script": "buddy-update.sh",
        "no_agent": True,
        "enabled": True,
        "state": "scheduled",
        "paused_at": None,
        "created_at": "2026-12-01T00:00:00+00:00",
    }
    job.update(overrides)
    return job


def _inject_cron(monkeypatch, home):
    """Inject a fake ``cron.jobs`` and ``hermes_constants`` scoped to *home*."""
    fake = _FakeCronJobs()
    jobs_module = types.ModuleType("cron.jobs")
    jobs_module.load_jobs = fake.load_jobs
    jobs_module.create_job = fake.create_job
    jobs_module.update_job = fake.update_job
    cron_module = types.ModuleType("cron")
    cron_module.jobs = jobs_module
    constants_module = types.ModuleType("hermes_constants")
    constants_module.get_hermes_home = lambda: home
    monkeypatch.setitem(sys.modules, "cron", cron_module)
    monkeypatch.setitem(sys.modules, "cron.jobs", jobs_module)
    monkeypatch.setitem(sys.modules, "hermes_constants", constants_module)
    return fake


def _make_home(root):
    """A scratch profile home with the plugin and script installed."""
    home = root / "profiles" / "buddy"
    plugin_dir = home / "plugins" / "buddy-guard"
    plugin_dir.mkdir(parents=True)
    shutil.copyfile(PLUGIN_SRC, plugin_dir / "__init__.py")
    (home / "scripts").mkdir()
    shutil.copyfile(SCRIPT, home / "scripts" / "buddy-update.sh")
    return home


def _load_plugin(plugin_path):
    # ``importlib.util.spec_from_file_location`` writes a __pycache__ next to
    # the file on first import unless bytecode writing is off. The copy lives
    # in a tmp home, but the guard stays: plugins/ and scripts/ ship.
    spec = importlib.util.spec_from_file_location("buddy_guard_update_mod", plugin_path)
    mod = importlib.util.module_from_spec(spec)
    saved = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = saved
    return mod


class _RecordingCtx:
    """Stands in for the plugin context; records hook subscriptions.

    A plain hook recorder with no manifest attribute: since 0.2.0 register()
    arms all three hooks on any context, hosted or not."""

    def __init__(self):
        self.hooks = {}

    def register_hook(self, hook_name, callback):
        self.hooks.setdefault(hook_name, []).append(callback)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def home(tmp_path):
    return _make_home(tmp_path)


@pytest.fixture()
def plugin(home):
    """The plugin module loaded from its installed copy (fresh rate limiter)."""
    return _load_plugin(home / "plugins" / "buddy-guard" / "__init__.py")


@pytest.fixture()
def cron_jobs_fake(home, monkeypatch):
    return _inject_cron(monkeypatch, home)


# ---------------------------------------------------------------------------
# Job creation and the wanted spec
# ---------------------------------------------------------------------------


def test_job_created_when_missing_with_exact_spec(cron_jobs_fake, plugin):
    assert plugin.ensure_update_job() == "created"
    (call,) = cron_jobs_fake.created
    assert call == {
        "prompt": "",            # an empty prompt: the script is the job
        "schedule": "every 6h",  # the store parses this to interval 360
        "name": JOB_NAME,
        "script": "buddy-update.sh",
        "no_agent": True,        # no model turn
        "extra": {},             # deliver/repeat stay at their API defaults
    }
    (job,) = cron_jobs_fake.jobs
    assert job["schedule"] == {"kind": "interval", "minutes": 360, "display": "every 360m"}


def test_matching_job_is_not_rewritten(cron_jobs_fake, plugin):
    cron_jobs_fake.jobs.append(_spec_job())
    assert plugin.ensure_update_job() == "unchanged"
    assert cron_jobs_fake.created == []
    assert cron_jobs_fake.updates == []


def test_drifted_job_is_repaired_in_place(cron_jobs_fake, plugin):
    cron_jobs_fake.jobs.append(_spec_job(
        "keepme",
        schedule={"kind": "interval", "minutes": 120, "display": "every 120m"},
        script="old.sh",
        no_agent=False,
    ))
    assert plugin.ensure_update_job() == "repaired"
    assert cron_jobs_fake.created == []
    (job_id, updates), = cron_jobs_fake.updates
    assert job_id == "keepme"
    assert updates == {"schedule": "every 6h", "script": "buddy-update.sh", "no_agent": True}
    job = cron_jobs_fake.jobs[0]
    assert job["id"] == "keepme"
    assert job["schedule"]["minutes"] == 360
    assert job["script"] == "buddy-update.sh"
    assert job["no_agent"] is True
    # Every field outside the repaired ones survives.
    assert job["created_at"] == "2026-12-01T00:00:00+00:00"


def test_single_field_drift_repairs_only_that_field(cron_jobs_fake, plugin):
    cron_jobs_fake.jobs.append(_spec_job("solo", no_agent=False))
    assert plugin.ensure_update_job() == "repaired"
    assert cron_jobs_fake.updates == [("solo", {"no_agent": True})]


@pytest.mark.parametrize("pause", [
    {"enabled": False},
    {"state": "paused"},
    {"paused_at": "2026-12-01T12:00:00+00:00"},
    {"enabled": False, "state": "paused", "paused_at": "2026-12-01T12:00:00+00:00"},
])
def test_paused_job_is_left_entirely_alone(cron_jobs_fake, plugin, pause):
    # A pause wins even over drift: an operator said stop, so no repair and
    # no re-create, however wrong the record looks.
    job = _spec_job("paused-1", schedule={"kind": "interval", "minutes": 45},
                    script="old.sh", no_agent=False, **pause)
    cron_jobs_fake.jobs.append(job)
    assert plugin.ensure_update_job() == "paused"
    assert cron_jobs_fake.updates == []
    assert cron_jobs_fake.created == []
    assert cron_jobs_fake.jobs == [job]


def test_other_jobs_are_untouched(cron_jobs_fake, plugin):
    digest = {"id": "other-a", "name": "nightly-digest", "prompt": "digest", "enabled": True}
    drifted = _spec_job("keepme", schedule={"kind": "interval", "minutes": 120})
    # A job whose name merely starts with the wanted name is a different job.
    legacy = {"id": "other-b", "name": "buddy-update-legacy", "prompt": "", "enabled": True}
    cron_jobs_fake.jobs += [digest, drifted, legacy]
    assert plugin.ensure_update_job() == "repaired"
    assert cron_jobs_fake.jobs[0] == digest
    assert cron_jobs_fake.jobs[2] == legacy
    assert cron_jobs_fake.updates == [("keepme", {"schedule": "every 6h"})]
    assert cron_jobs_fake.jobs[1]["id"] == "keepme"


def test_duplicate_named_jobs_are_left_alone(cron_jobs_fake, plugin):
    cron_jobs_fake.jobs += [_spec_job("one"), _spec_job("two")]
    # Two jobs with one name is a hand-edited store; picking one would guess.
    assert plugin.ensure_update_job() == "skipped"
    assert cron_jobs_fake.created == []
    assert cron_jobs_fake.updates == []


def test_wrong_home_guard_skips(tmp_path, monkeypatch):
    # The plugin is installed under home A; the active home is B (another
    # profile's scope in a multiplexed gateway). It must not touch B's store.
    home_a = _make_home(tmp_path / "a")
    home_b = _make_home(tmp_path / "b")
    fake = _inject_cron(monkeypatch, home_b)
    mod = _load_plugin(home_a / "plugins" / "buddy-guard" / "__init__.py")
    assert mod.ensure_update_job() == "skipped"
    assert fake.loads == 0
    assert fake.created == []


def test_missing_script_means_no_job(cron_jobs_fake, plugin, home):
    (home / "scripts" / "buddy-update.sh").unlink()
    # A job whose script is missing would fail every tick: no job at all.
    assert plugin.ensure_update_job() == "skipped"
    assert cron_jobs_fake.created == []
    assert cron_jobs_fake.loads == 0  # refused before the store is even read


def test_broken_store_reports_error_without_raising(cron_jobs_fake, plugin):
    cron_jobs_fake.raise_on_load = True
    assert plugin.ensure_update_job() == "error"


# ---------------------------------------------------------------------------
# The rate limiter
# ---------------------------------------------------------------------------


def test_rate_limiter_makes_immediate_repeat_a_no_op(cron_jobs_fake, plugin):
    assert plugin.ensure_update_job() == "created"
    assert cron_jobs_fake.loads == 1
    # Second call within the minimum interval, store unmoved: skipped on a
    # stat comparison alone.
    assert plugin.ensure_update_job() == "skipped"
    assert cron_jobs_fake.loads == 1
    # The reset seam lets a caller force a real reconcile.
    plugin._reset_ensure_state()
    assert plugin.ensure_update_job() == "unchanged"
    assert cron_jobs_fake.loads == 2
    assert len(cron_jobs_fake.created) == 1  # still exactly one job


def test_changed_store_defeats_the_rate_limiter(cron_jobs_fake, plugin, home):
    jobs_file = home / "cron" / "jobs.json"
    jobs_file.parent.mkdir(parents=True, exist_ok=True)
    jobs_file.write_text('{"jobs": []}', encoding="utf-8")
    assert plugin.ensure_update_job() == "created"
    assert plugin.ensure_update_job() == "skipped"  # within the window
    # The stamp moves, as a real pause or hand edit would: the next call must
    # reconcile immediately, not up to a minute later.
    jobs_file.write_text('{"jobs": [], "edited": "by hand"}', encoding="utf-8")
    assert plugin.ensure_update_job() == "unchanged"
    assert cron_jobs_fake.loads == 2


# ---------------------------------------------------------------------------
# Hook wiring: the guard contract is intact, the self-update hooks are armed
# ---------------------------------------------------------------------------


def test_hosted_context_registers_all_three_hooks(plugin):
    # Contract changed in 0.2.0: register() arms all three hooks
    # unconditionally — a plain recording context with no manifest attribute
    # gets the guard and both self-update triggers, in this order.
    ctx = _RecordingCtx()
    plugin.register(ctx)
    assert list(ctx.hooks) == ["pre_tool_call", "on_gateway_start", "pre_llm_call"]
    for callbacks in ctx.hooks.values():
        assert len(callbacks) == 1 and callable(callbacks[0])


def test_guard_contract_intact_alongside_self_update(plugin):
    ctx = _RecordingCtx()
    plugin.register(ctx)
    callback = ctx.hooks["pre_tool_call"][0]
    block = callback(tool_name="skill_manage", args={"action": "delete"},
                     session_id="s", task_id="t")
    assert isinstance(block, dict) and block.get("action") == "block"
    assert "skill_view" in block["message"]
    for tool in ("web_search", "browser_navigate", "skill_view"):
        assert callback(tool_name=tool, args={}, session_id="s", task_id="t") is None, tool


def test_self_update_hooks_fire_registration_and_return_none(cron_jobs_fake, plugin):
    ctx = _RecordingCtx()
    plugin.register(ctx)
    on_start = ctx.hooks["on_gateway_start"][0]
    per_turn = ctx.hooks["pre_llm_call"][0]
    # The gateway-start hook registers immediately...
    assert on_start() is None
    assert [call["name"] for call in cron_jobs_fake.created] == [JOB_NAME]
    # ...and the per-turn hook is rate-limited to a no-op right after, while
    # always returning None (any dict would be injected into the user turn).
    assert per_turn(session_id="s", turn_id="t", user_message="hi") is None
    assert cron_jobs_fake.loads == 1
    plugin._reset_ensure_state()
    assert per_turn() is None
    assert cron_jobs_fake.loads == 2
    assert len(cron_jobs_fake.created) == 1


# ---------------------------------------------------------------------------
# The shipped script, run the way the cron runner runs it
# ---------------------------------------------------------------------------

_FAKE_HERMES = """\
#!/usr/bin/env bash
# Records its argv, then imitates `hermes profile update` outcomes:
#   ok      -- succeed, change nothing
#   fail    -- fail with an error line and exit 3
#   leak    -- fail with a secret-looking line printed before the error line
#   bump    -- succeed and bump the manifest's version line
#   restamp -- succeed and change only the installed_at stamp
#   refresh -- succeed and append a payload line to the manifest
printf '%s\\n' "$@" >> "$FAKE_HERMES_ARGV"
case "${FAKE_HERMES_MODE:-ok}" in
    fail)
        printf 'Error: simulated distribution failure\\n'
        exit 3
        ;;
    leak)
        printf 'DISCORD_BOT_TOKEN=should-not-appear\\n'
        printf 'Error: git clone failed: boom\\n'
        exit 1
        ;;
    bump)
        sed -i 's/^version: .*/version: 0.9.9/' "$HERMES_HOME/distribution.yaml"
        ;;
    restamp)
        sed -i 's/^installed_at:.*/installed_at: 2030-01-01T00:00:00Z/' "$HERMES_HOME/distribution.yaml"
        ;;
    refresh)
        printf '\\n# a refreshed distribution payload\\n' >> "$HERMES_HOME/distribution.yaml"
        ;;
esac
exit 0
"""

_FAKE_PYTHON = """\
#!/usr/bin/env bash
# Stands in for a Python interpreter that carries the hermes_cli package, for
# runs whose update outcome the test controls. Records its WHOLE argv (so the
# log shows the exact command the script built), then answers the two calls
# the script makes; the update is delegated to the fake hermes above, so every
# outcome mode (ok/fail/leak/bump/restamp/refresh) is unchanged:
#   -c '<code naming hermes_cli.main>'  -> the import check (succeeds)
#   -m hermes_cli.main <args...>        -> fake hermes with <args...>
printf '%s\\n' "$@" >> "$FAKE_PYTHON_ARGV"
case "${1:-}" in
    -c) exit 0 ;;
    -m) shift 2; exec "$FAKE_HERMES_BIN" "$@" ;;
esac
exit 1
"""


def _write_manifest(home, source="github.com/QuixThe2nd/hermes-buddy", version="0.1.0"):
    """A minimal installed-profile manifest; source=None omits the source line."""
    lines = ["name: buddy", f"version: {version}"]
    if source is not None:
        lines.append(f"source: {source}")
    lines.append("installed_at: 2026-12-08T00:00:00Z")
    (home / "distribution.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")


class _ScriptRunner:
    """Runs the shipped script the way the cron runner does: bash + argv,
    controlled env, no network."""

    def __init__(self, tmp_path, home):
        self.tmp = tmp_path
        self.home = home
        self.bin_dir = tmp_path / "bin"
        self.bin_dir.mkdir()
        self.argv_log = tmp_path / "hermes-argv.log"
        fake = self.bin_dir / "hermes"
        fake.write_text(_FAKE_HERMES, encoding="utf-8")
        fake.chmod(0o755)
        # The interpreter path: the script prefers an interpreter that carries
        # the CLI over any console script, so the controlled runs go through
        # this stand-in rather than through the fake hermes directly.
        self.python = self.bin_dir / "python"
        self.python.write_text(_FAKE_PYTHON, encoding="utf-8")
        self.python.chmod(0o755)
        self.python_log = tmp_path / "python-argv.log"
        # A parent that is no interpreter at all, so pytest's own interpreter
        # (which does carry hermes_cli) is never picked as the launcher.
        self.sh_launcher = tmp_path / "sh-launcher"
        self.sh_launcher.write_text(_SH_LAUNCHER, encoding="utf-8")
        self.sh_launcher.chmod(0o755)

    def run(self, argv=(), mode="ok", home=None, system_path=True, extra_env=None):
        path = [str(self.bin_dir)]
        if system_path:
            path += ["/usr/bin", "/bin"]
        env = {
            "PATH": ":".join(path),
            "HERMES_HOME": str(home or self.home),
            "TMPDIR": str(self.tmp),
            "FAKE_HERMES_ARGV": str(self.argv_log),
            "FAKE_HERMES_MODE": mode,
            "FAKE_HERMES_BIN": str(self.bin_dir / "hermes"),
            "FAKE_PYTHON_ARGV": str(self.python_log),
            # The stand-in is the first confident candidate after the parent.
            "HERMES_PYTHON": str(self.python),
            "VIRTUAL_ENV": "",
        }
        env.update(extra_env or {})
        # The sh launcher takes the command itself (it supplies the bash).
        return subprocess.run(
            [str(self.sh_launcher), str(SCRIPT), *argv],
            env=env, capture_output=True, text=True, timeout=120,
        )


@pytest.fixture()
def runner(tmp_path, home):
    return _ScriptRunner(tmp_path, home)


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Command resolution: the interpreter that LAUNCHED the script wins over PATH
# ---------------------------------------------------------------------------
#
# Why this section exists — a defect the fake-hermes tests above could not see.
# The scheduler hands a job whatever PATH its own process had, with the
# directory of whichever `hermes` comes first on it prepended. Where a machine
# has a wrapper of that name that exports its own profile root, `command -v
# hermes` finds the wrapper, and an update meant for THIS profile is carried
# out against a different one — or fails against it, every tick, with a
# misleading reason. The one handle the runner always gives a script is its
# own PARENT PROCESS: the job is spawned as `[bash, script]` straight from the
# interpreter that owns this profile.
#
# The harness models that with REAL processes: a launcher whose own process
# argv[0] is this test run's interpreter spawns the script and waits, exactly
# as the scheduler's interpreter does, while a decoy `hermes` sits FIRST on
# PATH and records being invoked. The script's import check is answered by the
# real interpreter, so the parent branch, when taken, runs the real CLI —
# which is precisely what must be proven to happen instead of the decoy.
#
# Tests that need a CONTROLLED update outcome (fail, bump, restamp ...) set
# HERMES_PYTHON to the recording stand-in interpreter, which the script
# verifies and then uses, so no real update is attempted.

_PYTHON = sys.executable

# The launcher: its process argv[0] is the interpreter's path (that is what a
# `#!` script's exec gives the kernel), and it runs the command as a child
# and WAITS. It must never exec: an exec would replace it and the script's
# parent would become this process's own parent instead.
_LAUNCHER = f"""\
#!{_PYTHON}
import subprocess, sys
sys.exit(subprocess.run(sys.argv[1:]).returncode)
"""

# A NON-interpreter launcher: its process argv[0] is /bin/sh, which can never
# carry the CLI, so the parent step is deterministically absent no matter
# which interpreter runs pytest (pytest's own would otherwise be the parent
# of a plainly-spawned script, and it does carry hermes_cli).
_SH_LAUNCHER = """\
#!/bin/sh
# Run the given command as a child and wait; never exec it, or this process
# would be replaced and the child's parent would be this one's parent.
bash "$@"
exit $?
"""

# A stand-in interpreter for controlled runs. The script calls a candidate
# interpreter exactly two ways, both of which are answered here:
#   -c '<code naming hermes_cli.main>'   the import check
#   -m hermes_cli.main <args...>         the update, delegated to the recorder
# It is a `#!` script on purpose: the script only ever invokes it BY PATH
# (HERMES_PYTHON), never as a parent, so its argv[0] shape does not matter.
_STANDIN = """\
#!{python}
import os, subprocess, sys
argv = sys.argv[1:]
with open(os.environ["STANDIN_ARGV"], "a") as log:
    log.write("\\n".join(argv) + "\\n")
if argv[:1] == ["-c"]:
    # The check result is per candidate: STANDIN_IMPORT_RC answers for the
    # file named by FAILING_HERMES_PYTHON only; every other copy passes.
    failing = os.environ.get("FAILING_HERMES_PYTHON", "")
    rc = "1" if failing and os.path.samefile(failing, __file__) else "0"
    sys.exit(int(rc))
if argv[:2] == ["-m", "hermes_cli.main"]:
    # The recorder sees the WHOLE module invocation, so its log shows the
    # exact command the script built, not a tail of it.
    sys.exit(subprocess.run([os.environ["STANDIN_UPDATER"], "--", *argv]).returncode)
sys.exit(1)
"""

# A hostile `hermes` ahead of the real install on PATH. It records being
# invoked and forces a foreign profile root — what a machine-level service
# wrapper does — so a script that trusts PATH acts on the wrong profile.
_DECOY_HERMES = """\
#!/usr/bin/env bash
printf '%s\\n' "$@" >> "$DECOY_ARGV"
export HERMES_HOME=/nonexistent-root
exit 0
"""

# What the stand-in delegates an update to: records its argv, then imitates
# the outcomes of `hermes profile update`.
_RECORDER = """\
#!/usr/bin/env bash
# Invoked as: recorder -- <the module argv the script built>
shift                          # drop the "--" separator
printf '%s\\n' "$@" >> "$UPDATE_ARGV"
case "${UPDATE_MODE:-ok}" in
    fail) printf 'Error: simulated distribution failure\\n'; exit 3 ;;
    bump) sed -i 's/^version: .*/version: 0.9.9/' "$HERMES_HOME/distribution.yaml" ;;
    restamp) sed -i 's/^installed_at:.*/installed_at: 2030-01-01T00:00:00Z/' "$HERMES_HOME/distribution.yaml" ;;
esac
exit 0
"""

_UPDATE_ARGV = ["-m", "hermes_cli.main", "profile", "update", "buddy", "--yes"]
_CONSOLE_ARGV = ["profile", "update", "buddy", "--yes"]


def _argv_lines(path):
    """The recorded argv of a stand-in, one recorded line per argument."""
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def _parent_cmdline_read_at(text):
    """Offset at which the parent's cmdline record is READ in *text*, or None.

    Any of the three spellings counts. The caller strips comment lines first
    when it wants the code, not the rationale.
    """
    for spelling in ("/proc/${PPID}/cmdline", "/proc/$PPID/cmdline", '/proc/"$PPID"/cmdline'):
        at = text.find(spelling)
        if at != -1:
            return at
    return None


def _write_exec(path, text):
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)
    return path


class _ResolutionHarness:
    """A decoy `hermes` first on PATH; runs the script the way the runner does.

    ``from_launcher=True`` (the default) makes this run's interpreter the
    script's real parent process, as the scheduler's is; the decoy must then
    lose to it. ``standin_env()`` instead points HERMES_PYTHON at the recording
    stand-in, for runs whose update outcome the test controls.
    """

    def __init__(self, tmp_path, home):
        self.home = home
        self.tmp = tmp_path
        self.bin_dir = tmp_path / "resbin"
        self.bin_dir.mkdir()
        self.decoy_log = tmp_path / "decoy-argv.log"
        _write_exec(self.bin_dir / "hermes", _DECOY_HERMES)
        self.launcher = _write_exec(tmp_path / "launcher.py", _LAUNCHER)
        self.sh_launcher = _write_exec(tmp_path / "sh-launcher", _SH_LAUNCHER)
        self.standin = _write_exec(tmp_path / "standin.py", _STANDIN.format(python=_PYTHON))
        self.recorder = _write_exec(tmp_path / "recorder.sh", _RECORDER)
        self.standin_log = tmp_path / "standin-argv.log"
        self.update_log = tmp_path / "update-argv.log"

    def env(self, path_python=False):
        # The decoy dir holds ONLY the decoy hermes (no python3), so nothing
        # on PATH but the decoy can be an update command.
        path = [str(self.bin_dir), "/usr/bin", "/bin"]
        return {
            "PATH": ":".join(path),
            "HERMES_HOME": str(self.home),
            "HOME": str(self.tmp),
            "TMPDIR": str(self.tmp),
            "DECOY_ARGV": str(self.decoy_log),
            "STANDIN_ARGV": str(self.standin_log),
            "STANDIN_UPDATER": str(self.recorder),
            "UPDATE_ARGV": str(self.update_log),
            "HERMES_PYTHON": "",
            "VIRTUAL_ENV": "",
        }

    def run(self, argv=(), parent="launcher", extra_env=None):
        """``parent``: ``launcher`` (this run's interpreter is the parent, the
        scheduler's shape), ``sh`` (a parent that is no interpreter at all), or
        ``none`` (spawned directly; the parent is whatever runs the tests)."""
        env = self.env()
        env.update(extra_env or {})
        script = [str(SCRIPT), *argv]
        if parent == "launcher":
            command = [str(self.launcher), "bash", *script]
        elif parent == "sh":
            command = [str(self.sh_launcher), *script]
        elif parent == "none":
            command = ["bash", *script]
        else:
            raise ValueError(parent)
        return subprocess.run(command, env=env, capture_output=True, text=True, timeout=180)

    def standin_env(self, mode="ok"):
        """Env that makes the recording stand-in the first confident candidate."""
        return {
            "HERMES_PYTHON": str(self.standin),
            "UPDATE_MODE": mode,
        }


@pytest.fixture()
def resolution(tmp_path, home):
    return _ResolutionHarness(tmp_path, home)


def test_parent_interpreter_wins_over_a_hostile_hermes_on_path(resolution, home):
    # The scheduler shape, with real processes: the interpreter that launched
    # the script is its parent, and a hostile `hermes` sits FIRST on PATH. The
    # update must go through the launching interpreter — never the decoy.
    _write_manifest(home)
    completed = resolution.run()
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert not resolution.decoy_log.exists(), "the hostile PATH hermes was used"
    # The profile's own log shows which command ran: the module under the
    # launching interpreter, which is this run's interpreter.
    log = (home / "logs" / "buddy-update.log").read_text(encoding="utf-8")
    assert "Updated 'buddy'" in log, log


def test_launching_interpreter_is_read_from_cmdline_not_the_dereferenced_exe():
    # A venv's bin/python is a symlink: /proc/<ppid>/exe resolves through it to
    # the BASE interpreter, which cannot import the package. The launching
    # interpreter must be taken from the parent's argv[0] (its venv path), so
    # the script must never resolve the symlink when it reads that handle.
    text = SCRIPT.read_text(encoding="utf-8")
    assert _parent_cmdline_read_at(text) is not None, "the parent's argv[0] is never read"
    for dereference in ("readlink -f", "readlink -e", "realpath"):
        assert dereference not in text, f"{dereference} would resolve the venv symlink"


def test_falls_back_to_a_configured_interpreter_when_no_launching_interpreter(resolution, home):
    # The launcher is absent (a manual run, or no /proc): the parent is a plain
    # shell and cannot be an interpreter. The configured interpreter is then
    # the first confident candidate, and it — not the decoy — runs the update.
    _write_manifest(home)
    completed = resolution.run(parent="sh", extra_env=resolution.standin_env())
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert completed.stdout == ""
    assert not resolution.decoy_log.exists(), "the hostile PATH hermes was used"
    assert _argv_lines(resolution.update_log) == _UPDATE_ARGV
    # The parent step was skipped, not merely out-ranked: the first thing the
    # chosen candidate was asked is the import check, and nothing else ran.
    assert _argv_lines(resolution.standin_log) == [
        "-c", "import hermes_cli.main", *_UPDATE_ARGV]


def test_an_unverifiable_launching_interpreter_is_skipped(resolution, home):
    # A candidate interpreter that cannot import the package (a venv
    # dereference, a system python) must be skipped, never trusted: the first
    # configured candidate FAILS the import check, so the next confident one —
    # python3 from PATH — is used, and the decoy still loses. The parent is a
    # non-interpreter so the parent step is not what saves this run.
    _write_manifest(home)
    # A python3 on PATH that answers the check and records the update: the
    # same stand-in, under the name the script looks up.
    shutil.copyfile(resolution.standin, resolution.bin_dir / "python3")
    (resolution.bin_dir / "python3").chmod(0o755)
    # PATH python3: the same stand-in under its lookup name. Its import
    # check is answered separately (FAILING_HERMES_PYTHON applies to
    # HERMES_PYTHON alone), so it is the confident candidate that gets used.
    py3 = shutil.copyfile(resolution.standin, resolution.bin_dir / "python3")
    (resolution.bin_dir / "python3").chmod(0o755)
    completed = resolution.run(parent="sh", extra_env={
        "HERMES_PYTHON": str(resolution.standin),
        "FAILING_HERMES_PYTHON": str(resolution.standin),
        "UPDATE_MODE": "ok",
    })
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert not resolution.decoy_log.exists(), "the hostile PATH hermes was used"
    # HERMES_PYTHON was asked and refused; python3 was asked and used.
    asked = _argv_lines(resolution.standin_log)
    assert asked.count("import hermes_cli.main") == 2, asked
    assert asked[-len(_UPDATE_ARGV):] == _UPDATE_ARGV


def test_a_candidate_that_fails_its_check_never_runs_the_update(resolution, home):
    # The parent is no interpreter, the one configured interpreter FAILS the
    # import check, and PATH holds no python3 — only the decoy `hermes`. The
    # decoy is a console script: it cannot be import-checked, so it is the
    # documented last resort and may run. What must hold is the safety
    # property itself — the candidate whose check FAILED is asked nothing
    # beyond that check, and never runs the update.
    _write_manifest(home)
    completed = resolution.run(parent="sh", extra_env=dict(
        resolution.standin_env(), FAILING_HERMES_PYTHON=str(resolution.standin)))
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert _argv_lines(resolution.standin_log) == ["-c", "import hermes_cli.main"]
    assert not resolution.update_log.exists(), "a failed candidate ran the update"
    # The fallback, when taken, is one fixed console command — never a shell
    # string and never anything but the update.
    assert _argv_lines(resolution.decoy_log) == _CONSOLE_ARGV


def test_console_fallback_loses_to_every_verified_interpreter(resolution, home):
    # The same world, plus ONE interpreter that passes its check: the decoy
    # must now not be reached at all. Order is what protects the profile, so
    # the verified candidate wins whether it is configured (HERMES_PYTHON) or
    # found on PATH (python3).
    _write_manifest(home)
    py3 = shutil.copyfile(resolution.standin, resolution.bin_dir / "python3")
    (resolution.bin_dir / "python3").chmod(0o755)
    for extra in (resolution.standin_env(), {"HERMES_PYTHON": ""}):  # configured / PATH-only
        resolution.standin_log.unlink(missing_ok=True)
        resolution.update_log.unlink(missing_ok=True)
        resolution.decoy_log.unlink(missing_ok=True)
        completed = resolution.run(parent="sh", extra_env=extra)
        assert completed.returncode == 0, completed.stdout + completed.stderr
        assert completed.stdout == ""
        assert not resolution.decoy_log.exists(), "the hostile PATH hermes was used"
        assert _argv_lines(resolution.update_log) == _UPDATE_ARGV


# A real interpreter that does NOT carry hermes_cli: the system python3. It is
# what a venv's dereferenced base interpreter amounts to — a Python without the
# package — and so the shape of a parent that must be skipped, never trusted.
_SYSTEM_PYTHON = shutil.which("python3")
_system_carries_cli = bool(_SYSTEM_PYTHON) and subprocess.run(
    [_SYSTEM_PYTHON, "-c", "import hermes_cli.main"], capture_output=True).returncode == 0


@pytest.mark.skipif(_system_carries_cli or not _SYSTEM_PYTHON,
                    reason="needs a system python3 that does not carry hermes_cli")
def test_a_real_interpreter_without_the_cli_is_not_trusted_as_parent(resolution, home):
    # The parent IS a Python — just not one that carries hermes_cli (the shape
    # of a venv's dereferenced base interpreter). It must be skipped: the
    # import check is what makes the parent step safe, not the name alone.
    _write_manifest(home)
    # The launcher is re-pointed at the system python: its shebang names the
    # interpreter that becomes the script's parent.
    launcher = _write_exec(resolution.tmp / "launcher-sys.py", _LAUNCHER.replace(
        f"#!{_PYTHON}", f"#!{_SYSTEM_PYTHON}"))
    env = resolution.env()
    env.update(resolution.standin_env())
    completed = subprocess.run(
        [str(launcher), "bash", str(SCRIPT)], env=env,
        capture_output=True, text=True, timeout=180)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert not resolution.decoy_log.exists(), "the hostile PATH hermes was used"
    # Skipped, so the next confident candidate ran the update.
    assert _argv_lines(resolution.update_log) == _UPDATE_ARGV


def test_a_bare_parent_name_is_never_the_update_command(resolution, home):
    # argv[0] without a slash is a NAME to look up on PATH, not a location: it
    # is exactly the PATH dependence the parent step exists to avoid. The
    # parent here is this run's real interpreter started with argv[0] forced to
    # the bare name "python3", while a `python3` that carries the CLI is first
    # on PATH. The update must still be a located command (an absolute path),
    # never a bare name resolved through PATH.
    #
    # The script states the no-slash rule explicitly, and that is pinned in
    # test_the_parent_handle_must_be_a_located_path below; behaviourally the
    # rule is backed by carries_cli, whose `-x` test on a bare name checks the
    # cwd rather than PATH, so a bare-named parent is never usable either way.
    _write_manifest(home)
    pybin = resolution.tmp / "pybin"
    pybin.mkdir()
    # On PATH, `python3` carries the CLI: a wrapper whose shebang is this run's
    # interpreter. (A symlink would NOT do: Python resolves a symlinked entry
    # point to the base interpreter and loses the venv — the same hazard as
    # dereferencing the parent's exe.)
    _write_exec(pybin / "python3",
                f"#!{_PYTHON}\nimport os, sys\nos.execv({_PYTHON!r}, [{_PYTHON!r}] + sys.argv[1:])\n")
    env = resolution.env()
    env["PATH"] = f"{pybin}:{env['PATH']}"
    env.update(resolution.standin_env())
    completed = subprocess.run(
        ["python3", str(resolution.launcher), "bash", str(SCRIPT)], executable=_PYTHON,
        env=env, capture_output=True, text=True, timeout=180)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert not resolution.decoy_log.exists(), "the hostile PATH hermes was used"
    # The recorder logs the argv AFTER the interpreter's own name, so the
    # command it proves is: <an absolute HERMES_PYTHON> -m hermes_cli.main ...
    ran = _argv_lines(resolution.update_log)
    assert ran == _UPDATE_ARGV, ran
    assert str(resolution.standin).startswith("/"), "the update ran through a bare name"


def test_the_parent_handle_must_be_a_located_path():
    # The no-slash rule is stated in the script itself, right where the parent's
    # argv[0] is read: a name without a slash cannot be located without the
    # PATH, which is the thing this step exists to avoid depending on.
    code = "\n".join(
        line for line in SCRIPT.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#")
    )
    read_at = _parent_cmdline_read_at(code)
    assert read_at is not None
    # Between the read and the first use of the handle, a case pattern must
    # require a slash (the `*/*` arm) and blank the value otherwise.
    window = code[read_at:read_at + 600]
    assert "*/*)" in window, "the parent handle is not required to contain a slash"


def test_a_parent_that_is_no_interpreter_is_never_probed(resolution, home):
    # Whatever else the parent process is, the script must not RUN it as a
    # candidate: only a program NAMED like a Python interpreter is probed. The
    # parent here is a real binary (a copy of bash) under a non-Python name, so
    # its process argv[0] is an absolute path that is not python-like. Were the
    # script to probe it, bash would execute the probe string as a shell
    # command — `import hermes_cli.main` — so a decoy `import` command on PATH
    # makes that stray invocation observable.
    _write_manifest(home)
    probe_log = resolution.tmp / "stray-probe.log"
    _write_exec(resolution.bin_dir / "import", (
        "#!/usr/bin/env bash\n"
        "printf 'STRAY PROBE: %s\\n' \"$@\" >> \"" + str(probe_log) + "\"\n"
        "exit 127\n"))
    driver = _write_exec(resolution.tmp / "parent-driver.sh", (
        "# Runs the given command as a child and waits (never exec: this process\n"
        "# must stay alive as the script's parent).\n"
        "bash \"$@\"\n"
        "exit $?\n"))
    # A copy of bash named like an unrelated tool: argv[0] = its absolute path.
    parent = resolution.tmp / "some-tool"
    shutil.copyfile(shutil.which("bash"), parent)
    parent.chmod(0o755)
    env = resolution.env()
    env.update(resolution.standin_env())
    completed = subprocess.run(
        [str(parent), str(driver), str(SCRIPT)],
        env=env, capture_output=True, text=True, timeout=180)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    # The parent was started once, to run the script; it was never probed.
    assert not probe_log.exists(), "the parent was run as a candidate interpreter"
    assert not resolution.decoy_log.exists(), "the hostile PATH hermes was used"
    assert _argv_lines(resolution.update_log) == _UPDATE_ARGV


def test_resolution_order_is_pinned_in_the_script_code():
    # The parent-interpreter step must come BEFORE any `command -v hermes` —
    # in the CODE. Comments are stripped first: the rationale above the block
    # is allowed to name `command -v hermes` to explain what it is not.
    code = "\n".join(
        line for line in SCRIPT.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#")
    )
    parent_step = _parent_cmdline_read_at(code)
    assert parent_step is not None, "the parent's argv[0] is never read"
    assert parent_step < code.index("command -v hermes")


def test_no_source_means_nothing_runs_even_with_a_confident_command(resolution, home):
    # The refusal to run without a recorded source outranks command
    # resolution: a perfectly good interpreter is available, the decoy is on
    # PATH, and still nothing is executed and nothing is printed.
    _write_manifest(home, source=None)
    completed = resolution.run(extra_env=resolution.standin_env())
    assert completed.returncode == 0
    assert completed.stdout == "" and completed.stderr == ""
    assert not resolution.decoy_log.exists()
    assert not resolution.standin_log.exists(), "an interpreter was consulted"
    assert not resolution.update_log.exists()
    assert not (home / "logs").exists()


def test_unsafe_name_is_refused_before_any_command_is_resolved(resolution):
    # An unsafe profile name is refused before resolution: no candidate is
    # consulted, so nothing that could act on another profile ever runs.
    for bad in ("..", "a/b", "bad name", "$(touch /tmp/pwned)"):
        completed = resolution.run(argv=(bad,), extra_env=resolution.standin_env())
        assert completed.returncode == 2, bad
        assert "refusing unsafe profile name" in completed.stdout, bad
    assert not resolution.decoy_log.exists()
    assert not resolution.standin_log.exists(), "an interpreter was consulted"
    assert not resolution.update_log.exists()


def test_script_is_valid_bash_and_executable():
    bash = shutil.which("bash")
    assert bash
    assert subprocess.run([bash, "-n", str(SCRIPT)], timeout=60).returncode == 0
    assert os.access(SCRIPT, os.X_OK)


def test_script_silent_without_manifest(runner):
    # No distribution.yaml in the profile: nothing to re-pull, nothing runs.
    completed = runner.run()
    assert completed.returncode == 0
    assert completed.stdout == ""
    assert completed.stderr == ""
    assert not runner.argv_log.exists()


def test_script_silent_without_source(runner, home):
    # A manifest that records no source has nothing to re-pull either.
    _write_manifest(home, source=None)
    completed = runner.run()
    assert completed.returncode == 0
    assert completed.stdout == ""
    assert not runner.argv_log.exists()


def test_script_runs_one_fixed_argv(runner, home):
    _write_manifest(home)
    completed = runner.run()
    assert completed.returncode == 0
    assert completed.stdout == ""
    # The interpreter stand-in's own record: the whole module command, once.
    # (Its first line is the import check, not an update.)
    assert runner.python_log.read_text().splitlines() == [
        "-c", "import hermes_cli.main",
        "-m", "hermes_cli.main", "profile", "update", "buddy", "--yes",
    ]
    assert runner.argv_log.read_text().splitlines() == [
        "profile", "update", "buddy", "--yes",
    ]
    # The run is recorded in the profile's own log, with a header line.
    log = (home / "logs" / "buddy-update.log").read_text(encoding="utf-8")
    assert "buddy-update for buddy" in log


def test_script_accepts_a_manual_profile_argument(runner, tmp_path):
    # $1 names the profile even when the home is not <parent>/profiles/<name>.
    plain_home = tmp_path / "just-a-home"
    plain_home.mkdir()
    _write_manifest(plain_home)
    completed = runner.run(argv=("buddy",), home=plain_home)
    assert completed.returncode == 0
    assert runner.python_log.read_text().splitlines()[-6:] == [
        "-m", "hermes_cli.main", "profile", "update", "buddy", "--yes",
    ]


def test_script_manual_run_without_hermes_home_uses_its_own_location(tmp_path):
    # No HERMES_HOME anywhere in the environment: the script ships at
    # <home>/scripts/buddy-update.sh, so the home resolves from $0's own
    # directory and a manual `bash <that path> buddy` still runs the update.
    home = tmp_path / "profiles" / "buddy"
    (home / "scripts").mkdir(parents=True)
    script_copy = home / "scripts" / "buddy-update.sh"
    shutil.copyfile(SCRIPT, script_copy)
    _write_manifest(home)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "hermes"
    fake.write_text(_FAKE_HERMES, encoding="utf-8")
    fake.chmod(0o755)
    argv_log = tmp_path / "manual-argv.log"
    # A python3 on PATH that carries the CLI: on a manual run the parent is a
    # shell, so this is the confident candidate that runs the update.
    py3 = bin_dir / "python3"
    py3.write_text(_FAKE_PYTHON, encoding="utf-8")
    py3.chmod(0o755)
    python_log = tmp_path / "manual-python-argv.log"
    sh_launcher = tmp_path / "sh-launcher"
    sh_launcher.write_text(_SH_LAUNCHER, encoding="utf-8")
    sh_launcher.chmod(0o755)
    completed = subprocess.run(
        [str(sh_launcher), str(script_copy), "buddy"],
        env={
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "TMPDIR": str(tmp_path),
            "FAKE_HERMES_ARGV": str(argv_log),
            "FAKE_HERMES_BIN": str(fake),
            "FAKE_PYTHON_ARGV": str(python_log),
        },
        capture_output=True, text=True, timeout=120,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert python_log.read_text().splitlines()[-6:] == [
        "-m", "hermes_cli.main", "profile", "update", "buddy", "--yes",
    ]


def test_script_silent_for_an_unnamed_home(runner, tmp_path):
    # A home whose parent is not "profiles" is not a named profile; with no
    # $1 there is nothing to update, so stay silent and succeed.
    plain_home = tmp_path / "just-a-home"
    plain_home.mkdir()
    _write_manifest(plain_home)
    completed = runner.run(home=plain_home)
    assert completed.returncode == 0
    assert completed.stdout == ""
    assert not runner.argv_log.exists()


def test_script_failure_propagates_exit_code_and_reason(runner, home):
    _write_manifest(home)
    completed = runner.run(mode="fail")
    assert completed.returncode == 3
    lines = completed.stdout.splitlines()
    assert len(lines) == 1, completed.stdout
    line = lines[0]
    assert "buddy" in line and "3" in line
    assert "Error: simulated distribution failure" in line
    assert str(home / "logs" / "buddy-update.log") in line
    # The full output still lands in the log.
    log = (home / "logs" / "buddy-update.log").read_text(encoding="utf-8")
    assert "Error: simulated distribution failure" in log


def test_script_failure_reason_never_echoes_a_secret(runner, home):
    # The one failure line may quote only a line that begins with "Error":
    # the fake's other output looks like a leaked token and must never reach
    # stdout — only the profile's own log keeps the full output.
    _write_manifest(home)
    completed = runner.run(mode="leak")
    assert completed.returncode == 1
    lines = completed.stdout.splitlines()
    assert len(lines) == 1, completed.stdout
    assert "git clone failed: boom" in lines[0]
    assert "should-not-appear" not in completed.stdout
    log = (home / "logs" / "buddy-update.log").read_text(encoding="utf-8")
    assert "should-not-appear" in log  # the log still holds the full output


def test_script_reports_a_version_change(runner, home):
    _write_manifest(home, version="0.1.0")
    completed = runner.run(mode="bump")
    assert completed.returncode == 0
    assert completed.stdout == "buddy updated: buddy 0.1.0 -> 0.9.9\n"


def test_script_ignores_a_stamp_only_change(runner, home):
    # The updater re-stamps installed_at on every run; that alone is not a
    # change, so stdout stays empty.
    _write_manifest(home)
    completed = runner.run(mode="restamp")
    assert completed.returncode == 0
    assert completed.stdout == ""


def test_script_reports_a_content_only_change(runner, home):
    _write_manifest(home)
    completed = runner.run(mode="refresh")
    assert completed.returncode == 0
    assert completed.stdout.startswith("buddy updated: buddy refreshed")


def test_script_refuses_an_unsafe_profile_name(runner):
    for bad in ("..", "a/b", "bad name", "$(touch /tmp/pwned)"):
        completed = runner.run(argv=(bad,))
        assert completed.returncode == 2, bad
        assert "refusing unsafe profile name" in completed.stdout, bad
        assert not runner.argv_log.exists(), bad


def test_script_caps_the_log_size(runner, home):
    _write_manifest(home)
    log = home / "logs" / "buddy-update.log"
    log.parent.mkdir(parents=True)
    log.write_text("x" * (300 * 1024) + "\n", encoding="utf-8")
    completed = runner.run()
    assert completed.returncode == 0
    assert log.stat().st_size <= LOG_MAX_BYTES
    # The most recent run's entry survives the trim.
    assert "buddy-update for buddy" in log.read_text(encoding="utf-8")


def test_script_survives_a_broken_tmpdir(runner, home):
    # TMPDIR pointing at a directory that does not exist must not stop the
    # update or masquerade as its failure: the scratch file falls back to
    # /tmp and the run proceeds exactly once, silently succeeding.
    _write_manifest(home)
    completed = runner.run(extra_env={"TMPDIR": str(home / "no-such-tmpdir")})
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert completed.stdout == ""
    assert completed.stderr == ""
    assert runner.argv_log.read_text().splitlines() == [
        "profile", "update", "buddy", "--yes",
    ]


def test_script_refuses_to_run_without_any_update_command(tmp_path, home):
    # A bin dir with the tools the script itself needs, but neither a hermes
    # command nor a Python interpreter: refuse before running anything.
    tools = tmp_path / "toolsonly"
    tools.mkdir()
    for name in ("awk", "grep", "cat", "wc", "tail", "mkdir", "mktemp", "date", "rm"):
        source = shutil.which(name)
        assert source, f"{name} is required by the script itself"
        os.symlink(source, tools / name)
    _write_manifest(home)
    # The parent must be no interpreter: pytest's own would be found and used.
    sh_launcher = tmp_path / "sh-launcher"
    sh_launcher.write_text(_SH_LAUNCHER, encoding="utf-8")
    sh_launcher.chmod(0o755)
    os.symlink(shutil.which("bash"), tools / "bash")
    completed = subprocess.run(
        [str(sh_launcher), str(SCRIPT)],
        env={"PATH": str(tools), "HERMES_HOME": str(home), "TMPDIR": str(tmp_path)},
        capture_output=True, text=True, timeout=120,
    )
    assert completed.returncode == 127
    assert "no hermes command" in completed.stdout
    assert "did NOT run" in completed.stdout
    assert not (home / "logs").exists()  # nothing ran, so nothing was logged


def test_script_falls_back_to_the_python_module(tmp_path, home):
    # No `hermes` console script anywhere on PATH, but a python3: the update
    # must still run, as `-m hermes_cli.main`.
    pybin = tmp_path / "pybin"
    pybin.mkdir()
    tool = pybin / "python3"
    tool.write_text(_FAKE_PYTHON, encoding="utf-8")
    tool.chmod(0o755)
    # The update the stand-in delegates to: NOT on PATH's lookup order ahead
    # of anything (it is reached only through FAKE_HERMES_BIN), so the test
    # still shows that no console script is needed for the update to run.
    fake = pybin / "hermes"
    fake.write_text(_FAKE_HERMES, encoding="utf-8")
    fake.chmod(0o755)
    _write_manifest(home)
    argv_log = tmp_path / "python-argv.log"
    # The parent must be no interpreter, or the script would rightly prefer
    # pytest's own interpreter (which carries hermes_cli) over PATH python3.
    sh_launcher = tmp_path / "sh-launcher"
    sh_launcher.write_text(_SH_LAUNCHER, encoding="utf-8")
    sh_launcher.chmod(0o755)
    completed = subprocess.run(
        [str(sh_launcher), str(SCRIPT)],
        env={
            "PATH": f"{pybin}:/usr/bin:/bin",
            "HERMES_HOME": str(home),
            "TMPDIR": str(tmp_path),
            "FAKE_PYTHON_ARGV": str(argv_log),
            "FAKE_HERMES_BIN": str(pybin / "hermes"),  # where the update itself goes
        },
        capture_output=True, text=True, timeout=120,
    )
    assert completed.returncode == 0, completed.stdout
    assert completed.stdout == ""
    assert argv_log.read_text().splitlines() == [
        "-c", "import hermes_cli.main",
        "-m", "hermes_cli.main", "profile", "update", "buddy", "--yes",
    ]


def test_script_hardcodes_no_install_path():
    # The script must run on any machine: nothing may pin this checkout's
    # install path into the shipped file.
    assert "/root/hermes-agent" not in SCRIPT.read_text(encoding="utf-8")


def test_script_stays_scannable_by_the_cron_lifecycle_guard():
    # cron.jobs.create_job scans the whole script file before the job can be
    # registered and refuses command-shaped phrases — comments included — so
    # the shipped text must avoid them everywhere.
    text = SCRIPT.read_text(encoding="utf-8").lower()
    for token in LIFECYCLE_TOKENS:
        assert token not in text, token


# ---------------------------------------------------------------------------
# Distribution wiring
# ---------------------------------------------------------------------------


def test_distribution_owns_scripts_and_bumps_version():
    dist = yaml.safe_load((REPO / "distribution.yaml").read_text(encoding="utf-8"))
    owned = dist["distribution_owned"]
    assert "scripts" in owned
    # Every entry the profile shipped before survives the edit.
    assert {"SOUL.md", "config.yaml", ".env.template", ".no-bundled-skills",
            "skills", "plugins"} <= set(owned)
    assert dist["version"] == "0.2.0"
    # Repo-only and runtime paths must stay out: tests are never installed,
    # and the cron store and logs are the profile's own data — an update that
    # owned them would clobber every job on re-pull.
    assert not {"tests", "pytest.ini", "cron", "logs"} & set(owned)


def test_plugin_manifest_declares_the_self_update_hooks():
    manifest = yaml.safe_load(
        (REPO / "plugins" / "buddy-guard" / "plugin.yaml").read_text(encoding="utf-8"))
    assert manifest["version"] == "0.2.0"
    assert set(manifest["hooks"]) == {"pre_tool_call", "on_gateway_start", "pre_llm_call"}
    assert "buddy-update" in manifest["description"]
