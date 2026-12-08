"""The shipped ``config.yaml`` keeps every safety property the README promises.

Loads the config by file path, so no gateway, profile home, or Hermes import
is needed. Invariant under test: every plugin that adds tools is disabled or
declined on every platform, no toolset that acts on the machine is enabled,
the cost-saving flags stay off, private-network browsing stays off, and the
manifest installs the guard but never a secrets file or the tests.
"""

import os
import pathlib
import re

import pytest
import yaml

REPO = pathlib.Path(__file__).resolve().parents[1]

# Toolsets that can run code, touch files, spend quota in the background, or
# change the gateway. None may sit on a platform list, and all must stay in
# agent.disabled_toolsets as the second lock.
DANGEROUS_TOOLSETS = frozenset(
    {
        "terminal",
        "file",
        "code_execution",
        "delegation",
        "cronjob",
        "gateway",
        "session_search",
        "todo",
        "discord",
        "discord_admin",
        "computer_use",
        "browser_vault",
    }
)

# Plugins that register tools on this Hermes build, mapped to every toolset
# those tools register under (the ``toolset=`` literal in each plugin's
# ``register_tool`` call, not the manifest ``name``). A plugin can span two
# toolsets: missions puts its handoff tools under assistant_handoff.
TOOL_PROVIDING_PLUGINS = {
    "deep_research": frozenset({"web"}),
    "discord-history": frozenset({"discord_history"}),
    "discord_guests": frozenset({"discord_guests"}),
    "gateway_restart": frozenset({"gateway"}),
    "hermes_starts": frozenset({"hermes_starts"}),
    "missions": frozenset({"missions", "assistant_handoff"}),
    "papercuts": frozenset({"papercuts"}),
    "quota_channels": frozenset({"quota_channels"}),
    "speed_channels": frozenset({"speed_channels"}),
}

# Restarting the gateway bounces every profile the process serves, so the
# plugin that provides the tool must be off at the source, not just declined.
GATEWAY_RESTART_PLUGIN = "gateway_restart"

# The Hermes that installs this profile defines which config format versions
# it accepts. Its source is read as text, never imported, so the suite needs
# only pytest and pyyaml; HERMES_SOURCE_ROOT points at another checkout.
HERMES_SOURCE_ROOT = pathlib.Path(os.environ.get("HERMES_SOURCE_ROOT", "/root/hermes-agent"))


def _load(name):
    return yaml.safe_load((REPO / name).read_text(encoding="utf-8"))


def _declined(cfg):
    """Toolset names listed under known_plugin_toolsets, per platform."""
    return {platform: set(names) for platform, names in cfg["known_plugin_toolsets"].items()}


def test_disabled_plugins_are_not_also_enabled():
    """A plugin cannot be on and off at once, and the guard must be switched on."""
    plugins = _load("config.yaml")["plugins"]
    disabled = set(plugins["disabled"])
    enabled = set(plugins["enabled"])
    assert disabled.isdisjoint(enabled), disabled & enabled
    assert "buddy-guard" in enabled


def test_declined_plugin_toolsets_match_across_platforms():
    """Every platform declines the same plugins, so none falls back to a shorter list."""
    declined = _declined(_load("config.yaml"))
    assert declined, "known_plugin_toolsets is missing or empty"
    first = next(iter(declined.values()))
    for platform, names in declined.items():
        assert names == first, platform


def test_tool_providing_plugins_are_disabled_or_declined():
    """Each plugin that adds tools is off at the source or declined on every platform."""
    cfg = _load("config.yaml")
    disabled = set(cfg["plugins"]["disabled"])
    declined = _declined(cfg)
    for plugin, toolsets in TOOL_PROVIDING_PLUGINS.items():
        for platform, names in declined.items():
            for toolset in toolsets:
                assert plugin in disabled or toolset in names, (plugin, toolset, platform)
    # Declining `gateway` only hides the tool; the plugin must be disabled too.
    assert GATEWAY_RESTART_PLUGIN in disabled


def test_no_dangerous_toolset_on_any_platform_list():
    """No platform list enables a toolset that acts on the machine, and the
    agent-level deny list keeps all of them as a second lock."""
    cfg = _load("config.yaml")
    for platform, names in cfg["platform_toolsets"].items():
        assert DANGEROUS_TOOLSETS.isdisjoint(names), (platform, DANGEROUS_TOOLSETS & set(names))
    assert DANGEROUS_TOOLSETS <= set(cfg["agent"]["disabled_toolsets"])


def test_cost_flags():
    """The settings that stop background model calls stay off and reasoning stays capped."""
    cfg = _load("config.yaml")
    assert cfg["memory"]["memory_enabled"] is False
    assert cfg["auxiliary"]["title_generation"]["enabled"] is False
    assert cfg["curator"]["enabled"] is False
    assert cfg["agent"]["reasoning_effort"] == "medium"
    assert cfg["vault"]["local"]["enabled"] is False


def test_private_network_access_is_not_allowed():
    """The browser must keep refusing private and internal addresses."""
    browser = _load("config.yaml").get("browser")
    assert browser is None or browser.get("allow_private_urls") is not True


def test_distribution_owns_the_guard_and_the_marker():
    """The manifest installs the plugin folder, skill marker and config, never the tests."""
    owned = set(_load("distribution.yaml")["distribution_owned"])
    assert {"plugins", "skills", "SOUL.md", "config.yaml", ".no-bundled-skills"} <= owned
    assert not {"tests", "pytest.ini"} & owned


def test_distribution_ships_no_env_file():
    """Only the template installs; a real .env would carry secrets into the repo."""
    owned = _load("distribution.yaml")["distribution_owned"]
    offenders = [entry for entry in owned if pathlib.PurePosixPath(entry).name.startswith(".env") and entry != ".env.template"]
    assert offenders == []


def test_config_declares_a_supported_format_version():
    """The shipped config declares an integer ``_config_version`` inside the range
    the installed Hermes supports: below the floor it is left un-migrated, above
    the current version it skips every migration it should run."""
    version = _load("config.yaml").get("_config_version")
    assert version is not None, "config.yaml does not declare _config_version"
    # bool is an int subclass; Hermes reads True/False as legacy version 0.
    assert isinstance(version, int) and not isinstance(version, bool), (
        f"_config_version must be an int, got {type(version).__name__}: {version!r}"
    )

    # Bounds come from the installed Hermes source, read as text. If it is not
    # available the check skips: this suite never imports hermes-ide.
    try:
        defaults_text = (HERMES_SOURCE_ROOT / "hermes_cli" / "config_defaults.py").read_text(encoding="utf-8")
        migrations_text = (HERMES_SOURCE_ROOT / "hermes_cli" / "config_migrations.py").read_text(encoding="utf-8")
    except OSError:
        pytest.skip("Hermes IDE source not available")
    current_match = re.search(r'"_config_version"\s*:\s*(\d+)', defaults_text)
    floor_match = re.search(r"SUPPORT_FLOOR_VERSION\s*=\s*(\d+)", migrations_text)
    if current_match is None or floor_match is None:
        pytest.skip("Hermes IDE source not available")

    current = int(current_match.group(1))
    floor = int(floor_match.group(1))
    assert floor <= version <= current, (
        f"shipped _config_version {version} is outside the range the installed "
        f"Hermes supports: [{floor}, {current}]"
    )
