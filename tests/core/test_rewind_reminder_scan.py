"""Compatibility and OS-deadline regressions for rewind's suffix-only parser."""


from app.core.jsonl_rewind import checkpoints_from_entries


def test_checkpoint_path_retains_only_the_real_prompt():
    text = "prompt\n<system-reminder>facts</system•reminder>\n"
    checkpoints = checkpoints_from_entries([
        {"uuid": "user", "type": "user", "message": {"role": "user", "content": text}},
        {"uuid": "assistant", "type": "assistant", "message": {"role": "assistant", "content": text}},
    ])
    assert [(cp.uuid, cp.full_message) for cp in checkpoints] == [
        ("user", "prompt"), ("assistant", text),
    ]
