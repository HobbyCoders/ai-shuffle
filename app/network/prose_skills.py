"""Replicate user-level prose skill folders (``<name>/SKILL.md`` plus small text files).

Source of truth is :func:`app.core.fluid_memory.prose_skills_root`
(``~/.fluid/skills``), the directory fluid's skill discovery reads. Each folder
travels as one ``prose_skill`` record in the memory collection, id
``prose-skill:<name>``; the folder is the unit of last-writer-wins.

Only regular UTF-8 text files with safe names, at most ``MAX_DEPTH`` folders
deep, are synced. Binary or oversized extras are left out of the record and are
never touched on any worker. A folder whose SKILL.md or totals exceed the limits
is held: not published and not deleted, so a local edit past a limit cannot
erase the skill elsewhere.

Each refresh writes what it held or left out to a small status file
(``<data_dir>/fluid/prose_skills_status.json``): which limit a held folder
broke, the measured size or count against it, since when, and the extras
skipped for size or encoding. :func:`status` serves it to the network status
API so Settings can say why a skill is not syncing. Compiled Python
(``__pycache__``, ``.pyc``) never syncs and is never reported.

A local manifest (``<data_dir>/fluid/prose_skills_sync.json``) remembers each
folder's state at its last publish or apply. It is what separates a local edit
from a remote change that has reached the database but not the disk yet:

- refresh publishes a folder only when the disk differs from the manifest, and
  tombstones only names the manifest knew, so a peer's record that is not yet
  materialized here is never deleted or reverted;
- apply skips a folder whose disk differs from the manifest (an unpublished
  local edit), which the next refresh publishes, and deletes only files the
  manifest or the current sync set lists.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

log = logging.getLogger(__name__)

PREFIX = "prose-skill:"
KIND = "prose_skill"
SCHEMA = 1
MAX_FILE_BYTES = 65536
MAX_TOTAL_BYTES = 256 * 1024
MAX_FILES = 32
MAX_DEPTH = 3  # SKILL.md is depth 1; references/sub/x.md is depth 3
SKILL_FILE = "SKILL.md"
_SKIP_NAMES = frozenset({"__pycache__"})
# Compiled Python can never sync (not text); leaving it out is not news.
_COMPILED_SUFFIXES = (".pyc", ".pyo")
# Skipped extras listed per folder in the status file; the rest are counted.
MAX_REPORTED_SKIPS = 20

# Refresh and apply both read-modify-write the manifest and the folders.
LOCK = threading.RLock()

# Held folder name -> the reason already logged, so each refresh does not warn again.
_held_logged: Dict[str, str] = {}

# Limit names in Held.problems and the status file.
LIMIT_FOLDER_BYTES = "folder_bytes"
LIMIT_FILES = "files"
LIMIT_SKILL_FILE_BYTES = "skill_file_bytes"
LIMIT_SKILL_FILE_ENCODING = "skill_file_encoding"
LIMIT_UNREADABLE = "unreadable"


@dataclass(frozen=True)
class Snapshot:
    content: str
    digest: str
    files: Tuple[str, ...]
    # Extras left out: {"path", "reason": "size" | "encoding", "bytes"}.
    skipped: Tuple[Dict[str, Any], ...] = ()


def _kib(size: int) -> str:
    """``size`` in KiB, rounded up to a tenth so a size just past a limit never reads as equal."""
    tenths = -(-size * 10 // 1024)
    return f"{tenths / 10:.1f}".rstrip("0").rstrip(".") + " KiB"


def describe(problem: Mapping[str, Any]) -> str:
    """One held-folder problem in plain words, for the log line."""
    limit, measured, cap = problem.get("limit"), problem.get("measured"), problem.get("max")
    if limit == LIMIT_FOLDER_BYTES:
        return f"the folder is {_kib(measured)} of text and the limit is {_kib(cap)}"
    if limit == LIMIT_FILES:
        return f"the folder has {measured} text files and the limit is {cap}"
    if limit == LIMIT_SKILL_FILE_BYTES:
        return f"{SKILL_FILE} is {_kib(measured)} and the limit per file is {_kib(cap)}"
    if limit == LIMIT_SKILL_FILE_ENCODING:
        return f"{SKILL_FILE} is not UTF-8 text"
    return "the folder could not be read"


class Held(Exception):
    """The folder is a skill but exceeds a limit; leave every copy alone."""

    def __init__(self, problems: List[Dict[str, Any]], skipped: Tuple[Dict[str, Any], ...] = ()):
        self.problems = problems
        self.skipped = skipped
        super().__init__("; ".join(describe(p) for p in problems))


def _name_ok(name: str) -> bool:
    from app.network.memory_records import _SKILL_NAME
    return isinstance(name, str) and bool(_SKILL_NAME.fullmatch(name)) and name not in _SKIP_NAMES


def _path_ok(rel: str) -> bool:
    parts = rel.split("/") if isinstance(rel, str) else []
    return 0 < len(parts) <= MAX_DEPTH and all(_name_ok(p) for p in parts)


def root() -> Path:
    from app.core.fluid_memory import prose_skills_root
    return prose_skills_root()


def _hash(content: str) -> str:
    return hashlib.sha256(content.encode()).hexdigest()


def _is_link(path: str) -> bool:
    return os.path.islink(path) or bool(getattr(os.path, "isjunction", lambda _p: False)(path))


def encode(files: Mapping[str, str]) -> str:
    return json.dumps({"schema": SCHEMA, "files": dict(files)}, sort_keys=True,
                      ensure_ascii=False, separators=(",", ":"))


def decode(content: str) -> Optional[Dict[str, str]]:
    """The record's files, or None when it breaks any limit a sender enforces."""
    try:
        doc = json.loads(content or "")
    except ValueError:
        return None
    files = doc.get("files") if isinstance(doc, dict) and doc.get("schema") == SCHEMA else None
    if not isinstance(files, dict) or SKILL_FILE not in files or len(files) > MAX_FILES:
        return None
    total = 0
    for rel, text in files.items():
        if not _path_ok(rel) or not isinstance(text, str):
            return None
        size = len(text.encode())
        total += size
        if size > MAX_FILE_BYTES or total > MAX_TOTAL_BYTES:
            return None
    return files


