#!/usr/bin/env bash
# buddy-update.sh — keep the buddy profile current.
#
# The buddy-guard plugin registers this as the profile's "buddy-update" cron
# job (every 6 hours, no agent turn). The cron runner executes it as
#     bash <HERMES_HOME>/scripts/buddy-update.sh
# with HERMES_HOME bridged to this profile. A manual run may pass the profile
# name as $1.
#
# Contract: run exactly one fixed update command. Print nothing when nothing
# changed, one line when the profile changed, one short line on failure.
# Every run's full output is appended to logs/buddy-update.log inside the
# profile, capped at 256 KiB.
#
# This file must stay free of command-shaped phrases the cron job lifecycle
# scanner refuses (any "hermes" line naming the running server's lifecycle,
# process-terminator commands, service-control commands) — even inside
# comments: cron.jobs.create_job reads the whole file before the job can be
# registered, so a phrase in a comment would break registration.

set -u
set -o pipefail
# No `set -e`: every exit status is handled explicitly, so the one-line
# failure report is what the cron job records — not a half-run script.

# ---------------------------------------------------------------------------
# Profile identity
# ---------------------------------------------------------------------------
# $1 names the profile on a manual run. Without it, the home does: a named
# profile lives at <parent>/profiles/<name>, so the name is taken only when
# the home's parent directory is called "profiles". The default/root home is
# not a named profile — nothing to update, so stay silent and succeed. Pure
# parameter expansion: no dirname/basename spawned, so identity resolution
# needs nothing from PATH.
#
# The home itself: HERMES_HOME when the caller bridges it (the cron runner
# does), else the script's own installed location — it ships at
# <home>/scripts/buddy-update.sh, so the home is the parent of the directory
# holding $0. A manual `bash <home>/scripts/buddy-update.sh <name>` therefore
# works with nothing in the environment. $0 is made absolute against $PWD
# and canonicalised with cd + pwd before the parent is taken.
home="${HERMES_HOME:-}"
if [ -z "$home" ]; then
    case "$0" in
        /*) script_path="$0" ;;
        *) script_path="$PWD/$0" ;;
    esac
    script_dir="$(CDPATH= cd -- "${script_path%/*}" 2>/dev/null && pwd)" || script_dir=""
    if [ -n "$script_dir" ] && [ "${script_dir%/*}" != "$script_dir" ]; then
        home="${script_dir%/*}"
    fi
fi
home="${home%/}"
name=""
if [ "$#" -ge 1 ] && [ -n "$1" ]; then
    name="$1"
elif [ -n "$home" ] && [ "${home%/*}" != "$home" ]; then
    parent="${home%/*}"
    if [ "${parent##*/}" = "profiles" ]; then
        name="${home##*/}"
    fi
fi

if [ -z "$name" ] && [ -n "$home" ]; then
    # A home that is not a named profile and no $1: nothing to update, so
    # stay silent and succeed.
    exit 0
fi
if [ -z "$name" ] || [ -z "$home" ]; then
    # Either nothing could be resolved at all, or a name was supplied with
    # no usable home. Neither is ever a silent success; one short line and
    # a refusal — nothing has run yet, so there is no log.
    if [ -n "$name" ]; then
        printf 'buddy update FAILED for %s: no usable profile home (set HERMES_HOME or run the script from <home>/scripts/); nothing ran\n' "$name"
    else
        printf 'buddy update FAILED: no profile home could be resolved and no profile name was given; nothing ran\n'
    fi
    exit 2
fi

# A profile name is one safe path segment: letters, digits, dot, underscore,
# hyphen — and never "." or "..", which would point outside the profiles
# directory. A refused name means the caller misconfigured something; say so
# once and stop.
if [[ ! "$name" =~ ^[A-Za-z0-9._-]+$ ]] || [ "$name" = "." ] || [ "$name" = ".." ]; then
    printf 'buddy update FAILED for %s: refusing unsafe profile name\n' "$name"
    exit 2
fi

# ---------------------------------------------------------------------------
# Pre-flight: only update a distribution that records its source
# ---------------------------------------------------------------------------
# No home, or no manifest, or no top-level "source:" in it: the update
# command has nothing to re-pull (a hand-copied profile, or the stock root
# profile), so run nothing and stay silent.
manifest="${home}/distribution.yaml"
if [ -z "$home" ] || [ ! -f "$manifest" ]; then
    exit 0
fi
source_value="$(awk '/^source:/{sub(/^source:[ \t]*/, ""); gsub(/^[ \t]+|[ \t]+$/, ""); print; exit}' "$manifest")"
if [ -z "$source_value" ]; then
    exit 0
fi

