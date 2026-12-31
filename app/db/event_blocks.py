"""Compressed blocks for the old part of an append-only log.

What packing needs whatever the log holds:

* the block format (:func:`encode`, :func:`decode`), with a checksum, and an
  :func:`encode` that is checked before anything is deleted (:func:`verified`);
* how much goes into one block (:data:`BLOCK_BYTES`, :data:`MIN_BLOCK_BYTES`);
* the steps of a packing pass and their pace (:func:`pack_log`, :class:`Pace`);
* the durable permission to pack at all (:class:`PackingGate`);
* the disk check before unpacking (:func:`require_free_space`).

Tables, SQL, filters and the shape of a row belong to the module that owns the
log: ``app.db.fluid_event_store`` for the fluid event log and
``app.db.session_event_store`` for the chat display log.

A row is ``(seq, label, text)``: its position in the log, the name reads filter
on (an event class; None when the row has none) and its exact text. The text is
opaque here and comes back byte for byte.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import json
import logging
import lzma
import shutil
import threading
import time
import uuid
from typing import Any, Callable, Collection, Iterator, NamedTuple, Optional, Sequence

logger = logging.getLogger(__name__)

# Uncompressed text per block. Larger blocks shrink a little better, but every
# read of one row decodes its whole block.
BLOCK_BYTES = 1024 * 1024
# A remainder smaller than this stays as rows: a tiny block saves almost nothing,
# and a chat continued now and then would collect many of them.
MIN_BLOCK_BYTES = 64 * 1024

CODEC = "lzma"
# The dictionary never needs to exceed a block. The default for this preset is
# 8 MiB, which costs about 90 MB of memory per compression for no gain here.
_FILTERS = [{"id": lzma.FILTER_LZMA2, "preset": 6, "dict_size": 2 * BLOCK_BYTES}]


class DamagedBlockError(RuntimeError):
    """A packed block cannot be read back exactly. Never answered with part of a history."""


class ChatInUse(RuntimeError):
    """The chat came back into use during a step; nothing was moved."""


class PackMismatch(RuntimeError):
    """What was packed is not what the table held; nothing was moved."""


class Row(NamedTuple):
    seq: int
    label: Optional[str]
    text: str


@dataclass(frozen=True)
class Block:
    first_seq: int
    last_seq: int
    row_count: int
    #: The labels in the block as ``|A|B|``, so SQL can rule a block out with
    #: ``LIKE '%|A|%'``.
    labels: str
    raw_bytes: int
    codec: str
    checksum: str
    data: bytes


def _checksum(codec: str, first_seq: int, last_seq: int, row_count: int, labels: str, data: bytes,
              beside: bytes = b"") -> str:
    # The columns beside the data are covered too: a block filed under the
    # wrong range or the wrong labels must not decode.
    digest = hashlib.sha256(json.dumps([codec, first_seq, last_seq, row_count, labels]).encode())
    digest.update(data)
    digest.update(beside)
    return digest.hexdigest()


def encode(rows: Sequence[Row], beside: bytes = b"") -> Block:
    """One block of ``rows``, which must be in ascending seq order. ``beside`` is
    what the log's module stores next to the block and the checksum also covers."""
    if not rows:
        raise ValueError("a block needs at least one row")
    seqs = [row.seq for row in rows]
    if any(later <= earlier for earlier, later in zip(seqs, seqs[1:])):
        raise ValueError("block rows must be in ascending seq order")
    texts = [row.text.encode("utf-8") for row in rows]
    names = sorted({row.label for row in rows if row.label is not None})
    index = {name: i for i, name in enumerate(names)}
    header = json.dumps({
        # Steps, not positions: they repeat, so they compress to almost nothing.
        "steps": [0] + [later - earlier for earlier, later in zip(seqs, seqs[1:])],
        "sizes": [len(text) for text in texts],
        "names": names,
        "labels": [-1 if row.label is None else index[row.label] for row in rows],
    }, separators=(",", ":")).encode("utf-8")
    data = lzma.compress(b"\n".join((header, b"".join(texts))), format=lzma.FORMAT_XZ, filters=_FILTERS)
    labels = "|" + "|".join(names) + "|"
    return Block(first_seq=seqs[0], last_seq=seqs[-1], row_count=len(rows), labels=labels,
                 raw_bytes=sum(map(len, texts)), codec=CODEC,
                 checksum=_checksum(CODEC, seqs[0], seqs[-1], len(rows), labels, data, beside), data=data)


