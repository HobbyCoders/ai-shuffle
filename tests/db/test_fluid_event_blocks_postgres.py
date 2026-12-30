"""The packer of ``fluid_session_events`` on PostgreSQL: what it moves reads the
same, and nothing that interrupts it loses or changes an event."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading

import psycopg2
import pytest

from app.db import base, event_blocks, fluid_event_store as store, fluid_events
from app.db.event_blocks import DamagedBlockError
from app.db.fluid_event_store import Idle
from tests.db import fluid_event_cases as cases
from tests.db.fluid_event_cases import CHAT, READERS, SDK
from tests.db.postgres_harness import pg_schema, requires_real_pg  # noqa: F401

pytestmark = requires_real_pg

OLD = [*cases.turn(1, "one"), *cases.turn(15, "two", provider="acp")]
NEW = cases.turn(40, "three")
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module", autouse=True)
def schema(pg_schema):  # noqa: F811
    from app.db import database
    database.init_database()


def _clear():
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute(f"DELETE FROM {store.ROWS}")
        cur.execute(f"DELETE FROM {store.BLOCKS}")
        for table in ("fluid_session_nodes", "fluid_sessions"):
            cur.execute(f"DELETE FROM {table}")
        cur.execute("DELETE FROM runs WHERE session_id LIKE %s", (CHAT + "%",))
        cur.execute("DELETE FROM sessions WHERE id LIKE %s", (CHAT + "%",))
        cur.execute("DELETE FROM system_settings WHERE key = %s", (store.gate.key,))


@pytest.fixture(autouse=True)
def chat(monkeypatch):
    cases.small_blocks(monkeypatch)
    _clear()
    with base.get_db() as conn:
        cases.add_chat(conn.cursor())
    yield
    _clear()


@pytest.fixture
def other():
    """A second connection with its own transactions."""
    conn = psycopg2.connect(os.environ["TEST_POSTGRES_DSN"])
    yield conn
    conn.close()


def _idle():
    from datetime import datetime, timedelta, timezone
    return Idle(SDK, (datetime.now(timezone.utc) - timedelta(days=7)).isoformat())


def _texts():
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute(f"SELECT session_id, seq, event::text AS text FROM {store.ROWS} ORDER BY 1, 2")
        return [tuple(row.values()) for row in map(dict, cur.fetchall())]


def _typed_fields():
    with base.get_db() as conn:
        return store.read_fields(conn.cursor(), SDK, ("seq", "automatic", "is_error", "steers", "ui"),
                                 ("TurnStarted", "ToolUse", "ToolResult", "SteerDelivered"))


# ─── Same answers ────────────────────────────────────────────────────────────

def test_every_reader_answers_the_same_for_rows_blocks_and_both():
    cases.write(OLD)
    fluid_events.maintain_fluid_event_log(7)
    rows, _ = cases.counts()
    unpacked, typed = cases.answers(), _typed_fields()
    assert [name for name, answer in unpacked.items() if not answer] == ["store.read no class"]

    totals = cases.pack()
    assert cases.counts() == (0, rows) and totals["blocks"] > 1 and not totals["failed"]
    cases.assert_same(cases.answers(), unpacked)
    assert _typed_fields() == typed

    cases.write(NEW)
    both, typed = cases.answers(), _typed_fields()
    assert cases.counts() == (len(NEW), rows)
    with base.get_db() as conn:
        store.delete(conn.cursor(), [SDK])
    cases.close_gate()
    cases.write(OLD)
    fluid_events.maintain_fluid_event_log(7)
    cases.write(NEW)
    assert cases.counts() == (rows + len(NEW), 0)
    cases.assert_same(both, cases.answers())
    assert _typed_fields() == typed


@pytest.fixture
def before_blocks():
    """The database as the version before packed events left it."""
    from app.db import database
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute(f"DROP TABLE {store.BLOCKS}")
        cur.execute("UPDATE system_settings SET value = 'an older version' WHERE key = %s",
                    (database.MIGRATIONS_FINGERPRINT_KEY,))
    yield
    database.init_database()


def test_an_existing_install_gains_the_blocks_table(before_blocks):
    from app.core.provider.fluid_transcript import delete_fluid_session_data
    from app.db import database

    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT version FROM schema_version")
        assert cur.fetchone()["version"] == database.SCHEMA_VERSION  # So the bootstrap is not replayed.
        for event in OLD:
            cur.execute(f"INSERT INTO {store.ROWS} VALUES (%s, %s, %s)",
                        (SDK, event.seq, json.dumps({"_cls": type(event).__name__, "seq": event.seq})))
    database.init_database()
    cases.write(NEW)
    assert [row["seq"] for row in READERS["store.read"]()] == [event.seq for event in [*OLD, *NEW]]
    assert READERS["engine last seq"]() == NEW[-1].seq
    assert "packed" not in fluid_events.maintain_fluid_event_log(7) and cases.counts()[1] == 0
    delete_fluid_session_data(SDK)
    assert cases.counts() == (0, 0)


def test_a_database_from_before_blocks_can_be_migrated_but_not_read(before_blocks):
    from scripts import network_migrate

    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("UPDATE sessions SET instance_id = 'old-install' WHERE id = %s", (CHAT,))
        cur.execute(f"INSERT INTO {store.ROWS} VALUES (%s, 2, '{{\"b\": 1}}'), (%s, 1, '{{\"a\": 1}}')", (SDK, SDK))
    bundle = json.loads(json.dumps(network_migrate.export_bundle("old-install")))
    rows = bundle["tables"][network_migrate.EVENT_LOG]
    assert sorted((row["seq"], json.loads(network_migrate._decode(row["event"]))) for row in rows) == [
        (1, {"a": 1}), (2, {"b": 1})]
    with pytest.raises(psycopg2.errors.UndefinedTable):
        READERS["store.read"]()
    from app.db import database
    database.init_database()
    with base.get_db() as conn:
        store.delete(conn.cursor(), [SDK])
    assert network_migrate.import_bundle(bundle)[network_migrate.EVENT_LOG] == 2
    assert [row["event"] for row in READERS["store.read"]()] == [{"a": 1}, {"b": 1}]


def test_the_block_data_is_stored_as_it_is():
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT attstorage FROM pg_attribute WHERE attrelid = %s::regclass AND attname = 'data'",
                    (store.BLOCKS,))
        assert cur.fetchone()["attstorage"] == "e"


def test_a_full_size_block_of_real_volume():
    big = [event_blocks.Row(seq, "ToolResult", json.dumps({"_cls": "ToolResult", "output": "line %d\n" % seq * 200}))
           for seq in range(1, 1200)]
    block = event_blocks.encode(big)
    assert block.raw_bytes > 1024 ** 2 and len(block.data) * 5 < block.raw_bytes


# ─── Interrupted ─────────────────────────────────────────────────────────────

def _during_pack(monkeypatch, act, *, checked=False):
    """Run ``act`` once in the step that moves the rows: before its idle check,
    or (``checked``) after it, when only the DELETE and the commit are left."""
    real, asked, pending = store._in_use, [], [act]

    def in_use(cur, idle):
        asked.append(1)  # A step asks twice: before it reads, and before it moves.
        now = len(asked) == 2 and pending
        if now and not checked:
            pending.pop()()
        answer = real(cur, idle)
        if now and checked:
            pending.pop()()
        return answer

    monkeypatch.setattr(store, "_in_use", in_use)
    return pending


def _move(cur):
    """One whole step inside the caller's transaction."""
    rows = store.next_rows(cur, _idle())
    return rows and store.move_into_block(cur, _idle(), rows, store.make_block(_idle(), rows))


