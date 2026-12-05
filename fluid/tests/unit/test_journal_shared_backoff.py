"""Fresh consumers of one full journal must share process-local backoff."""

import pytest
from fluid.codemode import skills


def test_explicit_write_still_reaps_and_raises_inside_backoff(tmp_path, monkeypatch):
    monkeypatch.setattr(skills, "JOURNAL_MAX_BYTES", 64)
    skills.SkillStore(tmp_path).journal_append({"kind": "cell", "text": "x" * 100})
    reaps = []
    monkeypatch.setattr(skills.SkillStore, "reap_journal", lambda self: reaps.append(1) or 0)
    for _ in range(2):
        with pytest.raises(OSError, match="byte quota"):
            skills.SkillStore(tmp_path).journal_append({"kind": "remember", "text": "x" * 100})
    assert len(reaps) == 2
