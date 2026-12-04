"""#1693: a peer's winning deletion must not destroy attachment bytes it never saw.

Worker B adds an attachment to a shared note; worker A deletes the note. When
B applies A's deletion, ``ON DELETE CASCADE`` removes B's attachment row, and
with it ``note_attachments.data``: the only copy of the bytes, since no op
carries them. A deletion of the attachment itself by a peer that did not sign
its current version has the same effect.

Now the losing attachment is kept as a conflict, and its bytes stay readable
by ``blob_hash`` here (and servable to peers) while a conflict names them.
Dismissing or expiring the last such conflict frees them.
"""
import asyncio
import hashlib
from datetime import datetime, timezone

import pytest

from app.db import database, notes
from app.db import network as store
from app.network import blobs, engine
from tests.core.network.harness import converge, exchange, join
from tests.core.network.test_pending_apply_budget import pg_workers, private_cluster  # noqa: F401

PAYLOAD = b"bytes only worker B ever held"
HASH = hashlib.sha256(PAYLOAD).hexdigest()


@pytest.fixture(autouse=True)
def no_grace(monkeypatch):
    # The sweep's grace period protects a keep whose conflict is not
    # committed yet; these tests sweep only after the apply committed.
    monkeypatch.setattr(blobs, "KEPT_GRACE_SECONDS", 0, raising=False)


def _pair(factory):
    a, b = factory("a"), factory("b")
    with a.active():
        engine.create_network("Home")
    join(a, b)
    with a.active():
        notes.create_note("n1", "Shared note", "body")
        engine.scan_all()
    converge([a, b])
    return a, b


def _attach(worker, attachment_id="att-b", note_id="n1", data=PAYLOAD):
    with worker.active():
        notes.create_note_attachment(attachment_id, note_id, f"{attachment_id}.txt", f"notes/{attachment_id}.txt",
                                     "text/plain", len(data), data)
        engine.scan_all()


def _deliver(a, b, delivery, collection):
    if delivery == "ops":
        result = exchange(a, b)
        assert result.retry == 0, result.reasons
        return
    with a.active():
        chunk = engine.snapshot_chunk(collection, 0)
    with b.active():
        engine.apply_snapshot_chunk(chunk)


def _attachment_conflicts(worker, record_id=None):
    with worker.active():
        return [c for c in store.list_conflicts() if c["collection"] == "note_attachments"
                and (record_id is None or c["record_id"] == record_id)]


def _read(worker, hash_value=HASH):
    with worker.active():
        return blobs.read_local(hash_value)


def _settle(a, b):
    for _ in range(3):
        converge([a, b])
        for worker in (a, b):
            with worker.active():
                engine.scan_all()
    converge([a, b])


def _cascaded(factory, delivery="ops"):
    """B's published attachment, then A's winning deletion of its note."""
    a, b = _pair(factory)
    _attach(b)
    with a.active():
        notes.delete_note("n1")
        engine.scan_all()
    _deliver(a, b, delivery, "notes")
    return a, b


@pytest.mark.parametrize("delivery", ["ops", "snapshot"])
@pytest.mark.parametrize("backend", ["shim", "postgres"])
def test_a_winning_note_deletion_keeps_the_losing_attachment_bytes(request, backend, delivery):
    a, b = _cascaded(request.getfixturevalue("pg_workers" if backend == "postgres" else "workers"), delivery)
    with b.active():
        assert notes.get_note("n1") is None
        assert notes.get_note_attachment("att-b") is None
    assert _read(b) == PAYLOAD
    [conflict] = _attachment_conflicts(b, "att-b")
    assert conflict["losing_record"]["blob_hash"] == HASH
    assert conflict["losing_record"]["filename"] == "att-b.txt"
    assert (conflict["losing_device_id"], conflict["winning_device_id"]) == (b.device_id, a.device_id)

    _settle(a, b)
    assert _read(b) == PAYLOAD
    assert len(_attachment_conflicts(b, "att-b")) == 1
    with b.active():
        # Servable to a peer by hash, like any blob this worker holds.
        assert blobs.read_local_range(HASH, 3, 5) == (PAYLOAD[3:8], len(PAYLOAD))


@pytest.mark.parametrize("delivery", ["ops", "snapshot"])
def test_an_unscanned_attachment_is_kept_too(workers, delivery):
    """#1605 signs the unpublished child first; its bytes must survive as well."""
    a, b = _pair(workers)
    with b.active():
        notes.create_note_attachment("att-b", "n1", "att-b.txt", "notes/att-b.txt", "text/plain",
                                     len(PAYLOAD), PAYLOAD)
    with a.active():
        notes.delete_note("n1")
        engine.scan_all()
    _deliver(a, b, delivery, "notes")
    assert _read(b) == PAYLOAD
    [conflict] = _attachment_conflicts(b, "att-b")
    assert conflict["losing_record"]["blob_hash"] == HASH


@pytest.mark.parametrize("delivery", ["ops", "snapshot"])
def test_a_peer_attachment_deletion_keeps_the_bytes(workers, delivery):
    """A deletes B's attachment itself: the conflict main already records
    names a hash whose bytes must still be here."""
    a, b = _pair(workers)
    _attach(b)
    converge([a, b])
    with a.active():
        assert notes.delete_note_attachment("att-b")
        engine.scan_all()
    _deliver(a, b, delivery, "note_attachments")
    with b.active():
        assert notes.get_note_attachment("att-b") is None
    assert _read(b) == PAYLOAD
    [conflict] = _attachment_conflicts(b, "att-b")
    assert conflict["losing_record"]["blob_hash"] == HASH


