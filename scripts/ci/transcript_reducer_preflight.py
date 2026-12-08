"""Fail fast when the checked-in transcript reducer no longer matches its sources.

CI jobs run this before installing dependencies, so a canonical source edited
without `npm run transcript:build` fails in seconds with the rebuild command
instead of failing projection tests later as `ReducerUnavailable`. It reuses
the runtime check (app/core/transcript_views/bridge.py), which imports only the
standard library. The npm `transcript:check` still covers TypeScript parity.

    python -m scripts.ci.transcript_reducer_preflight
"""
from __future__ import annotations

import argparse
from pathlib import Path

from app.core.transcript_views.bridge import ReducerUnavailable, verified_manifest

REBUILD = "cd frontend && npm run transcript:build"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--directory", type=Path, default=None,
                        help="bundle folder (default: app/core/transcript_views)")
    args = parser.parse_args(argv)
    try:
        verified_manifest(args.directory)
    except ReducerUnavailable as error:
        print(f"::error::The checked-in transcript reducer is stale ({error.code}). "
              f"Run `{REBUILD}` and commit app/core/transcript_views/reducer.cjs "
              "and manifest.json.", flush=True)
        return 1
    print("Transcript reducer bundle and manifest match their canonical sources.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