def test_an_event_stored_during_the_step_is_never_lost(monkeypatch, other):
    """A writer that takes no lock (the start-up repair) puts an event into the
    packed range: the DELETE would take it, so the step is rolled back."""
    cases.write(OLD)
    fluid_events.maintain_fluid_event_log(7)
    before = _texts()
    late = '{"_cls": "SubagentEvent", "late": true}'

    def act():
        with other, other.cursor() as cur:
            cur.execute(f"INSERT INTO {store.ROWS} VALUES (%s, 6, %s)", (SDK, late))
    pending = _during_pack(monkeypatch, act)
    totals = cases.pack()
    assert not pending and totals["failed"] == 1 and totals["blocks"] == 0
    assert _texts() == sorted([*before, (SDK, 6, late)])


@pytest.mark.parametrize("statement", [
    f"UPDATE {store.ROWS} SET event = event || '{{\"changed\": 1}}' WHERE session_id = '{SDK}' AND seq = 2",
    f"DELETE FROM {store.ROWS} WHERE session_id = '{SDK}' AND seq = 2",
])
def test_a_row_changed_during_the_step_rolls_it_back(monkeypatch, other, statement, caplog):
    cases.write(OLD)

    def act():
        with other, other.cursor() as cur:
            cur.execute(statement)
    _during_pack(monkeypatch, act)
    totals = cases.pack()
    assert totals["failed"] == 1 and cases.counts()[1] == 0
    assert "changed while they were packed" in caplog.text