class DecodedBlock:
    """The rows of one block; each text is cut out only when it is asked for."""

    def __init__(self, seqs: list[int], labels: list[Optional[str]], starts: list[int], body: bytes) -> None:
        self.seqs = seqs
        self.labels = labels
        self._starts = starts
        self._body = body

    @property
    def size(self) -> int:
        return len(self._body)

    def rows(self, *, after: Optional[int] = None, through: Optional[int] = None,
             labels: Optional[Collection[str]] = None) -> Iterator[Row]:
        for i, (seq, label) in enumerate(zip(self.seqs, self.labels)):
            if (after is not None and seq <= after) or (labels is not None and label not in labels):
                continue
            if through is not None and seq > through:
                return
            yield Row(seq, label, self._body[self._starts[i]:self._starts[i + 1]].decode("utf-8"))


# Opening a chat reads the same blocks several times (one query per kind of
# answer, one page after another), and decompression is most of the cost.
_CACHE_BYTES = 16 * 1024 * 1024
_cache: OrderedDict[str, DecodedBlock] = OrderedDict()
_cache_lock = threading.Lock()


def decode(*, codec: str, checksum: str, first_seq: int, last_seq: int, row_count: int,
           labels: str, data: Any, where: str, beside: bytes = b"") -> DecodedBlock:
    """The block's rows, or :class:`DamagedBlockError` naming ``where``."""
    raw = bytes(data)
    if codec != CODEC:
        raise DamagedBlockError(f"{where} uses the unknown codec {codec!r}; a newer version may have written it")
    # Checked against the bytes just read, so a cached block never hides damage.
    if _checksum(codec, first_seq, last_seq, row_count, labels, raw, beside) != checksum:
        raise DamagedBlockError(f"{where} is damaged: its checksum does not match")
    with _cache_lock:
        held = _cache.get(checksum)
        if held is not None:
            _cache.move_to_end(checksum)
            return held
    try:
        block = _parse(lzma.decompress(raw, format=lzma.FORMAT_XZ))
    except (lzma.LZMAError, ValueError, KeyError, IndexError, TypeError) as exc:
        raise DamagedBlockError(f"{where} is damaged: {type(exc).__name__}: {exc}") from exc
    if (len(block.seqs), block.seqs[0] + first_seq, block.seqs[-1] + first_seq) != (row_count, first_seq, last_seq):
        raise DamagedBlockError(f"{where} is damaged: its rows do not match its range")
    block.seqs = [first_seq + step for step in block.seqs]
    with _cache_lock:
        _cache[checksum] = block
        total = sum(kept.size for kept in _cache.values())
        while total > _CACHE_BYTES and len(_cache) > 1:
            total -= _cache.popitem(last=False)[1].size
    return block


def verified(rows: Sequence[Row], where: str, beside: bytes = b"") -> Block:
    """:func:`encode`, read back and compared with ``rows``.

    Compressing a block takes a good part of a second, so call this with no
    database connection held.
    """
    block = encode(rows, beside)
    decoded = decode(codec=block.codec, checksum=block.checksum, first_seq=block.first_seq, last_seq=block.last_seq,
                     row_count=block.row_count, labels=block.labels, data=block.data, where=where,
                     beside=beside)
    if list(decoded.rows()) != list(rows):
        raise PackMismatch(f"{where}: the block does not decode to its rows")
    return block


