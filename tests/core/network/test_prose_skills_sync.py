"""Prose skill folders (``~/.fluid/skills/<name>/SKILL.md``) replicate between workers."""
import json

from app.db import network as store
from app.network import engine, memory_records, prose_skills
from tests.core.network.harness import converge, join

SKILL = "---\nname: three-mockups\ndescription: Three UI mockups\n---\nDispatch three agents.\n"


def _root(worker):
    # tests/conftest.py pins the prose root next to the worker's code-mode root.
    return worker.data_dir / "fluid" / "prose-skills"


def _prose_ops(worker):
    return [o for o in store.ops_since({}) if o["collection"] == "memory"
            and o["record_id"].startswith(prose_skills.PREFIX) and o["origin_device_id"] == worker.device_id]


def _ids(worker):
    return [r["id"] for r in worker.sql("SELECT id FROM network_memory_records WHERE id LIKE 'prose-skill:%'")]


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode() if isinstance(text, str) else text)


def test_prose_skill_folder_round_trip_with_updates_and_deletes(workers):
    a, b = workers("a"), workers("b")
    with a.active():
        engine.create_network("Home", device_name="A")
        skill = _root(a) / "three-mockups"
        _write(skill / "SKILL.md", SKILL)
        _write(skill / "references" / "layout.md", "Use a grid.\r\nKeep CRLF.\n")
        _write(skill / "references" / "old.md", "retire me")
        _write(skill / "assets" / "logo.png", b"\x89PNG\r\n\x1a\n\xff\xfe")
        _write(skill / "big.md", "x" * (prose_skills.MAX_FILE_BYTES + 1))
        _write(skill / ".DS_Store", "junk")
        assert memory_records.publish() >= 1
        assert [o["record_id"] for o in _prose_ops(a)] == ["prose-skill:three-mockups"]
    join(a, b)
    with b.active():
        assert memory_records.apply_to_files(_ids(b)) == 1
        copy = _root(b) / "three-mockups"
        assert (copy / "SKILL.md").read_bytes() == SKILL.encode()
        assert (copy / "references" / "layout.md").read_bytes() == b"Use a grid.\r\nKeep CRLF.\n"
        assert not (copy / "assets").exists() and not (copy / "big.md").exists()
        assert not (copy / ".DS_Store").exists()
        # A local-only extra is never synced or touched by remote changes.
        _write(copy / "assets" / "local.bin", b"\x00\xff")
        # Materializing a record is not a local edit: nothing echoes back.
        assert memory_records.publish() == 0
    with a.active():
        _write(skill / "SKILL.md", SKILL + "Step two.\n")
        (skill / "references" / "old.md").unlink()
        assert memory_records.publish() == 1
    converge([a, b])
    with b.active():
        memory_records.apply_to_files(_ids(b))
        assert (copy / "SKILL.md").read_text().endswith("Step two.\n")
        assert not (copy / "references" / "old.md").exists()
        assert (copy / "references" / "layout.md").exists()
    with a.active():
        for path in sorted(skill.rglob("*"), key=lambda p: len(p.parts), reverse=True):
            path.unlink() if path.is_file() else path.rmdir()
        skill.rmdir()
        assert memory_records.publish() == 1
    converge([a, b])
    with b.active():
        memory_records.apply_to_files(_ids(b))
        assert not (copy / "SKILL.md").exists() and not (copy / "references").exists()
        assert (copy / "assets" / "local.bin").read_bytes() == b"\x00\xff"
        row = b.sql("SELECT deleted FROM network_memory_records WHERE id='prose-skill:three-mockups'")[0]
        assert row["deleted"]