def test_a_chat_that_wakes_up_during_the_step_is_left_alone(monkeypatch, other):
    cases.write(OLD)

    def act():
        with other, other.cursor() as cur:
            cur.execute("UPDATE sessions SET updated_at = NOW() WHERE id = %s", (CHAT,))
    _during_pack(monkeypatch, act)
    totals = cases.pack()
    assert totals["blocks"] == totals["failed"] == 0 and cases.counts()[1] == 0


def test_a_chat_whose_engine_is_storing_events_is_left_alone(other):
    cases.write(OLD)
    with other.cursor() as cur:
        cur.execute("SELECT 1 FROM fluid_sessions WHERE session_id = %s FOR SHARE", (SDK,))
        totals = cases.pack()
    other.rollback()
    assert totals["blocks"] == totals["failed"] == 0 and cases.counts()[1] == 0


def test_a_replayed_event_racing_the_packer_is_not_stored_twice():
    """The insert waits for the packer to delete the same seq, and would then succeed."""
    cases.write(OLD)
    cases.open_gate()
    done = threading.Event()

    def replay():
        cases.write(OLD[:1])
        done.set()

    writer = threading.Thread(target=replay)
    with base.get_db() as conn:
        assert _move(conn.cursor())
        writer.start()
        assert not done.wait(0.5)
    writer.join(10)
    assert done.is_set()
    seqs = [row["seq"] for row in READERS["store.read"]()]
    assert seqs == [event.seq for event in OLD]
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute(f"SELECT 1 FROM {store.ROWS} WHERE session_id = %s AND seq = 1", (SDK,))
        assert cur.fetchone() is None


def test_readers_never_see_a_gap_while_the_packer_runs():
    cases.write(OLD)
    fluid_events.maintain_fluid_event_log(7)
    expected = READERS["store.read"]()
    stop, wrong = threading.Event(), []

    def read():
        while not stop.is_set():
            if READERS["store.read"]() != expected or READERS["engine replay"]()[-1].seq != expected[-1]["seq"]:
                wrong.append(1)

    readers = [threading.Thread(target=read) for _ in range(3)]
    for thread in readers:
        thread.start()
    try:
        for _ in range(8):
            cases.pack()
            with base.get_db() as conn:
                for key in store.block_keys(conn.cursor()):
                    store.unpack(conn.cursor(), *key)
    finally:
        stop.set()
        for thread in readers:
            thread.join(20)
    assert not wrong