# ---------------------------------------------------------------------------
# Snapshot the manifest, so the run can tell "changed" from "unchanged"
# ---------------------------------------------------------------------------
# The updater re-stamps installed_at on EVERY run even when nothing else
# changed, so that one line is masked out before comparing. The version line
# is read on its own to pick the exact one-line report.
version_of() {
    awk '/^version:/{sub(/^version:[ \t]*/, ""); gsub(/^[ \t"]+|[ \t"]+$/, ""); print; exit}' "$manifest"
}
masked_manifest() {
    awk '{ if ($0 ~ /^installed_at:/) print "installed_at: <re-stamped>"; else print }' "$manifest"
}
old_version="$(version_of)"
old_manifest="$(masked_manifest)"

# ---------------------------------------------------------------------------
# Resolve exactly one update command
# ---------------------------------------------------------------------------
# The order below is deliberate and is the fix for a real failure: the PATH
# is NOT trusted first. Under the scheduler this script inherits whatever
# PATH the launching process had, with the directory of whichever `hermes`
# comes first on it prepended. Where a machine has a wrapper of that name that
# exports its own profile root, `command -v hermes` finds the wrapper, and an
# update meant for THIS profile is carried out against a different one — or
# fails against it, every tick, with a misleading reason.
#
# The handle the runner always gives the script is its own parent process:
# the job is spawned as [bash, this script] directly by the interpreter that
# owns this profile. That interpreter is the install this profile belongs to,
# so it is consulted first, and it is located WITHOUT the PATH. Every
# candidate is a fixed argv (an array; nothing is re-parsed by a shell), and
# an interpreter candidate is used only after it proves it carries the CLI
# (it imports hermes_cli.main); one that cannot is skipped, never trusted.
# A resolution that is not confident says so in one line and exits non-zero
# rather than run a command that might belong to another install.
#
#  1. the interpreter that launched this script (the parent's argv[0])
#  2. $HERMES_PYTHON, ${VIRTUAL_ENV}/bin/python, then python3 from PATH
#  3. last resort: the virtualenv's own `hermes` console script, else PATH
# Nothing is hardcoded: no install path, no profile name beyond the one
# resolved above.

# True when *$1* is an executable interpreter that carries the hermes CLI.
# Both streams are discarded: a candidate's diagnostics are never this
# script's output.
carries_cli() {
    [ -n "${1:-}" ] && [ -x "$1" ] && "$1" -c 'import hermes_cli.main' >/dev/null 2>&1
}

update_cmd=()
python_bin=""

# 1. The launching interpreter. argv[0] of the parent's command line: a path
#    as the parent was invoked, so a virtualenv's entry point is used by its
#    own path and keeps its site-packages. The link is deliberately NOT
#    followed (/proc/<ppid>/exe would resolve it to the base interpreter,
#    which cannot import the package). Requires no tool from PATH: /proc is
#    read with the shell's own redirection. Without /proc (or an unreadable
#    parent) this step is simply skipped.
parent_argv0=""
if [ -n "${PPID:-}" ] && [ -r "/proc/${PPID}/cmdline" ]; then
    # The record is NUL-separated and bash holds no NUL, so the read is
    # DELIMITED by NUL: exactly the first field (argv[0]) is taken and the
    # parent's other arguments are left unread. read reports end-of-file
    # rather than success when it finds the delimiter, so its status is not
    # the test; an unreadable record simply leaves the value empty.
    IFS= read -r -d '' parent_argv0 < "/proc/${PPID}/cmdline" 2>/dev/null || true
fi
# A name without a slash is cwd-relative and cannot be located without the
# PATH, so it does not qualify as a PATH-free handle.
case "$parent_argv0" in
    */*) ;;
    *) parent_argv0="" ;;
esac
# Only a program named like a Python interpreter is probed at all: whatever
# else the parent may be, it is never invoked. Pure parameter expansion, so
# the check itself needs nothing from PATH.
parent_base="${parent_argv0##*/}"
case "$parent_base" in
    python|python3|python[0-9]|python[0-9].[0-9]*|python[0-9][0-9]*) ;;
    *) parent_argv0="" ;;
esac
if [ -n "$parent_argv0" ] && carries_cli "$parent_argv0"; then
    update_cmd=("$parent_argv0" -m hermes_cli.main profile update "$name" --yes)
fi

# 2. Configured, then conventional interpreters, each verified the same way.
if [ "${#update_cmd[@]}" -eq 0 ]; then
    for python_bin in \
        "${HERMES_PYTHON:-}" \
        "${VIRTUAL_ENV:-/nonexistent}/bin/python" \
        "$(command -v python3 2>/dev/null || true)"; do
        if carries_cli "$python_bin"; then
            update_cmd=("$python_bin" -m hermes_cli.main profile update "$name" --yes)
            break
        fi
    done
fi

