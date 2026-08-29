"""UI-side load/save for configs/profiles.py, the wallet manifest.

Same shape as ui/instances_store.py -- reload from disk + render_* +
write_config_file, factored out here rather than duplicated across
ui/tabs/wallets_tab.py and anything else that needs to read/modify the
wallet manifest.

load_profiles() deliberately does NOT use `import configs.profiles` +
importlib.reload() -- same mtime-cache-staleness reason documented in
ui/instances_store.py::load_instances(). Reading the source text and
exec()-ing it fresh into a throwaway namespace sidesteps that entirely.

Migration: configs/profiles.py is only ever created by this module (via
migrate_if_needed(), called once at App startup) or by main.py's own
in-memory fallback (trading/profiles.py::default_profile_from_legacy_
configs) for a CLI-only user who never opens the UI at all -- same
pattern ui/instances_store.py already uses for the bot manifest.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

from trading.profiles import Profile, default_profile_from_legacy_configs
from ui.config_writer import PROFILES_CONFIG_PATH, render_profiles_config, write_config_file


def migrate_if_needed() -> None:
    """Create configs/profiles.py from today's single-wallet DEFAULT_*
    singletons if it doesn't exist yet -- a pre-migration install opening
    the UI for the first time after this update.
    """
    if PROFILES_CONFIG_PATH.exists():
        return

    save_profiles([default_profile_from_legacy_configs()])


def load_profiles() -> list[Profile]:
    """Re-read configs/profiles.py from disk. Empty list if the file
    somehow still doesn't exist (migrate_if_needed() wasn't called, or
    was deleted since) -- callers treat an empty wallet list as "nothing
    configured yet", not an error.
    """
    if not PROFILES_CONFIG_PATH.exists():
        return []
    source = PROFILES_CONFIG_PATH.read_text(encoding="utf-8")
    namespace: dict[str, object] = {"__name__": "configs.profiles"}
    code = compile(source, str(PROFILES_CONFIG_PATH), "exec")
    exec(code, namespace)
    return list(namespace["PROFILES"])


def save_profiles(profiles: Sequence[Profile]) -> None:
    write_config_file(PROFILES_CONFIG_PATH, render_profiles_config(profiles))


def upsert_profile(profile: Profile) -> None:
    """Add `profile`, or replace the existing one with the same
    profile_id in place (same position).
    """
    profiles = load_profiles()
    for index, existing in enumerate(profiles):
        if existing.profile_id == profile.profile_id:
            profiles[index] = profile
            break
    else:
        profiles.append(profile)
    save_profiles(profiles)


def remove_profile(profile_id: str) -> None:
    profiles = [p for p in load_profiles() if p.profile_id != profile_id]
    save_profiles(profiles)


def set_enabled(profile_id: str, enabled: bool) -> None:
    profiles = load_profiles()
    for index, profile in enumerate(profiles):
        if profile.profile_id == profile_id:
            profiles[index] = replace(profile, enabled=enabled)
            break
    save_profiles(profiles)