def test_peer_record_not_yet_on_disk_is_neither_deleted_nor_reverted(workers):
    a, b = workers("a"), workers("b")
    with a.active():
        engine.create_network("Home", device_name="A")
        _write(_root(a) / "audit" / "SKILL.md", "v1")
        memory_records.publish()
    join(a, b)
    with b.active():
        # The row is here but the folder is not: absence is not a deletion.
        assert memory_records.publish() == 0
        memory_records.apply_to_files(_ids(b))
    with a.active():
        _write(_root(a) / "audit" / "SKILL.md", "v2")
        memory_records.publish()
    converge([a, b])
    with b.active():
        # v2 reached the database but not the disk; still v1 locally.
        assert (_root(b) / "audit" / "SKILL.md").read_text() == "v1"
        assert memory_records.publish() == 0
        row = b.sql("SELECT content FROM network_memory_records WHERE id='prose-skill:audit'")[0]
        assert json.loads(row["content"])["files"]["SKILL.md"] == "v2"
        memory_records.apply_to_files(_ids(b))
        assert (_root(b) / "audit" / "SKILL.md").read_text() == "v2"


def test_unpublished_local_edit_is_not_overwritten_and_wins_next(workers):
    a, b = workers("a"), workers("b")
    with a.active():
        engine.create_network("Home", device_name="A")
        _write(_root(a) / "audit" / "SKILL.md", "v1")
        memory_records.publish()
    join(a, b)
    with b.active():
        memory_records.apply_to_files(_ids(b))
        _write(_root(b) / "audit" / "SKILL.md", "b-edit")
    with a.active():
        _write(_root(a) / "audit" / "SKILL.md", "a-edit")
        memory_records.publish()
    converge([a, b])
    with b.active():
        memory_records.apply_to_files(_ids(b))
        assert (_root(b) / "audit" / "SKILL.md").read_text() == "b-edit"
        assert memory_records.publish() == 1
    converge([a, b])
    with a.active():
        memory_records.apply_to_files(_ids(a))
        assert (_root(a) / "audit" / "SKILL.md").read_text() == "b-edit"


def test_names_limits_and_held_folders(workers):
    a = workers("a")
    with a.active():
        engine.create_network("Home", device_name="A")
        root = _root(a)
        _write(root / ".hidden" / "SKILL.md", "no")
        _write(root / "bad name" / "SKILL.md", "no")
        _write(root / "no-skill-md" / "README.md", "no")
        _write(root / "ok" / "SKILL.md", "yes")
        _write(root / "stray.md", "not a folder")
        memory_records.publish()
        assert _ids(a) == ["prose-skill:ok"]
        # Past a limit the folder is held: not republished and not deleted.
        _write(root / "ok" / "SKILL.md", "y" * (prose_skills.MAX_FILE_BYTES + 1))
        assert memory_records.publish() == 0
        for i in range(prose_skills.MAX_FILES + 1):
            _write(root / "many" / ("SKILL.md" if i == 0 else f"f{i}.md"), "z")
        assert memory_records.publish() == 0
        assert not a.sql("SELECT deleted FROM network_memory_records WHERE id='prose-skill:ok'")[0]["deleted"]
        assert "prose-skill:many" not in _ids(a)
        # A missing root is not a mass deletion.
        for path in sorted(root.rglob("*"), key=lambda p: len(p.parts), reverse=True):
            path.unlink() if path.is_file() else path.rmdir()
        root.rmdir()
        assert memory_records.publish() == 0


def test_held_folder_warns_once_per_reason(workers, caplog, monkeypatch):
    monkeypatch.setattr(prose_skills, "_held_logged", {})
    a = workers("a")
    with a.active():
        engine.create_network("Home", device_name="A")
        root = _root(a)
        for i in range(prose_skills.MAX_FILES + 1):
            _write(root / "many" / ("SKILL.md" if i == 0 else f"f{i}.md"), "z")

        def held_warnings():
            return [r for r in caplog.records if r.levelname == "WARNING"
                    and r.getMessage().startswith("Prose skill many not synced")]

        caplog.set_level("INFO", logger=prose_skills.log.name)
        memory_records.publish()
        memory_records.publish()
        assert len(held_warnings()) == 1
        assert held_warnings()[0].getMessage() == (
            "Prose skill many not synced: the folder has 33 text files and the limit is 32. "
            "It has not synced to other workers yet")

        # A different reason is news and logs again, once.
        _write(root / "many" / "SKILL.md", "y" * (prose_skills.MAX_FILE_BYTES + 1))
        memory_records.publish()
        memory_records.publish()
        assert len(held_warnings()) == 2
        assert "SKILL.md is 64.1 KiB and the limit per file is 64 KiB" in held_warnings()[1].getMessage()

        # Back within the limits it syncs and forgets; holding it again warns again.
        for i in range(1, prose_skills.MAX_FILES + 1):
            (root / "many" / f"f{i}.md").unlink()
        _write(root / "many" / "SKILL.md", "fits")
        memory_records.publish()
        assert "prose-skill:many" in _ids(a)
        assert "many" not in prose_skills._held_logged
        assert any(r.getMessage() == "Prose skill many now synced" for r in caplog.records)
        _write(root / "many" / "SKILL.md", "y" * (prose_skills.MAX_FILE_BYTES + 1))
        memory_records.publish()
        assert len(held_warnings()) == 3


