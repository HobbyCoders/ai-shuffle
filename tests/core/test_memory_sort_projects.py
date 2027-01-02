"""Which projects the one-time memory sort may move a memory to."""
from app.core import fluid_memory
from app.db import projects_v2


def test_only_projects_still_in_use_are_offered(monkeypatch):
    monkeypatch.setattr(projects_v2, "list_projects_v2", lambda: [
        {"id": "pv2-site", "name": "Website", "origin": "git:site", "settings": {}},
        {"id": "pv2-gone", "name": "Removed", "origin": "git:gone", "settings": {"forgotten": True}},
        {"id": "pv2-old", "name": "Old website", "origin": "git:old", "settings": {"merged_into": "git:site"}},
        {"id": "pv2-blank", "name": "", "origin": "git:blank", "settings": {}},
    ])
    assert fluid_memory.project_names() == {"project:pv2-site": "Website"}