def _parse(raw: bytes) -> DecodedBlock:
    """The block's content, with seqs counted from its first row."""
    head, _, body = raw.partition(b"\n")
    header = json.loads(head)
    steps, sizes, names, labels = (header[key] for key in ("steps", "sizes", "names", "labels"))
    if not steps or not len(steps) == len(sizes) == len(labels) or min(steps[1:], default=1) < 1:
        raise ValueError("its index is inconsistent")
    starts, seqs, at, seq = [0], [], 0, 0
    for step, size in zip(steps, sizes):
        seq += step
        at += size
        seqs.append(seq)
        starts.append(at)
    if at != len(body):
        raise ValueError("its length does not match its index")
    return DecodedBlock(seqs, [None if i < 0 else names[i] for i in labels], starts, body)


class Pace:
    """Keeps one packing pass in the background: a rest after every step, and an
    end. What is left waits for the next pass."""

    #: Rest after a step, as a share of the time it took.
    REST = 1.0
    #: Longest time one pass spends packing, rests included. The rest of the
    #: maintenance (ANALYZE, VACUUM) runs after it.
    PASS_SECONDS = 30 * 60

    def __init__(self, stop: Optional[threading.Event] = None) -> None:
        self._stop = stop or threading.Event()
        self._end = time.monotonic() + self.PASS_SECONDS

    def over(self) -> bool:
        return self._stop.is_set() or time.monotonic() >= self._end

    def rest(self, step_seconds: float) -> None:
        self._stop.wait(step_seconds * self.REST)


@dataclass(frozen=True)
class Packed:
    """What one step moved into a block."""
    rows: int
    bytes_before: int
    bytes_after: int


def nothing_packed() -> dict[str, int]:
    """The counts of a pass, before its first chat."""
    return {"sessions": 0, "blocks": 0, "rows": 0, "bytes_before": 0, "bytes_after": 0, "failed": 0}


def log_packed(log: str, packed: dict[str, int]) -> None:
    if packed["blocks"] or packed["failed"]:
        logger.info("%s: packed %s rows of %s idle sessions into %s blocks, %.1f MB to %.1f MB%s",
                    log, packed["rows"], packed["sessions"], packed["blocks"], packed["bytes_before"] / 1e6,
                    packed["bytes_after"] / 1e6, f"; {packed['failed']} sessions failed" if packed["failed"] else "")


def pack_log(name: str, step: Callable[[], Optional[Packed]], pace: Pace, packed: dict[str, int]) -> bool:
    """Pack one chat's log, a block per ``step``, until little is left; adds to
    the pass's counts in ``packed``. True when the chat came back into use.

    ``step`` changes the database in one transaction and returns None when there
    is nothing to do. Every block stands on its own, so a process killed between
    two leaves a log that is partly packed and reads the same; the next pass
    goes on.
    """
    blocks, in_use = 0, False
    while not pace.over():
        started = time.monotonic()
        try:
            moved = step()
        except ChatInUse:
            logger.info("event_blocks: %s came back into use; not packed now", name)
            in_use = True
            break
        except Exception:
            packed["failed"] += 1
            logger.exception("event_blocks: packing %s failed and was rolled back; "
                             "its rows are unchanged, the next pass retries", name)
            break
        if moved is None:
            break
        blocks += 1
        packed["blocks"] += 1
        packed["rows"] += moved.rows
        packed["bytes_before"] += moved.bytes_before
        packed["bytes_after"] += moved.bytes_after
        pace.rest(time.monotonic() - started)
    if blocks:
        packed["sessions"] += 1
    return in_use