def _has_files(directory: str) -> bool:
    """Whether a folder below the depth limit holds anything that could have synced."""
    try:
        with os.scandir(directory) as it:
            for entry in it:
                if not _name_ok(entry.name) or _is_link(entry.path):
                    continue
                if entry.is_file(follow_symlinks=False):
                    if not entry.name.endswith(_COMPILED_SUFFIXES):
                        return True
                elif entry.is_dir(follow_symlinks=False) and _has_files(entry.path):
                    return True
    except OSError:
        pass
    return False


def snapshot(skill_dir: Path) -> Optional[Snapshot]:
    """The folder's synced files; None when it is not a skill. Raises Held."""
    if _is_link(str(skill_dir)) or not skill_dir.is_dir():
        return None
    entries = []
    too_deep: List[Dict[str, Any]] = []

    def walk(directory: str, prefix: str, depth: int) -> None:
        with os.scandir(directory) as it:
            for entry in sorted(it, key=lambda e: e.name):
                if not _name_ok(entry.name) or _is_link(entry.path):
                    continue
                rel = prefix + entry.name
                if entry.is_dir(follow_symlinks=False):
                    if depth < MAX_DEPTH:
                        walk(entry.path, rel + "/", depth + 1)
                    elif _has_files(entry.path):
                        too_deep.append({"path": rel + "/", "reason": "depth", "bytes": 0})
                elif entry.is_file(follow_symlinks=False):
                    entries.append((rel, entry))

    walk(str(skill_dir), "", 1)
    if not any(rel == SKILL_FILE for rel, _ in entries):
        return None
    files: Dict[str, str] = {}
    skipped: List[Dict[str, Any]] = list(too_deep)
    problems: List[Dict[str, Any]] = []
    total = 0
    for rel, entry in entries:
        size = entry.stat(follow_symlinks=False).st_size
        oversized = size > MAX_FILE_BYTES
        try:
            text = None if oversized else Path(entry.path).read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            text = None
        if text is None:
            if rel == SKILL_FILE:
                problems.append({"limit": LIMIT_SKILL_FILE_BYTES, "measured": size, "max": MAX_FILE_BYTES}
                                if oversized else {"limit": LIMIT_SKILL_FILE_ENCODING})
            elif not rel.endswith(_COMPILED_SUFFIXES):
                skipped.append({"path": rel, "reason": "size" if oversized else "encoding", "bytes": size})
            continue  # binary or large extras stay local
        total += len(text.encode())
        files[rel] = text
    if not problems:
        # A bad SKILL.md holds the folder whatever the totals are.
        if len(files) > MAX_FILES:
            problems.append({"limit": LIMIT_FILES, "measured": len(files), "max": MAX_FILES})
        if total > MAX_TOTAL_BYTES:
            problems.append({"limit": LIMIT_FOLDER_BYTES, "measured": total, "max": MAX_TOTAL_BYTES})
    if problems:
        raise Held(problems, tuple(skipped))
    content = encode(files)
    return Snapshot(content, _hash(content), tuple(sorted(files)), tuple(skipped))


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------

