"""UI-side load/save for configs/instances.py, the multi-bot manifest.

Same shape as every config-editing tab (reload from disk + render_* +
write_config_file), but factored out here rather than duplicated in
ui/tabs/roster.py and ui/tabs/bot_tabs.py -- both need to read and write
the same manifest, often as a load-modify-save round trip within a single
user action (e.g. the roster's double-click enable toggle, or any of
upsert/remove/move below).

load_instances() deliberately does NOT use `import configs.instances` +
importlib.reload() the way the other config tabs do -- that pattern has
a real staleness bug for a file rewritten twice in quick succession: the
reload machinery validates its bytecode cache against the source file's
mtime, and two writes landing within the same mtime tick (easily hit by
back-to-back load-modify-save calls, unlike a human clicking Save then
separately clicking Reload) make it serve the *first* write's cached
bytecode instead of the second write's actual content. Reading the
source text and exec()-ing it fresh into a throwaway namespace sidesteps
that cache entirely -- see load_instances() below.

Migration: configs/instances.py is only ever created by this module (via
migrate_if_needed(), called once at App startup) or by main.py's own
in-memory fallback (trading/instances.py::default_instance_from_legacy_
configs) for a CLI-only user who never opens the UI at all. Either way, a
pre-migration install with no manifest file keeps working exactly as
before until the user actually opens the UI.
"""

from __future__ import annotations

import shutil
from collections.abc import Sequence
from dataclasses import replace

from strategies.candle_streak_state import DEFAULT_CANDLE_STREAK_STATE_PATH, state_path_for_bot
from trading.instances import BotInstance, default_instance_from_legacy_configs
from ui.config_writer import INSTANCES_CONFIG_PATH, render_instances_config, write_config_file


def migrate_if_needed() -> None:
    """Create configs/instances.py from today's single-bot DEFAULT_*
    singletons if it doesn't exist yet -- a pre-migration install opening
    the UI for the first time after this update.
    """
    if INSTANCES_CONFIG_PATH.exists():
        return

    instance = default_instance_from_legacy_configs(bot_id="main")
    save_instances([instance])

    # Carry over an existing single-bot CandleStreak state file so it
    # isn't silently orphaned -- the original is left in place too, only
    # ever read by nothing now that per-bot paths exist.
    if instance.strategy_key == "candle_streak" and DEFAULT_CANDLE_STREAK_STATE_PATH.exists():
        shutil.copyfile(DEFAULT_CANDLE_STREAK_STATE_PATH, state_path_for_bot(instance.bot_id))


def load_instances() -> list[BotInstance]:
    """Re-read configs/instances.py from disk. Empty list if the file
    somehow still doesn't exist (migrate_if_needed() wasn't called, or
    was deleted since) -- callers treat an empty roster as "nothing
    configured yet", not an error.

    Always re-executes the current source text fresh (see module
    docstring for why this isn't a plain `import` + importlib.reload()).
    validate_instances(BOT_INSTANCES) at the bottom of the generated file
    still runs as part of this, same as it would on a real import.
    """
    if not INSTANCES_CONFIG_PATH.exists():
        return []
    source = INSTANCES_CONFIG_PATH.read_text(encoding="utf-8")
    namespace: dict[str, object] = {"__name__": "configs.instances"}
    code = compile(source, str(INSTANCES_CONFIG_PATH), "exec")
    exec(code, namespace)
    return list(namespace["BOT_INSTANCES"])


def save_instances(instances: Sequence[BotInstance]) -> None:
    write_config_file(INSTANCES_CONFIG_PATH, render_instances_config(instances))


def upsert_instance(instance: BotInstance) -> None:
    """Add `instance`, or replace the existing one with the same bot_id
    in place (same position -- priority is preserved on edit, only
    explicit reordering changes it).
    """
    instances = load_instances()
    for index, existing in enumerate(instances):
        if existing.bot_id == instance.bot_id:
            instances[index] = instance
            break
    else:
        instances.append(instance)
    save_instances(instances)


def remove_instance(bot_id: str) -> None:
    instances = [i for i in load_instances() if i.bot_id != bot_id]
    save_instances(instances)


def set_enabled(bot_id: str, enabled: bool) -> None:
    instances = load_instances()
    for index, instance in enumerate(instances):
        if instance.bot_id == bot_id:
            instances[index] = replace(instance, enabled=enabled)
            break
    save_instances(instances)


def move_instance(bot_id: str, *, delta: int) -> None:
    """Shift bot_id's priority by `delta` positions (-1 = up/higher
    priority, +1 = down/lower) -- a no-op if it would move past either
    end of the list.
    """
    instances = load_instances()
    index = next((i for i, instance in enumerate(instances) if instance.bot_id == bot_id), None)
    if index is None:
        return
    new_index = index + delta
    if not (0 <= new_index < len(instances)):
        return
    instances[index], instances[new_index] = instances[new_index], instances[index]
    save_instances(instances)
