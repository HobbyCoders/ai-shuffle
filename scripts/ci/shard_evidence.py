"""Select the newest attempt of each downloaded shard, retaining untouched shards.

Download without merge-multiple: attempt-qualified artifact directories must stay
separate until selection. Validators still inspect every selected receipt/TAP.
"""
import argparse
import json
from pathlib import Path
import re
import shutil


def select_evidence(source: Path, destination: Path, prefix: str, count: int,
                    attempts_out: Path | None = None, require_attempts: Path | None = None) -> None:
    pattern = re.compile(re.escape(prefix) + r"-([1-9][0-9]*)-a([1-9][0-9]*)")
    selected = {}
    # A run that chose no shards downloads nothing: no directory at all is no evidence.
    for path in (source.iterdir() if count or source.exists() else ()):
        match = pattern.fullmatch(path.name)
        if not match or not path.is_dir():
            continue
        shard, attempt = map(int, match.groups())
        if shard not in range(1, count + 1):
            raise ValueError(f"unexpected shard: {path.name}")
        if shard not in selected or attempt > selected[shard][0]:
            selected[shard] = (attempt, path)
    missing = set(range(1, count + 1)) - selected.keys()
    if missing:
        raise ValueError(f"missing shard evidence: {sorted(missing)}")
    attempts = {str(shard): attempt for shard, (attempt, _) in sorted(selected.items())}
    # Evidence from two artifacts of one shard (its test map records and its
    # receipt) must come from the same attempt: an older attempt's records may be
    # partial, though the newer attempt's receipt is clean.
    if require_attempts is not None:
        expected = json.loads(require_attempts.read_text(encoding="utf-8"))
        if attempts != expected:
            raise ValueError(f"{prefix} attempts {attempts} differ from {require_attempts.name} {expected}")
    if attempts_out is not None:
        attempts_out.write_text(json.dumps(attempts, sort_keys=True), encoding="utf-8")
    # Never merge into a pre-existing directory containing stale receipts.
    destination.mkdir(parents=True, exist_ok=False)
    for shard, (attempt, path) in sorted(selected.items()):
        target = destination / f"{prefix}-{shard}"
        shutil.copytree(path, target)
        print(f"Selected {path.name} (attempt {attempt}) -> {target}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--prefix", required=True)
    parser.add_argument("--count", type=int, required=True)
    parser.add_argument("--attempts-out", type=Path, help="Write each shard's selected attempt here (JSON)")
    parser.add_argument("--require-attempts", type=Path,
                        help="Refuse unless each shard's selected attempt equals this --attempts-out file's")
    args = parser.parse_args()
    if args.count < 0:
        parser.error("--count must not be negative")
    select_evidence(args.source, args.destination, args.prefix, args.count,
                    args.attempts_out, args.require_attempts)


if __name__ == "__main__":
    main()