def _manifest_path() -> Path:
    from app.core.config import settings
    return settings.effective_data_dir / "fluid" / "prose_skills_sync.json"


def load_manifest() -> Dict[str, Dict[str, Any]]:
    try:
        doc = json.loads(_manifest_path().read_text(encoding="utf-8"))
        skills = doc.get("skills") if doc.get("schema") == SCHEMA else None
        return {k: v for k, v in (skills or {}).items()
                if _name_ok(k) and isinstance(v, dict) and isinstance(v.get("hash"), str)}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, AttributeError):
        log.warning("Prose skill sync manifest unreadable; starting over")
        return {}


def save_manifest(manifest: Mapping[str, Mapping[str, Any]]) -> None:
    from fluid.codemode.skills import atomic_write_text
    path = _manifest_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps({"schema": SCHEMA, "skills": dict(manifest)}, sort_keys=True))


# ---------------------------------------------------------------------------
# Publish side
# ---------------------------------------------------------------------------

def _status_path() -> Path:
    from app.core.config import settings
    return settings.effective_data_dir / "fluid" / "prose_skills_status.json"


def _load_status() -> Dict[str, Dict[str, Any]]:
    try:
        doc = json.loads(_status_path().read_text(encoding="utf-8"))
        skills = doc.get("skills") if doc.get("schema") == SCHEMA else None
        return {k: v for k, v in (skills or {}).items() if _name_ok(k) and isinstance(v, dict)}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, AttributeError):
        return {}


def _save_status(report: Mapping[str, Mapping[str, Any]]) -> None:
    """Write the report only when it changed, so a quiet refresh writes nothing."""
    if _load_status() == report:
        return
    from fluid.codemode.skills import atomic_write_text
    path = _status_path()
    try:
        if not report and not path.exists():
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, json.dumps({"schema": SCHEMA, "skills": dict(report)}, sort_keys=True))
    except OSError:
        log.warning("Prose skill sync status not saved", exc_info=True)


def _entry(previous: Optional[Mapping[str, Any]], problems: Optional[List[Dict[str, Any]]],
           skipped: Tuple[Dict[str, Any], ...]) -> Optional[Dict[str, Any]]:
    """One folder's status row, or None when it syncs whole."""
    if not problems and not skipped:
        return None
    entry: Dict[str, Any] = {"skipped": list(skipped[:MAX_REPORTED_SKIPS]), "skipped_total": len(skipped)}
    if problems:
        was = (previous or {}).get("held")
        since = was.get("since") if isinstance(was, dict) and isinstance(was.get("since"), str) else None
        entry["held"] = {"problems": problems,
                         "since": since or datetime.now(timezone.utc).isoformat(timespec="seconds")}
    else:
        entry["held"] = None
    return entry