def test_compressing_a_block_holds_no_connection(monkeypatch):
    held, compress = [], event_blocks.lzma.compress

    def watched(*args, **kwargs):
        held.append(len(base._pg_pool._used))
        return compress(*args, **kwargs)

    monkeypatch.setattr(event_blocks.lzma, "compress", watched)
    cases.write(OLD)
    assert cases.pack()["blocks"] == len(held) > 1
    assert set(held) == {0}


def test_two_passes_at_once_pack_every_event_once(caplog):
    """The owner's maintenance button while the scheduled pass runs."""
    cases.write(OLD)
    fluid_events.maintain_fluid_event_log(7)
    before, rows = cases.answers(), cases.counts()[0]
    cases.open_gate()
    results = []
    passes = [threading.Thread(target=lambda: results.append(fluid_events.maintain_fluid_event_log(7)["packed"]))
              for _ in range(3)]
    for thread in passes:
        thread.start()
    for thread in passes:
        thread.join(30)
    assert len(results) == 3 and not [r for r in results if r["failed"]], caplog.text
    cases.pack()
    assert cases.counts() == (0, rows)
    cases.assert_same(cases.answers(), before)


# A chat that wakes up after the last idle check is packed all the same. These
# are why that is right: nothing of it is lost, and it goes on from the block.

def _wake(events):
    from app.db import runs
    assert runs.claim_run(CHAT, "runner", 60)
    cases.write(events)


def test_a_run_that_starts_after_the_last_check_loses_nothing(monkeypatch):
    from app.core.provider import fluid_pg_store

    cases.write(OLD)
    fluid_events.maintain_fluid_event_log(7)
    before = READERS["store.read"]()
    pending = _during_pack(monkeypatch, lambda: _wake(NEW), checked=True)
    totals = cases.pack()
    assert not pending and totals["blocks"] == 1 and not totals["failed"]
    assert cases.counts()[1] == totals["rows"]
    log = READERS["store.read"]()
    assert log[:len(before)] == before
    assert [row["seq"] for row in log[len(before):]] == [event.seq for event in NEW]
    assert fluid_pg_store._last_event_seq_sync(SDK) == NEW[-1].seq
    assert [event.seq for event in READERS["engine replay"]()] == [row["seq"] for row in log]


def test_an_engine_that_claims_the_chat_after_the_last_check_waits_and_loses_nothing(monkeypatch):
    from app.core.provider import fluid_pg_store

    cases.write(OLD)
    fluid_events.maintain_fluid_event_log(7)
    before, done = READERS["store.read"](), threading.Event()

    def engine():
        generation = fluid_pg_store._claim_session_sync(SDK, stop=threading.Event())
        assert fluid_pg_store._append_events_sync(SDK, NEW, generation=generation)
        done.set()

    thread = threading.Thread(target=engine)

    def act():
        thread.start()
        assert not done.wait(0.5)  # The packer holds the session row to its commit.

    pending = _during_pack(monkeypatch, act, checked=True)
    totals = cases.pack()
    thread.join(10)
    assert done.is_set() and not pending and totals["blocks"] >= 1 and not totals["failed"]
    log = READERS["store.read"]()
    assert log[:len(before)] == before
    assert [row["seq"] for row in log[len(before):]] == [event.seq for event in NEW]


# ─── Deleting while events move ──────────────────────────────────────────────

def _delete_as_a_chat(sdk):
    from app.core.provider.fluid_transcript import delete_fluid_session_data
    delete_fluid_session_data(sdk)


def _delete_as_a_discarded_move(sdk):
    from app.network import handoff
    with base.get_db() as conn:
        handoff._delete_history(conn.cursor(), CHAT, "no-token", sdk)


def _delete_events_only(sdk):
    with base.get_db() as conn:
        store.delete(conn.cursor(), [sdk])