class PackingGate:
    """Whether this worker may pack a log yet, kept in ``system_settings``.

    An update whose first start fails starts the previous version again over
    the same database, and a version from before blocks would show a packed
    chat without its old events. So packing waits until versions that read
    blocks have run for :data:`HEALTHY_HOURS` hours here. Only running time
    counts, recorded by :meth:`tick` every :data:`RECORD_SECONDS`, so a worker
    that is on for a few hours a day gets there too: a version that crashed, or
    time under an older version, adds nothing.

    ``start`` in the record names the count it belongs to. :meth:`turn_on`
    begins a new one, possibly in another process, and a running worker then
    adds nothing for the time before it noticed.

    ``key`` must match a worker-local pattern in ``app/network/policy.py``
    (``migration:``), so one worker's record never opens another worker's gate.
    """

    HEALTHY_HOURS = 24
    RECORD_SECONDS = 10 * 60
    # A longer gap counts for nothing: the machine slept (time.monotonic() goes
    # on during sleep on Windows), or the process hung.
    MAX_GAP_SECONDS = 2 * RECORD_SECONDS

    def __init__(self, key: str) -> None:
        self.key = key
        self._seen: Optional[float] = None
        self._start: Optional[str] = None
        self._lock = threading.Lock()

    def _read(self, cur: Any, lock: str = "") -> dict[str, Any]:
        cur.execute(f"SELECT value FROM system_settings WHERE key = %s {lock}", (self.key,))
        row = cur.fetchone()
        return json.loads(row["value"]) if row else {}

    def _write(self, cur: Any, state: dict[str, Any]) -> None:
        from app.db.database import _set_marker

        _set_marker(cur, self.key, json.dumps(state))

    def due(self) -> bool:
        """Whether :meth:`tick` has anything to record yet. Needs no database."""
        return self._seen is None or time.monotonic() - self._seen >= self.RECORD_SECONDS

    def tick(self, cur: Any) -> None:
        """Add this process's running time since its previous call."""
        with self._lock:
            state = self._read(cur, "FOR UPDATE")
            if "start" not in state:
                state["start"] = uuid.uuid4().hex
            now = time.monotonic()
            # Read under the lock: nobody can begin a new count in between.
            credit = 0.0
            if self._seen is not None and state["start"] == self._start and now - self._seen <= self.MAX_GAP_SECONDS:
                credit = now - self._seen
            self._seen, self._start = now, state["start"]
            if not state.get("off") and state.get("healthy_seconds", 0) < self.HEALTHY_HOURS * 3600:
                self._write(cur, {**state, "healthy_seconds": round(state.get("healthy_seconds", 0) + credit)})

    def open(self, cur: Any) -> bool:
        """Whether a step may pack. Holds the record until the caller's
        transaction ends, so :meth:`turn_off` waits for a step in progress."""
        state = self._read(cur, "FOR SHARE")
        return not state.get("off") and state.get("healthy_seconds", 0) >= self.HEALTHY_HOURS * 3600

    def describe(self, cur: Any) -> str:
        state = self._read(cur)
        if state.get("off"):
            return "off"
        hours = state.get("healthy_seconds", 0) / 3600
        return "on" if hours >= self.HEALTHY_HOURS else f"waiting ({hours:.1f} of {self.HEALTHY_HOURS} healthy hours)"

    def turn_off(self, cur: Any) -> None:
        self._write(cur, {**self._read(cur, "FOR UPDATE"), "off": True})

    def turn_on(self, cur: Any) -> None:
        """Allow packing again, after another :data:`HEALTHY_HOURS` hours."""
        self._read(cur, "FOR UPDATE")
        self._write(cur, {"start": uuid.uuid4().hex})


def require_free_space(cur: Any, need: int, desktop_user_data: Any = None) -> None:
    """Raise unless the database's own disk can take ``need`` more bytes."""
    from app.core.config import settings
    from app.maintenance.session_recall_cache import ManagedDataDirectoryError, managed_data_directory

    data = managed_data_directory(cur, settings.effective_data_dir, desktop_user_data)
    try:
        free = shutil.disk_usage(data).free
    except OSError:
        raise ManagedDataDirectoryError("The free space of the database's disk cannot be measured.") from None
    if free < need:
        raise ManagedDataDirectoryError(
            f"Not enough free disk space: this needs {need / 1024 ** 3:.1f} GiB and "
            f"{free / 1024 ** 3:.1f} GiB is free. Nothing further was changed.")