def test_an_attachment_the_deleter_signed_is_not_kept(workers):
    """A deleted a note with its own attachment: B has nothing to keep."""
    a, b = _pair(workers)
    _attach(a, "att-a")
    converge([a, b])
    with b.active():
        assert blobs.store_fetched(HASH, PAYLOAD)
        assert notes.get_note_attachment_data("att-a") == PAYLOAD
    with a.active():
        notes.delete_note("n1")
        engine.scan_all()
    exchange(a, b)
    assert _attachment_conflicts(b) == []
    assert _read(b) is None


def test_dismissing_the_last_conflict_frees_the_kept_bytes(workers):
    a, b = _pair(workers)
    _attach(b, "att-b")
    _attach(b, "att-b2")  # the same bytes under a second attachment
    with a.active():
        notes.delete_note("n1")
        engine.scan_all()
    exchange(a, b)
    first, second = sorted(_attachment_conflicts(b), key=lambda c: c["record_id"])
    assert (first["record_id"], second["record_id"]) == ("att-b", "att-b2")
    with b.active():
        assert store.delete_conflict(first["id"])
    assert _read(b) == PAYLOAD  # still named by the other conflict
    with b.active():
        assert store.delete_conflict(second["id"])
    assert _read(b) is None


def test_an_expired_conflict_frees_the_kept_bytes(workers):
    a, b = _cascaded(workers)
    assert _read(b) == PAYLOAD
    with b.active():
        with database.get_db() as conn:
            conn.cursor().execute("UPDATE sync_conflicts SET expires_at = %s",
                                  (datetime(2000, 1, 1, tzinfo=timezone.utc).isoformat(),))
        assert store.expire_conflicts() == 1
    assert _read(b) is None


@pytest.mark.parametrize("deleted", ["note", "attachment"])
def test_a_rejoining_worker_keeps_the_bytes(workers, deleted):
    """B leaves (its rows stay, its sync records go), A deletes, B rejoins:
    the first snapshot applies A's tombstone before B scans anything."""
    a, b = _pair(workers)
    _attach(b)
    converge([a, b])
    with b.active():
        engine.leave_network()
    with a.active():
        if deleted == "note":
            notes.delete_note("n1")
        else:
            assert notes.delete_note_attachment("att-b")
        engine.scan_all()
    join(a, b)
    with b.active():
        assert notes.get_note_attachment("att-b") is None
    assert _read(b) == PAYLOAD
    [conflict] = _attachment_conflicts(b, "att-b")
    assert conflict["losing_record"]["blob_hash"] == HASH
    assert (conflict["losing_device_id"], conflict["winning_device_id"]) == (b.device_id, a.device_id)


def test_an_artifact_download_writes_its_file_from_kept_bytes(workers, monkeypatch, tmp_path):
    """An artifact with the kept bytes arrives: its download needs the file."""
    from app.core import artifact_store
    from app.db.artifacts import upsert_artifact

    a, b = _cascaded(workers)
    monkeypatch.setattr(artifact_store, "ARTIFACTS_DIR", tmp_path / "b-artifacts")
    with b.active():
        upsert_artifact(HASH, len(PAYLOAD), "text/plain", "same.txt", None)
        assert artifact_store.artifact_path(HASH) is None
        assert asyncio.run(blobs.fetch_one(HASH)) is True
        assert artifact_store.artifact_path(HASH).read_bytes() == PAYLOAD


def test_kept_bytes_stay_with_the_network_that_kept_them(workers):
    a, b = _cascaded(workers)
    assert _read(b) == PAYLOAD
    with b.active():
        engine.leave_network()
        assert blobs.read_local(HASH) is None
        engine.create_network("Elsewhere")
        assert blobs.read_local(HASH) is None
        assert blobs.read_local_range(HASH, 0, 4) is None
        # Its conflicts left with the old network: maintenance reclaims it.
        assert blobs.sweep_kept() == 1
        assert list(blobs._kept_root().glob("*/??/*")) == []


def test_a_new_networks_conflict_does_not_hold_a_former_networks_copy(workers):
    """The same bytes kept again in a second network: its conflict holds only
    that network's copy, and the first network's copy goes at the next sweep."""
    a, b = _cascaded(workers)
    with b.active():
        [former] = blobs._kept_root().glob("*/??/*")
        engine.leave_network()
        engine.create_network("Elsewhere")
    c = workers("c")
    join(b, c)
    with b.active():
        notes.create_note("n2", "Second note", "body")
        engine.scan_all()
    converge([b, c])
    _attach(b, "att-b2", "n2")
    with c.active():
        notes.delete_note("n2")
        engine.scan_all()
    exchange(c, b)
    assert len(_attachment_conflicts(b, "att-b2")) == 1
    with b.active():
        assert blobs.sweep_kept() == 1
        [current] = blobs._kept_root().glob("*/??/*")
        assert current != former and not former.exists()
    assert _read(b) == PAYLOAD


def test_kept_bytes_fill_an_attachment_that_names_them_again(workers):
    """The same file attached again elsewhere arrives without bytes: the kept
    copy fills it, instead of the attachment counting as present while its
    row has no data."""
    a, b = _cascaded(workers)
    with a.active():
        notes.create_note("n2", "Another note", "body")
        notes.create_note_attachment("att-new", "n2", "again.txt", "notes/again.txt", "text/plain",
                                     len(PAYLOAD), PAYLOAD)
        engine.scan_all()
    exchange(a, b)
    with b.active():
        assert notes.get_note_attachment_data("att-new") == PAYLOAD
