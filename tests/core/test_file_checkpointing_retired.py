"""The ``enable_file_checkpointing`` agent flag is retired.

It once asked the Agent SDK to keep file checkpoints so rewind could restore
files. Nothing drives the SDK any more and the rewind endpoint refuses file
restore for every session, yet the flag still made the rewind dialog offer a
"Chat & Code" option that always failed. Stored rows that carry it must still
load, the key must not be read back out of the agent store, and profile
writes (including an older client that still sends it) must not store it.
"""

from __future__ import annotations

import pytest

from app.db import database
from tests.core.helpers import insert_raw_agent as _insert_raw
from tests.core.helpers import raw_agent_config as _raw_config

ABSENT = object()


def _config(flag):
    config = {
        "system_prompt": {"type": "custom", "content": "Custom agent prompt"},
        "allowed_tools": ["Read"],
        "tool_selection_mode": "allow",
        "max_turns": 7,
    }
    if flag is not ABSENT:
        config["enable_file_checkpointing"] = flag
    return config


@pytest.mark.parametrize("flag", [True, False])
def test_old_rows_load_without_the_flag(flag):
    agent_id = f"fc-read-{str(flag).lower()}"
    _insert_raw(agent_id, _config(flag))

    assert database.get_profile(agent_id)["config"] == _config(ABSENT)
    listed = {p["id"]: p for p in database.get_all_profiles()}
    assert listed[agent_id]["config"] == _config(ABSENT)


def test_writes_never_store_the_flag():
    database.create_profile("fc-write", "W", None, _config(True))
    assert _raw_config("fc-write") == _config(ABSENT)

    database.update_profile("fc-write", config={**_config(True), "max_turns": 9})
    assert _raw_config("fc-write") == {**_config(ABSENT), "max_turns": 9}