@pytest.mark.parametrize("delete", [_delete_as_a_chat, _delete_as_a_discarded_move, _delete_events_only])
@pytest.mark.parametrize("moving", ["unpack", "pack"])
def test_a_delete_waits_for_a_move_and_leaves_nothing(delete, moving):
    """The log has no ``fluid_sessions`` row to wait for."""
    sdk, done = "ses_orphan", threading.Event()
    cases.write(cases.turn(1, "x", sdk=sdk), sdk)
    if moving == "unpack":
        cases.pack()
    cases.open_gate()

    def run():
        delete(sdk)
        done.set()

    thread = threading.Thread(target=run)
    with base.get_db() as conn:
        cur = conn.cursor()
        if moving == "unpack":
            assert [store.unpack(cur, *key) for key in store.block_keys(cur)]
        else:
            idle = Idle(sdk, _idle().cutoff, newest_seq=14)
            rows = store.next_rows(cur, idle)
            assert store.move_into_block(cur, idle, rows, store.make_block(idle, rows))
        thread.start()
        assert not done.wait(0.5)
    thread.join(10)
    assert done.is_set() and cases.counts(sdk) == (0, 0)


def test_a_move_finds_nothing_after_a_delete():
    cases.write(OLD)
    cases.pack()
    with base.get_db() as conn:
        keys = store.block_keys(conn.cursor())
    restored = []

    def unpack():
        with base.get_db() as conn:
            restored.append([store.unpack(conn.cursor(), *key) for key in keys])

    thread = threading.Thread(target=unpack)
    with base.get_db() as conn:
        store.delete(conn.cursor(), [SDK])
        thread.start()
        thread.join(0.5)
        assert not restored
    thread.join(10)
    assert restored == [[0] * len(keys)] and cases.counts() == (0, 0)


def test_a_chat_deleted_while_its_block_is_made_stays_deleted(monkeypatch):
    real = store.make_block

    def make(idle, rows):
        block = real(idle, rows)
        _delete_as_a_chat(idle.session_id)
        return block

    monkeypatch.setattr(store, "make_block", make)
    cases.write(OLD)
    totals = cases.pack()
    assert totals["blocks"] == totals["failed"] == 0 and cases.counts() == (0, 0)


KILLED = """
import os, signal
from psycopg2.extensions import parse_dsn
from app.core.config import settings
endpoint = parse_dsn(os.environ["TEST_POSTGRES_DSN"])
object.__setattr__(settings, "get_database_connection", lambda: dict(endpoint))
from app.db import base, event_blocks, fluid_event_store as store, fluid_events
event_blocks.BLOCK_BYTES, event_blocks.MIN_BLOCK_BYTES = 4096, 1
base.init_pool(min_conn=1, max_conn=2)
kill = lambda *a, **k: os.kill(os.getpid(), signal.SIGKILL)
if {when!r} == "before commit":
    real = store.move_into_block
    store.move_into_block = lambda *step: (real(*step), kill())
elif {when!r} == "before the move":
    store.make_block = kill
else:
    event_blocks.Pace.rest = kill
fluid_events.maintain_fluid_event_log(7)
"""


@pytest.mark.skipif(sys.platform == "win32", reason="SIGKILL")
@pytest.mark.parametrize("when", ["before the move", "before commit", "between two blocks"])
def test_a_killed_process_leaves_a_chat_that_reads_the_same(when):
    cases.write(OLD)
    fluid_events.maintain_fluid_event_log(7)
    before = cases.answers()
    cases.open_gate()
    killed = subprocess.run([sys.executable, "-c", KILLED.format(when=when)], cwd=ROOT, timeout=60,
                            capture_output=True, text=True, check=False)
    assert killed.returncode == -signal.SIGKILL, killed.stderr
    rows, packed = cases.counts()
    assert rows and bool(packed) == (when == "between two blocks")
    cases.assert_same(cases.answers(), before)
    cases.pack()
    assert cases.counts()[0] == 0
    cases.assert_same(cases.answers(), before)