# 3. Last resort: a `hermes` console script. It cannot be import-checked the
#    way an interpreter can, so it is used only when no interpreter carries
#    the CLI. The venv's own script is preferred over a bare PATH lookup.
if [ "${#update_cmd[@]}" -eq 0 ]; then
    hermes_bin=""
    if [ -n "${VIRTUAL_ENV:-}" ] && [ -x "${VIRTUAL_ENV}/bin/hermes" ]; then
        hermes_bin="${VIRTUAL_ENV}/bin/hermes"
    elif command -v hermes >/dev/null 2>&1; then
        hermes_bin="$(command -v hermes)"
    fi
    if [ -n "$hermes_bin" ]; then
        update_cmd=("$hermes_bin" profile update "$name" --yes)
    else
        # Pre-run refusal: nothing was executed, so there is no log yet.
        printf 'buddy update FAILED for %s: no hermes command and no Python interpreter that carries hermes_cli were found; the update did NOT run\n' "$name"
        exit 127
    fi
fi

# ---------------------------------------------------------------------------
# Run it, recording everything in the profile's log
# ---------------------------------------------------------------------------
log_dir="${home}/logs"
log_file="${log_dir}/buddy-update.log"
max_bytes=262144

# A scratch file for the update's output. mktemp is tried under TMPDIR
# first, then /tmp, then the profile's own log dir: a cron environment with
# a broken TMPDIR (the directory does not exist) must not stop the update
# or masquerade as its failure. An attempt is a failure when mktemp errors,
# returns nothing, or names a file that is not there. mktemp's own stderr
# is dropped on every attempt: the script's only output is its one report
# line, never a tool's diagnostics.
make_temp_file() {
    local candidate
    for candidate in \
        "${TMPDIR:-/tmp}/buddy-update.XXXXXX" \
        "/tmp/buddy-update.XXXXXX" \
        "${log_dir}/buddy-update.XXXXXX"
    do
        candidate="$(mktemp "$candidate" 2>/dev/null)" || continue
        if [ -n "$candidate" ] && [ -f "$candidate" ]; then
            printf '%s\n' "$candidate"
            return 0
        fi
    done
    return 1
}

out_file="$(make_temp_file)" || {
    # Nothing has been executed: refuse without claiming the update failed.
    printf 'buddy update FAILED for %s: the update did NOT run: no temporary file could be created (mktemp failed under TMPDIR, /tmp, and %s)\n' \
        "$name" "$log_dir"
    exit 2
}
trap '[ -n "$out_file" ] && rm -f "$out_file"' EXIT

# The log is best effort: an unwritable profile still gets its update, just
# not its log entry.
mkdir -p "$log_dir" 2>/dev/null || true
printf '=== %s buddy-update for %s ===\n' "$(date +%Y-%m-%dT%H:%M:%S%z)" "$name" \
    >>"$log_file" 2>/dev/null || true

"${update_cmd[@]}" >"$out_file" 2>&1
rc=$?

# Both streams of the full output belong in the log.
cat "$out_file" >>"$log_file" 2>/dev/null || true

# Cap the log: once past 256 KiB keep only the most recent 256 KiB.
size="$(wc -c <"$log_file" 2>/dev/null || printf '0')"
size="${size//[!0-9]/}"
if [ -n "$size" ] && [ "$size" -gt "$max_bytes" ]; then
    # Best effort too: a failed trim leaves an over-long log, never a
    # failed update.
    trim_file="$(make_temp_file)" || trim_file=""
    if [ -n "$trim_file" ]; then
        tail -c "$max_bytes" "$log_file" >"$trim_file" 2>/dev/null \
            && cat "$trim_file" >"$log_file" 2>/dev/null
        rm -f "$trim_file"
    fi
fi

# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------
if [ "$rc" -ne 0 ]; then
    # One short line: profile, exit code, the first line of the output that
    # BEGINS with an Error (case-insensitive, after optional whitespace)
    # trimmed to 300 characters, and where the full output lives. `hermes
    # profile update` prints `Error: <reason>` on failure, and only such a
    # line is quoted: never an arbitrary other line of the output, which
    # could be anything the command echoed from the profile's secrets file.
    reason="$(grep -m1 -iE '^[[:space:]]*error' "$out_file" 2>/dev/null || true)"
    reason="${reason:0:300}"
    if [ -z "$reason" ]; then
        reason="(no error line in output; see the log)"
    fi
    printf 'buddy update FAILED for %s (exit %s): %s (log: %s)\n' \
        "$name" "$rc" "$reason" "$log_file"
    exit "$rc"
fi

new_version="$(version_of)"
new_manifest="$(masked_manifest)"
if [ "$old_manifest" != "$new_manifest" ]; then
    if [ "$old_version" != "$new_version" ]; then
        printf 'buddy updated: %s %s -> %s\n' "$name" "$old_version" "$new_version"
    else
        printf 'buddy updated: %s refreshed (distribution re-applied, version unchanged)\n' "$name"
    fi
fi
exit 0