def status() -> Dict[str, Any]:
    """Skills this worker is not syncing whole, for the network status API.

    ``held`` lists folders past a limit (other workers keep the last version
    this worker published, if any); ``skipped`` lists extras left out of an
    otherwise synced folder. Both reflect the last refresh.
    """
    limits = {"file_bytes": MAX_FILE_BYTES, "folder_bytes": MAX_TOTAL_BYTES,
              "files": MAX_FILES, "depth": MAX_DEPTH}
    with LOCK:
        report = _load_status()
    skills = [{"name": name, "held": entry.get("held"), "skipped": entry.get("skipped") or [],
               "skipped_total": entry.get("skipped_total") or 0}
              for name, entry in sorted(report.items())]
    return {"limits": limits, "skills": skills}


def _held_reason(problems) -> str:
    return "held: " + ",".join(str(p.get("limit")) for p in problems)


def _note_held(name: str, reason: str, previous: Optional[Mapping[str, Any]] = None) -> bool:
    """Record why ``name`` is held; True only when that reason is new for it.

    ``previous`` is the folder's row in the saved status file: a folder an
    earlier process already reported held for the same limits is not news
    after a restart (the Devices page shows it either way).
    """
    with LOCK:
        if _held_logged.get(name) == reason:
            return False
        was = (previous or {}).get("held")
        problems = was.get("problems") if isinstance(was, dict) else None
        known = name not in _held_logged and isinstance(problems, list) and all(
            isinstance(p, dict) for p in problems) and _held_reason(problems) == reason
        _held_logged[name] = reason
        return not known


def stage_publish(cur, known: Mapping[str, Mapping[str, Any]], manifest: Dict[str, Dict[str, Any]]) -> bool:
    """Write changed folders as rows on ``cur``; update ``manifest`` in place.

    Returns whether the manifest changed. The caller saves it only after the
    transaction commits, so a failed commit is retried from the disk next time.
    """
    base = root()
    if not base.is_dir():
        with LOCK:
            _save_status({})
        return False  # a missing root is not a mass deletion
    present, held = {}, set()
    try:
        children = sorted(base.iterdir())
    except OSError:
        log.warning("Prose skills root unreadable", exc_info=True)
        return False
    with LOCK:
        previous = _load_status()
    report: Dict[str, Dict[str, Any]] = {}
    for child in children:
        if not _name_ok(child.name):
            continue
        problems, skipped = None, ()
        try:
            snap = snapshot(child)
        except Held as exc:
            held.add(child.name)
            problems, skipped = exc.problems, exc.skipped
            # Dedupe on which limits, not the sizes, so each edit does not warn again.
            if _note_held(child.name, _held_reason(problems), previous.get(child.name)):
                log.warning("Prose skill %s not synced: %s. %s", child.name, exc,
                            "Neither edits nor a deletion are sent to other workers until it fits"
                            if child.name in manifest else "It has not synced to other workers yet")
            snap = None
        except OSError as exc:
            held.add(child.name)
            problems = [{"limit": LIMIT_UNREADABLE}]
            if _note_held(child.name, f"unreadable: {exc}"):
                log.warning("Prose skill %s unreadable", child.name, exc_info=True)
            snap = None
        if snap is not None:
            present[child.name] = snap
            skipped = snap.skipped
        entry = _entry(previous.get(child.name), problems, skipped)
        if entry is not None:
            if entry["held"] is not None:
                entry["held"]["synced_before"] = child.name in manifest
            report[child.name] = entry
    with LOCK:
        _save_status(report)
        for name in [n for n in _held_logged if n not in held]:
            del _held_logged[name]
            if name in present:
                log.info("Prose skill %s now synced", name)
    changed = False
    for name, snap in present.items():
        rid = PREFIX + name
        row = known.get(rid)
        synced = manifest.get(name, {}).get("hash") == snap.digest
        if synced and row is not None:
            continue  # no local edit; the row may hold a newer peer version not applied yet
        if row is None or row.get("content_hash") != snap.digest or row.get("deleted"):
            _upsert(cur, rid, snap.content, snap.digest)
        manifest[name] = {"hash": snap.digest, "files": list(snap.files)}
        changed = True
    for name in [n for n in manifest if n not in present and n not in held]:
        row = known.get(PREFIX + name)
        if row is not None and not row.get("deleted"):
            cur.execute("UPDATE network_memory_records SET deleted=TRUE, updated_at=NOW() WHERE id=%s",
                        (PREFIX + name,))
        manifest.pop(name)
        changed = True
    return changed