# ─── Unpacking ───────────────────────────────────────────────────────────────

@pytest.fixture
def disk(monkeypatch, tmp_path):
    """The test cluster is not laid out like a worker's, so say where it is."""
    from app.maintenance import session_recall_cache
    monkeypatch.setattr(session_recall_cache, "managed_data_directory", lambda *_: tmp_path)

    def free(amount):
        monkeypatch.setattr(event_blocks.shutil, "disk_usage", lambda _: type("U", (), {"free": amount}))
    free(10 ** 12)
    return free


def test_unpacking_restores_every_row_and_turns_packing_off(disk):
    from app.maintenance.fluid_event_blocks import unpack_all

    cases.write(OLD)
    orphan = "ses_orphan"
    cases.write(cases.turn(1, "x", sdk=orphan), orphan)
    fluid_events.maintain_fluid_event_log(7)
    before = _texts()
    cases.pack()
    assert _texts() == []
    assert unpack_all() == (len(before), [])
    assert _texts() == before
    assert "packed" not in fluid_events.maintain_fluid_event_log(7)
    assert fluid_events.packing_status() == "off"
    with base.get_db() as conn:
        store.gate.turn_on(conn.cursor())
    assert fluid_events.packing_status().startswith("waiting (0.0")


def test_unpacking_checks_the_disk_before_it_changes_anything(disk):
    from app.maintenance.fluid_event_blocks import unpack_all
    from app.maintenance.session_recall_cache import ManagedDataDirectoryError

    cases.write(OLD)
    cases.pack()
    before = cases.counts()
    disk(1024 ** 3)
    with pytest.raises(ManagedDataDirectoryError, match="Not enough free disk space"):
        unpack_all()
    assert cases.counts() == before and fluid_events.packing_status() == "on"


def test_unpacking_names_a_damaged_chat_and_restores_the_others(disk, capsys):
    from app.maintenance.fluid_event_blocks import unpack_all

    cases.write(OLD)
    cases.write(cases.turn(1, "x", sdk="ses_orphan"), "ses_orphan")
    cases.pack()
    with base.get_db() as conn:
        conn.cursor().execute(f"UPDATE {store.BLOCKS} SET data = set_byte(data, 100, 0) || 'x' "
                              "WHERE session_id = %s AND first_seq = 1", (SDK,))
    with pytest.raises(DamagedBlockError):
        READERS["store.read"]()
    _, failed = unpack_all()
    assert failed == [SDK] and "is damaged" in capsys.readouterr().out
    assert cases.counts("ses_orphan")[1] == 0 and cases.counts()[1]


def test_turning_packing_off_waits_for_the_step_in_progress():
    cases.write(OLD)
    cases.open_gate()
    off = threading.Event()

    def turn_off():
        with base.get_db() as conn:
            store.gate.turn_off(conn.cursor())
        off.set()

    thread = threading.Thread(target=turn_off)
    with base.get_db() as conn:
        assert _move(conn.cursor())
        thread.start()
        assert not off.wait(0.5)
    thread.join(10)
    assert off.is_set()
    with base.get_db() as conn:
        assert _move(conn.cursor()) is None


# ─── What a user does with a packed chat ─────────────────────────────────────

def _add_nodes():
    with base.get_db() as conn:
        cases.add_nodes(conn.cursor())


def _log(sdk):
    with base.get_db() as conn:
        return store.read(conn.cursor(), sdk)


def test_a_fork_of_a_packed_chat_has_the_same_events():
    from app.core.provider.fluid_transcript import fork_fluid_session

    _add_nodes()
    cases.write(OLD)
    fluid_events.maintain_fluid_event_log(7)
    for node in ("answer-one", "answer-two"):
        fork_fluid_session(SDK, node, f"ses_plain_{node}")
    cases.pack()
    for node in ("answer-one", "answer-two"):
        fork_fluid_session(SDK, node, f"ses_packed_{node}")
        plain, packed = _log(f"ses_plain_{node}"), _log(f"ses_packed_{node}")
        assert plain and [{**row["event"], "session_id": ""} for row in packed] == [
            {**row["event"], "session_id": ""} for row in plain]
        assert cases.counts(f"ses_packed_{node}")[1] == 0