def _status_of(name):
    return next((s for s in prose_skills.status()["skills"] if s["name"] == name), None)


def test_held_folder_is_reported_with_limit_size_and_since(workers, caplog, monkeypatch):
    monkeypatch.setattr(prose_skills, "_held_logged", {})
    caplog.set_level("WARNING", logger=prose_skills.log.name)
    a, b = workers("a"), workers("b")
    with a.active():
        engine.create_network("Home", device_name="A")
        skill = _root(a) / "audit"
        _write(skill / "SKILL.md", SKILL)
        _write(skill / "references" / "r0.md", "r" * 60000)
        memory_records.publish()
        assert _status_of("audit") is None  # syncs whole: nothing to report
    join(a, b)
    with b.active():
        memory_records.apply_to_files(_ids(b))
    with a.active():
        # Five 60 000-byte references: every file fits, the folder does not.
        for i in range(1, 5):
            _write(skill / "references" / f"r{i}.md", "r" * 60000)
        assert memory_records.publish() == 0
        total = len(SKILL.encode()) + 5 * 60000
        held = _status_of("audit")["held"]
        assert held["problems"] == [{"limit": "folder_bytes", "measured": total, "max": 256 * 1024}]
        assert held["synced_before"] is True and held["since"]
        warning = [r.getMessage() for r in caplog.records if "audit not synced" in r.getMessage()]
        assert warning == [f"Prose skill audit not synced: the folder is {prose_skills._kib(total)} of text "
                           "and the limit is 256 KiB. Neither edits nor a deletion are sent to other workers until it fits"]
        # Growing further updates the size but keeps since; no second warning.
        _write(skill / "references" / "r5.md", "r" * 100)
        memory_records.publish()
        again = _status_of("audit")["held"]
        assert again["since"] == held["since"] and again["problems"][0]["measured"] == total + 100
        assert len([r for r in caplog.records if "audit not synced" in r.getMessage()]) == 1
    converge([a, b])
    with b.active():
        # The peer still runs the last published version.
        memory_records.apply_to_files(_ids(b))
        assert sorted(p.name for p in (_root(b) / "audit" / "references").iterdir()) == ["r0.md"]
    with a.active():
        for i in range(1, 6):
            (skill / "references" / f"r{i}.md").unlink()
        _write(skill / "SKILL.md", SKILL + "Trimmed.\n")
        assert memory_records.publish() == 1
        assert _status_of("audit") is None