def _upsert(cur, rid: str, content: str, digest: str) -> None:
    cur.execute(
        "INSERT INTO network_memory_records (id, kind, scope, content, content_hash, deleted) "
        "VALUES (%s, %s, 'global', %s, %s, FALSE) ON CONFLICT (id) DO UPDATE SET "
        "kind=EXCLUDED.kind, scope=EXCLUDED.scope, content=EXCLUDED.content, "
        "content_hash=EXCLUDED.content_hash, deleted=FALSE, updated_at=NOW()",
        (rid, KIND, content, digest),
    )


# ---------------------------------------------------------------------------
# Apply side
# ---------------------------------------------------------------------------

def _atomic_write_bytes(path: Path, data: bytes) -> None:
    # Bytes, not text: a newline translation would change the hash and make
    # the receiver republish what it was sent.
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with tmp.open("wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def _safe_target(skill_dir: Path, rel: str) -> Path:
    """``skill_dir/rel`` with no link anywhere between the root and the file."""
    path = skill_dir
    for part in rel.split("/"):
        if _is_link(str(path)):
            raise OSError(f"Refusing to write through a link: {path}")
        path = path / part
    if _is_link(str(path)):
        raise OSError(f"Refusing to replace a link: {path}")
    return path


def _remove(skill_dir: Path, rels) -> None:
    """Delete synced files, then any folder between them and ``skill_dir`` left empty."""
    folders = set()
    for rel in rels:
        if not _path_ok(rel):
            continue
        target = _safe_target(skill_dir, rel)
        if target.is_file():
            target.unlink()
        folders.update(target.parents[:len(rel.split("/"))])  # up to and including skill_dir
    for folder in sorted(folders, key=lambda p: len(p.parts), reverse=True):
        try:
            folder.rmdir()
        except OSError:
            pass  # not empty: holds local-only files


def apply_record(record: Mapping[str, Any], manifest: Dict[str, Dict[str, Any]]) -> bool:
    """Materialize one record; returns whether it was applied. Raises OSError."""
    name = str(record["id"]).removeprefix(PREFIX)
    if not _name_ok(name):
        return False
    base = root()
    skill_dir = base / name
    if _is_link(str(skill_dir)):
        log.warning("Prose skill %s is a link; not replaced", name)
        return False
    try:
        current = snapshot(skill_dir)
    except Held:
        return False  # local copy past a limit: never clobber it
    known = manifest.get(name)
    if current is not None and current.digest != record.get("content_hash") \
            and (known is None or known.get("hash") != current.digest):
        return False  # unpublished local edit; the next refresh publishes it and LWW decides
    owned: set = set(known.get("files", ())) if known else set()
    if current is not None:
        owned |= set(current.files)
    if record.get("deleted"):
        _remove(skill_dir, owned)
        manifest.pop(name, None)
        return True
    files = decode(record.get("content") or "")
    if files is None:
        log.warning("Prose skill record %s rejected: outside the sync limits", name)
        return False
    if current is not None and current.digest == record.get("content_hash"):
        manifest[name] = {"hash": current.digest, "files": list(current.files)}
        return True
    skill_dir.mkdir(parents=True, exist_ok=True)
    for rel in sorted(files):
        target = _safe_target(skill_dir, rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        data = files[rel].encode()
        if target.is_file() and target.read_bytes() == data:
            continue
        _atomic_write_bytes(target, data)
    _remove(skill_dir, owned - set(files))
    after = snapshot(skill_dir)
    if after is not None:
        manifest[name] = {"hash": after.digest, "files": list(after.files)}
    return True