@pytest.mark.asyncio
async def test_a_packed_chat_is_resumed_continued_and_rewound():
    from fluid.events import Usage

    from app.core.provider.fluid_pg_store import PgFluidStore
    from app.core.provider.fluid_transcript import load_fluid_path, rewind_fluid_session

    _add_nodes()
    cases.write(OLD)
    cases.pack()
    before = _log(SDK)
    engine = PgFluidStore()
    after = await engine.last_event_seq(SDK)
    assert after == OLD[-1].seq
    await engine.append_event(SDK, Usage(session_id=SDK, seq=after + 1, input_tokens=5))
    assert _log(SDK)[:-1] == before and _log(SDK)[-1]["seq"] == after + 1

    assert rewind_fluid_session(SDK, "node-two", include_response=False).success
    assert [node["node_id"] for node in load_fluid_path(SDK)] != []
    assert _log(SDK)[:-1] == before
    assert len(_log(SDK)) == len(before) + 1


def test_a_packed_chat_moves_as_the_same_plain_rows():
    """The receiver may run a version without blocks: what is sent must be
    exactly what an unpacked chat sends."""
    from app.network import handoff

    _add_nodes()
    cases.write(OLD)
    fluid_events.maintain_fluid_event_log(7)
    session = {"id": CHAT, "sdk_session_id": SDK}
    plain = json.dumps(handoff._history(session), default=str)
    cases.pack()
    cases.write(NEW)
    assert cases.counts()[1]
    with base.get_db() as conn:
        conn.cursor().execute(f"DELETE FROM {store.ROWS} WHERE session_id = %s AND seq >= 40", (SDK,))
    packed = json.dumps(handoff._history(session), default=str)
    assert packed == plain

    sdk = handoff.install_history(CHAT, {"history": json.loads(packed), "sdk_session_id": SDK, "token": "t"}, "/tmp/x")
    assert sdk != SDK and cases.counts(sdk) == (len(_log(SDK)), 0)
    assert _log(sdk) == _log(SDK)


def test_a_discarded_move_takes_its_events_with_it():
    from app.network import handoff

    cases.write(OLD)
    history = json.loads(json.dumps(handoff._history({"id": CHAT, "sdk_session_id": SDK}), default=str))
    sdk = handoff.install_history(CHAT, {"history": history, "sdk_session_id": SDK, "token": "gone",
                                         "_prepare_history": True}, "/tmp/x")
    assert cases.counts(sdk)[0] == len(OLD)
    handoff._discard_history(CHAT, "gone")
    assert cases.counts(sdk) == (0, 0) and cases.counts()[0] == len(OLD)


def test_migrating_a_packed_chat_and_repeating_the_import(monkeypatch):
    from scripts import network_migrate

    cases.write(OLD)
    cases.pack()
    with base.get_db() as conn:
        conn.cursor().execute("UPDATE sessions SET instance_id = 'old-install' WHERE id = %s", (CHAT,))
    before = _log(SDK)
    bundle = json.loads(json.dumps(network_migrate.export_bundle("old-install")))
    assert len(bundle["tables"][network_migrate.EVENT_LOG]) == len(before)
    # Into the database that already has it, packed: nothing may appear twice.
    assert network_migrate.import_bundle(bundle)[network_migrate.EVENT_LOG] == 0
    assert _log(SDK) == before and cases.counts()[0] == 0
    with base.get_db() as conn:
        store.delete(conn.cursor(), [SDK])
    assert network_migrate.import_bundle(bundle)[network_migrate.EVENT_LOG] == len(before)
    assert _log(SDK) == before