def test_skipped_extras_are_reported_but_compiled_python_is_not(workers):
    a = workers("a")
    with a.active():
        engine.create_network("Home", device_name="A")
        skill = _root(a) / "tools"
        _write(skill / "SKILL.md", SKILL)
        for i in range(1, prose_skills.MAX_FILES):
            _write(skill / f"f{i}.md", "t")
        _write(skill / "big.md", "x" * (prose_skills.MAX_FILE_BYTES + 1))
        _write(skill / "assets" / "logo.png", b"\x89PNG\r\n\x1a\n\xff\xfe")
        # Compiled Python neither counts toward the 32 files nor shows up as a problem.
        _write(skill / "scripts" / "__pycache__" / "run.cpython-312.pyc", b"\xcb\x0d\r\n\x00\xff")
        _write(skill / "scripts" / "old.pyc", b"\xcb\x0d\r\n\x00\xff")
        assert memory_records.publish() == 1
        assert "prose-skill:tools" in _ids(a)
        report = _status_of("tools")
        assert report["held"] is None and report["skipped_total"] == 2
        assert report["skipped"] == [
            {"path": "assets/logo.png", "reason": "encoding", "bytes": 10},
            {"path": "big.md", "reason": "size", "bytes": prose_skills.MAX_FILE_BYTES + 1},
        ]

        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app.api import network as network_api
        from app.api.auth import require_auth
        app = FastAPI()
        app.include_router(network_api.router)
        app.dependency_overrides[require_auth] = lambda: "user"
        client = TestClient(app)
        # Skill names and file paths are this worker's own: owners only.
        app.dependency_overrides[network_api._owner_request] = lambda: False
        assert "prose_skills" not in client.get("/api/v1/network/status").json()
        app.dependency_overrides[network_api._owner_request] = lambda: True
        body = client.get("/api/v1/network/status").json()["prose_skills"]
        assert body["limits"] == {"file_bytes": 65536, "folder_bytes": 262144, "files": 32, "depth": 3}
        assert [s["name"] for s in body["skills"]] == ["tools"]


def test_folders_below_the_depth_limit_are_reported_as_skipped(workers):
    a = workers("a")
    with a.active():
        engine.create_network("Home", device_name="A")
        skill = _root(a) / "deep"
        _write(skill / "SKILL.md", SKILL)
        _write(skill / "references" / "sub" / "ok.md", "at the deepest level that syncs")
        _write(skill / "references" / "sub" / "deeper" / "lost.md", "never syncs")
        # A pruned folder holding only compiled Python is not a problem.
        _write(skill / "references" / "sub" / "__pycache__" / "x.cpython-312.pyc", b"\xcb")
        assert memory_records.publish() == 1
        row = a.sql("SELECT content FROM network_memory_records WHERE id='prose-skill:deep'")[0]
        files = prose_skills.decode(row["content"])
        assert "references/sub/ok.md" in files and "references/sub/deeper/lost.md" not in files
        report = _status_of("deep")
        assert report["held"] is None
        assert report["skipped"] == [{"path": "references/sub/deeper/", "reason": "depth", "bytes": 0}]


def test_kib_rounds_up_so_a_size_past_the_limit_never_reads_equal():
    assert prose_skills._kib(256 * 1024) == "256 KiB"
    assert prose_skills._kib(256 * 1024 + 1) == "256.1 KiB"
    assert prose_skills._kib(271 * 1024) == "271 KiB"


def test_hostile_records_are_rejected():
    assert prose_skills.decode(prose_skills.encode({"SKILL.md": "ok", "references/a.md": "a"})) is not None
    for files in ({"../escape.md": "x", "SKILL.md": "x"}, {"SKILL.md": "x", "a/../../b": "x"},
                  {"SKILL.md": "x", ".git/config": "x"}, {"SKILL.md": "x", "a/b/c/d.md": "too deep"},
                  {"README.md": "no skill file"},
                  {"SKILL.md": "x" * (prose_skills.MAX_FILE_BYTES + 1)},
                  {f"f{i}.md" if i else "SKILL.md": "x" for i in range(prose_skills.MAX_FILES + 1)}):
        assert prose_skills.decode(prose_skills.encode(files)) is None
    assert prose_skills.decode("not json") is None
    assert prose_skills.decode(json.dumps({"schema": 99, "files": {"SKILL.md": "x"}})) is None


def test_invalid_record_name_is_ignored(workers):
    a = workers("a")
    with a.active():
        engine.create_network("Home", device_name="A")
        content = prose_skills.encode({"SKILL.md": "x"})
        for rid in ("prose-skill:../evil", "prose-skill:.hidden"):
            a.sql("INSERT INTO network_memory_records (id, kind, scope, content, content_hash, deleted) "
                  "VALUES (?, 'prose_skill', 'global', ?, 'h', 0)", (rid, content))
        assert memory_records.apply_to_files(["prose-skill:../evil", "prose-skill:.hidden"]) == 0
        assert not (a.data_dir / "fluid" / "evil").exists()
        assert not _root(a).exists()
