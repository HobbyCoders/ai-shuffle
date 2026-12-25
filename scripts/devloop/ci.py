"""Run the UI journeys against a fresh dev instance, non-interactively (CI).

    python -m scripts.devloop.ci plan [--shards N] [--only NAMES] [--parts JSON]
    python -m scripts.devloop.ci matrix [--shards N]
    python -m scripts.devloop.ci journeys [--shard I/N] [--only NAMES] [--parts JSON] [--out DIR] [--build]
    python -m scripts.devloop.ci refresh-weights RUN_ID [RUN_ID ...] [--out PATH]

``journeys`` starts ``python -m scripts.devloop up --ci`` as its own child (so
the instance's parent lease is this process, not a CI shell step that
exits), waits until it is ready (its ``DEVLOOP_READY`` line, then
``python -m scripts.devloop status``), runs this shard's journeys, then
``python -m scripts.devloop down``. An unfiltered, single-shard run uses
``frontend/tests/journeys/run-all.mjs`` if present. With ``--only``, sharding
or retries, it runs the selected ``*.journey.mjs`` files individually, even
after a failure. Shards split
the journey files by measured hosted runtime, each file exactly once. Unknown
or changed case inventories use their current case count (``--list``) times the
measured per-case median, with conservative floors (not measurements). A stale
measurement is also a lower bound, scaled by its per-case cost when cases grow.

``matrix`` is the workflow's one selection step. A pull request runs the
journeys a map rule names for its changed files
(``frontend/tests/journeys/select.mjs --ci --named-only`` over the merge
commit's diff); a push to main runs the full ``--ci`` selection for what
changed since the last commit CI passed on; every other event, and a diff or
selection that cannot be read, runs them all. It prints ``only=`` (``*`` for
every journey, else the comma-separated names, empty for none) and
``shards=`` (the shard numbers that got a file) as step outputs; ``plan`` and
``journeys`` take that ``only`` value so each shard splits the same selection.
On a pull request it also prints ``parts=``: heavy files split into parts,
each with the exact case ids it runs (``{}`` otherwise); shards take it as
``--parts``.

Outputs under ``--out``: ``devloop.log`` (the instance's whole log),
``logs/<journey>.log``, and the runner's per-case text timelines (and contact
sheets) under ``journeys/``. With ``--retry-failures``, the whole shard runs
first, then up to three failed cases/crashed files retry once on that same
instance. Evidence is separated under ``attempt-1/`` and ``attempt-2/``;
``summary.json`` records both verdicts. Exact cases retry before whole files;
a whole file needs a measured estimate that fits the remaining retry time.
The retry shares a 180s budget and reserves teardown time inside the existing
25-minute CI step. Local runs do
not retry unless opted in. Failing timelines and visible pass-on-retry signals
go to the log and ``$GITHUB_STEP_SUMMARY``. Exit 1 if a failure remains or the
instance could not be used.
"""
from __future__ import annotations

import argparse
import io
import hashlib
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from statistics import median

ROOT = Path(__file__).resolve().parents[2]
FRONTEND = ROOT / "frontend"
JOURNEYS = FRONTEND / "tests" / "journeys"
RUN_ALL = "run-all.mjs"
WEIGHTS = Path(__file__).with_name("journey_weights.json")
# Every journey is about 1,480 hosted seconds (Dec 2026) and a shard pays about
# 120 seconds of fixed setup (dependencies, Chromium, the UI build, the
# instance). Eight shards keep a run of every journey near five minutes; a
# pull request starts only the shards its selection gives a file.
HOSTED_SHARDS = 8
EVERY_JOURNEY = "*"
SELECTOR = JOURNEYS / "select.mjs"
SUFFIX = ".journey.mjs"
JOURNEY_MAP = "frontend/tests/journeys/map.json"
# Clean shards across six CI runs on 2026-11-06 had 7–14s step overhead.
# Keep the existing setup, retry and teardown allowances. Planning also reserves
# the 120s error allowed by the independent hosted calibration: point estimates
# must not spend that uncertainty out of the full retry/teardown reserves.
SETUP_SECONDS = 30
CALIBRATION_ERROR_SECONDS = 120
READY_SECONDS = 420
JOURNEY_SECONDS = 1500
SUMMARY_CASE_CHARS = 12_000
SUMMARY_TOTAL_CHARS = 400_000
# A pull request's selection splits a heavy journey file into parts of about
# this many seconds while the parts still fit one per shard: a shard pays
# about two minutes of fixed setup, so a 2.5-minute part keeps each shard near
# four minutes. Only `matrix` on a pull_request event splits; main's runs keep
# whole files (refresh-weights measures those). A part is "name.journey.mjs#k/n":
# every n-th case id from the k-th, listed once by the matrix job, which hands
# each part its exact ids ("parts": entry -> ids). Shards run those ids with
# the runner's --case selection and never re-list or re-slice them.
PART_SECONDS = 150
# Matched only with fullmatch: no trailing newline or other alias of a part key.
PART = re.compile(r"(?P<name>[^#]+\.journey\.mjs)#(?P<index>[1-9][0-9]*)/(?P<parts>[1-9][0-9]*)")
# The phone app (mobile/, built into /mobile/): a journey whose own code, or a
# module it imports, reads this flag opens its phone- and fold-width cases
# there. The phone-app shards run exactly those cases with the flag, as their
# own jobs beside the desktop shards. They are split by case, not by file, into
# shards of about PHONE_SHARD_SECONDS (at most PHONE_MAX_SHARDS), so a pull
# request that runs them all still finishes about when its other checks do.
# Any change under mobile/ runs every one of them; otherwise they follow the
# desktop selection. PHONE_SHARD_SECONDS is in the plan's estimate units (each
# file's measured desktop seconds per case): every phone-width case is about
# 230 of those, and ran 304 hosted seconds on one shard (Dec 2026). A phone
# shard pays about 185 seconds of setup, most of it building both UIs, so 90
# gives every case three shards of about 100 real seconds each.
MOBILE_SHELL = "--mobile-shell"
READS_MOBILE_SHELL = "process.argv.includes('--mobile-shell')"
PHONE_VARIANTS = ("@phone-", "@fold-")
PHONE_UI = "mobile/"
PHONE_SHARD_SECONDS = 90
PHONE_MAX_SHARDS = 8
# A phone plan entry whose cases the plan could not list: its shard lists them.
LIST_WHEN_RUN: list[str] = []
# All of the plan's phone-app case listing (about 2s when healthy) shares this.
PHONE_LIST_SECONDS = 60


# ─── plan ──────────────────────────────────────────────────────────────────


def journey_files(directory: Path = JOURNEYS) -> list[Path]:
    return sorted(directory.glob("*.journey.mjs"))


def case_ids(path: Path, *flags: str, timeout: float = 60) -> list[str]:
    """Every case id the journey lists (given ``flags``), in run order; unreadable lists raise ValueError."""
    try:
        listed = subprocess.run(["node", str(path), "--list", "--only=", *flags], cwd=FRONTEND,
                                capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError(f"Cannot read case count for {path.name}: --list failed") from error
    lines = [line for line in listed.stdout.splitlines() if line.strip()]
    if listed.returncode != 0 or not lines or len(lines) != len(set(lines)):
        raise ValueError(f"Cannot read case count for {path.name}: --list did not return unique cases")
    return lines


def case_count(path: Path, *, strict: bool = False) -> int:
    """Count all listed cases; strict callers reject unreadable inventories."""
    try:
        return len(case_ids(path))
    except ValueError:
        if strict:
            raise
        return 1


def entry_file(entry: str) -> str:
    """The journey file a plan entry runs: the entry itself, or a part's file."""
    match = PART.fullmatch(entry)
    return match["name"] if match else entry


def parse_parts(value: str | None) -> dict[str, list[str]]:
    """A ``--parts`` value (JSON: part entry -> its exact case ids); empty for none."""
    if not value:
        return {}
    def unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
        if len({key for key, _ in pairs}) != len(pairs):
            raise ValueError("--parts repeats a part entry")
        return dict(pairs)

    data = json.loads(value, object_pairs_hook=unique)
    if not isinstance(data, dict) or any(
            PART.fullmatch(entry) is None or not isinstance(ids, list) or not ids
            or any(not isinstance(id, str) or not id for id in ids) for entry, ids in data.items()):
        raise ValueError("--parts must map name.journey.mjs#k/n entries to non-empty case id lists")
    return data


def check_parts(parts: dict[str, list[str]], files: list[str], directory: Path = JOURNEYS) -> None:
    """Fail closed unless each split file's parts are #1..#n and hold every listed case exactly once."""
    split: dict[str, dict[int, list[str]]] = defaultdict(dict)
    counts: dict[str, set[int]] = defaultdict(set)
    for entry, ids in parts.items():
        match = PART.fullmatch(entry)
        if match is None:
            raise ValueError(f"{entry!r}: not a name.journey.mjs#k/n part")
        name, index = match["name"], int(match["index"])
        if index in split[name]:
            raise ValueError(f"--parts for {name} repeat part {index}")
        split[name][index] = ids
        counts[name].add(int(match["parts"]))
        if int(match["parts"]) < 2:
            raise ValueError(f"{entry}: a part needs at least two parts")
    for name, numbered in split.items():
        total = counts[name]
        if name not in files or len(total) != 1 or sorted(numbered) != list(range(1, min(total) + 1)):
            raise ValueError(f"--parts for {name} are not parts 1..n of a selected file")
        union = [id for ids in numbered.values() for id in ids]
        listed = case_ids(directory / name)
        if len(union) != len(set(union)) or set(union) != set(listed):
            raise ValueError(f"--parts for {name} do not hold each of its {len(listed)} cases exactly once")


def apply_parts(weights: dict[str, float], parts: dict[str, list[str]]) -> dict[str, float]:
    """Replace each split file by its parts, each weighted by its share of the cases."""
    totals: dict[str, int] = defaultdict(int)
    for entry, ids in parts.items():
        totals[entry_file(entry)] += len(ids)
    entries = {name: seconds for name, seconds in weights.items() if name not in totals}
    for entry, ids in parts.items():
        entries[entry] = weights[entry_file(entry)] * len(ids) / totals[entry_file(entry)]
    return entries


def _expand(weights: dict[str, float], parts: dict[str, int], cases: dict[str, int]) -> dict[str, float]:
    entries: dict[str, float] = {}
    for name, count in parts.items():
        if count == 1:
            entries[name] = weights[name]
            continue
        for index in range(1, count + 1):
            share = len(range(index - 1, cases[name], count)) / cases[name]
            entries[f"{name}#{index}/{count}"] = weights[name] * share
    return entries


def _loads(entries: dict[str, float], shards: int) -> tuple[float, ...] | None:
    """The packed plan's shard loads, longest first; None when two parts of a file share a shard."""
    loads = []
    for bucket in partition(entries, shards):
        files = [entry_file(entry) for entry in bucket]
        if len(files) != len(set(files)):
            return None
        if bucket:
            loads.append(sum(entries[entry] for entry in bucket))
    return tuple(sorted(loads, reverse=True))


def split_heavy(weights: dict[str, float], shards: int, directory: Path = JOURNEYS) -> dict[str, list[str]]:
    """Each part's exact case ids (entry -> ids), splitting the heaviest file while that helps.

    A split is kept only when the shard loads, longest first, get smaller (two
    equally long files both get split). Parts of one file never share a shard:
    each part runs on its own fresh instance. Each split file is listed once,
    here; the parts it returns are what the shards run.
    """
    if not weights:
        return {}
    parts = dict.fromkeys(weights, 1)
    cases: dict[str, int] = {}
    listed: dict[str, list[str]] = {}
    longest = _loads(dict(weights), shards)
    while True:
        name = max(parts, key=lambda n: (weights[n] / parts[n], n))
        if weights[name] / parts[name] <= PART_SECONDS:
            break
        if name not in cases:
            listed[name] = case_ids(directory / name)
            cases[name] = len(listed[name])
        if parts[name] >= cases[name]:
            break
        trial = {**parts, name: parts[name] + 1}
        packed = _loads(_expand(weights, trial, cases), shards)
        if packed is None or longest is None or packed >= longest:
            break
        parts, longest = trial, packed
    return {f"{name}#{index}/{count}": listed[name][index - 1::count]
            for name, count in sorted(parts.items()) if count > 1 for index in range(1, count + 1)}


def _fit_partition_budget(buckets: list[list[str]], weights: dict[str, float],
                          families: dict[str, str]) -> list[list[str]]:
    from scripts.devloop import journey_retry as retry

    limit = retry.STEP_SECONDS - SETUP_SECONDS - retry.RETRY_SECONDS - retry.TEARDOWN_SECONDS - CALIBRATION_ERROR_SECONDS
    loads = [sum(weights[name] for name in bucket) for bucket in buckets]
    if max(loads) <= limit or sum(loads) > len(loads) * limit:
        return buckets

    # Greedy packing can miss a feasible layout. Try one swap per overloaded
    # shard, keeping both runners within budget and not adding family collisions.
    fitted = [bucket.copy() for bucket in buckets]
    for i in sorted(range(len(loads)), key=lambda i: (-loads[i], i)):
        if loads[i] <= limit:
            continue
        candidates = []
        for j, load in enumerate(loads):
            if j == i or load >= limit:
                continue
            for outgoing in fitted[i]:
                for incoming in fitted[j]:
                    delta = weights[outgoing] - weights[incoming]
                    peak = max(loads[i] - delta, load + delta)
                    if peak > limit:
                        continue
                    src, dst = families[outgoing], families[incoming]
                    if src != dst and (any(families[name] == dst for name in fitted[i])
                                       or any(families[name] == src for name in fitted[j])):
                        continue
                    candidates.append((peak, j, outgoing, incoming))
        if not candidates:
            return buckets
        _, j, outgoing, incoming = min(candidates)
        fitted[i].remove(outgoing)
        fitted[j].remove(incoming)
        fitted[i].append(incoming)
        fitted[j].append(outgoing)
        delta = weights[outgoing] - weights[incoming]
        loads[i] -= delta
        loads[j] += delta
    return fitted


def partition(weights: dict[str, float], shards: int) -> list[list[str]]:
    """Place each journey once, spreading numbered parts within the same time budget."""
    if shards < 1:
        raise ValueError("shards must be at least 1")
    ordered = sorted(weights, key=lambda n: (-weights[n], n))
    # x.journey.mjs, x-2.journey.mjs, x-3.journey.mjs share a family
    # even when a filtered run doesn't select the first part.
    family_of = {name: re.sub(r"-(?:[2-9]|[1-9][0-9]+)$", "", entry_file(name).removesuffix(SUFFIX))
                 for name in ordered}

    def allocate(limit: float | None = None) -> tuple[list[list[str]], float]:
        buckets: list[list[str]] = [[] for _ in range(shards)]
        loads = [0.0] * shards
        families: list[set[str]] = [set() for _ in range(shards)]
        for name in ordered:
            family = family_of[name]
            index = min(range(shards), key=lambda i: (
                limit is not None and loads[i] + weights[name] > limit,
                limit is not None and family in families[i],
                loads[i], i,
            ))
            buckets[index].append(name)
            loads[index] += weights[name]
            families[index].add(family)
        return buckets, max(loads)

    buckets, limit = allocate()
    spread, spread_max = allocate(limit)
    # Preferring independent runners must not spend any retry/teardown reserve.
    if spread_max <= limit:
        buckets = spread
    buckets = _fit_partition_budget(buckets, weights, family_of)
    union = [name for bucket in buckets for name in bucket]
    if sorted(union) != sorted(weights) or len(set(union)) != len(union):
        raise AssertionError("journey shards are not an exact partition")
    return [sorted(bucket) for bucket in buckets]


def parse_only(value: str | None, directory: Path = JOURNEYS) -> list[str] | None:
    """An ``only`` value as journey file names; None (or ``*``) is every journey."""
    if value is None or value.strip() == EVERY_JOURNEY:
        return None
    names = [name if name.endswith(SUFFIX) else name + SUFFIX
             for name in (part.strip() for part in value.split(",")) if name]
    known = {path.name for path in journey_files(directory)}
    unknown = sorted(set(names) - known)
    if unknown:
        raise ValueError(f"--only names no journey file under {directory}: {', '.join(unknown)}")
    return sorted(set(names))


def estimated_seconds(directory: Path = JOURNEYS, weights_path: Path = WEIGHTS,
                      only: list[str] | None = None) -> dict[str, float]:
    """Use matched hosted medians; stale/unknown inventories get conservative estimates."""
    files = journey_files(directory)
    if not files:
        raise SystemExit(f"No *.journey.mjs under {directory}: refusing to pass with no journeys")
    if only is not None:
        files = [path for path in files if path.name in set(only)]
    data = json.loads(weights_path.read_text(encoding="utf-8"))
    measured, per_case = data["seconds"], data["seconds_per_case"]
    for value in [per_case, *measured.values()]:
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or value <= 0):
            raise ValueError(f"{weights_path}: runtime weights must be positive finite seconds")
    inventory = data.get("case_counts", {})
    if (not isinstance(inventory, dict)
            or any(type(cases) is not int or cases <= 0 for cases in inventory.values())):
        raise ValueError(f"{weights_path}: inventory must contain positive integer case counts")
    weights = {}
    for path in files:
        name, cases = path.name, case_count(path, strict=True)
        recorded_cases = inventory.get(name)
        if name in measured and cases == recorded_cases:
            weights[name] = measured[name]
            continue
        fallback = cases * per_case
        if name in measured:
            # Never make a grown slow file cheaper by using the global median.
            # Nor assume removed cases were the expensive ones. Keep the old
            # evidence intact: this is an estimate until a matched green refresh.
            growth = max(1, cases / recorded_cases) if recorded_cases else 1
            fallback = max(fallback, measured[name] * growth)
            print(f"[ci] case-count fallback for {name} ({recorded_cases} -> {cases}): "
                  f"{fallback:.2f}s; historical measurement is stale", file=sys.stderr)
        weights[name] = fallback
    return weights


def shard_budget_seconds(runtime: float) -> float:
    """Full first pass, the existing setup allowance, retry phase and safe teardown."""
    from scripts.devloop import journey_retry as retry

    if runtime == 0:  # The workflow does not start an instance for empty shards.
        return 0
    return runtime + SETUP_SECONDS + retry.RETRY_SECONDS + retry.TEARDOWN_SECONDS


def planning_budget_seconds(runtime: float) -> float:
    """Keep the calibration's allowed error outside the full operational reserves."""
    return shard_budget_seconds(runtime) + (CALIBRATION_ERROR_SECONDS if runtime else 0)


def plan(shards: int, directory: Path = JOURNEYS, weights_path: Path = WEIGHTS,
         only: list[str] | None = None, parts: dict[str, list[str]] | None = None) -> list[list[str]]:
    """Split the journeys (``only`` these file names, when given) across the shards.

    ``parts`` (from split_heavy, a pull request's matrix only) replaces each
    split file by its parts; without it every file runs whole, as before.
    """
    if parts and only is None:
        raise ValueError("--parts needs an --only selection")
    # Two-argument call when unfiltered: tests replace estimated_seconds with that shape.
    weights = (estimated_seconds(directory, weights_path) if only is None
               else estimated_seconds(directory, weights_path, only))
    if parts:
        check_parts(parts, only, directory)
        weights = apply_parts(weights, parts)
    buckets = partition(weights, shards)
    from scripts.devloop import journey_retry as retry

    lines = ["### Estimated UI journey shard loads", "",
             f"Step estimate includes {SETUP_SECONDS}s setup/normal teardown. "
             f"Retry budget also reserves the full {retry.RETRY_SECONDS}s retry phase "
             f"and {retry.TEARDOWN_SECONDS}s teardown, plus {CALIBRATION_ERROR_SECONDS}s "
             "for the calibration's allowed estimate error. "
             "The step deadline stays 25 minutes.", "",
             "| Shard | Journeys | Journey minutes | Step minutes | With retry/reserves | Headroom seconds |",
             "| --- | --- | --- | --- | --- | --- |"]
    for index, bucket in enumerate(buckets, 1):
        runtime = sum(weights[name] for name in bucket)
        step = runtime + SETUP_SECONDS if bucket else 0
        budget = planning_budget_seconds(runtime)
        headroom = retry.STEP_SECONDS - budget
        # stdout is the plan's JSON API, consumed by the workflow's command substitution.
        print(f"[ci] planned shard {index}/{shards}: {step / 60:.1f} estimated step minutes "
              f"({len(bucket)} journeys, {budget / 60:.1f}m with retry/reserves, "
              f"{headroom:.0f}s headroom)", file=sys.stderr, flush=True)
        lines.append(f"| {index}/{shards} | {len(bucket)} | {runtime / 60:.1f} | {step / 60:.1f} | "
                     f"{budget / 60:.1f} | {headroom:.0f} |")
    _write_summary("\n".join(lines) + "\n")
    return buckets


# ─── which journeys a run needs ────────────────────────────────────────────


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True,
                          timeout=60, check=True).stdout


def files_since(base: str, root: Path = ROOT) -> list[str] | None:
    """Files that differ between ``base`` and HEAD (a rename lists both paths); None if unreadable."""
    try:
        listed = _git(root, "diff", "--name-only", "--no-renames", "-z", base, "HEAD")
    except (OSError, subprocess.SubprocessError):
        return None
    return sorted({name for name in listed.split("\0") if name})


def pull_request_files(root: Path = ROOT) -> list[str] | None:
    """Files a pull request changes, read from its merge commit; None if unreadable.

    ``pull_request`` runs check out GitHub's merge of the branch into its base:
    the first parent is the base, so that diff is exactly what merging adds.
    Needs the parents fetched (``fetch-depth: 2``).
    """
    try:
        if len(_git(root, "rev-list", "--parents", "-n", "1", "HEAD").split()) != 3:
            return None  # not a two-parent merge commit
    except (OSError, subprocess.SubprocessError):
        return None
    return files_since("HEAD^1", root)


def base_journey_map(root: Path = ROOT, base: str = "HEAD^1") -> str | None:
    """``base``'s map.json (by default the merge commit's first parent); None if unreadable."""
    try:
        text = _git(root, "show", f"{base}:{JOURNEY_MAP}")
        json.loads(text)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return text


def last_green_main(root: Path = ROOT) -> str | None:
    """The nearest ancestor of HEAD that CI passed on; None if unknown.

    Every journey held there: by running, or because that run narrowed the same
    way from an older green commit. Needs main's history fetched.
    """
    from scripts.ci import proven

    where = proven.environment()
    if where is None:
        return None
    try:
        head = _git(root, "rev-parse", "HEAD").strip()
        ancestors = [commit for commit in dict.fromkeys(proven.green_main_commits(*where))
                     if commit != head and subprocess.run(["git", "merge-base", "--is-ancestor", commit, "HEAD"],
                                                          cwd=root, capture_output=True, timeout=60).returncode == 0]
        # The one with the fewest commits after it: the list is in run order, not history order.
        return min(ancestors, key=lambda commit: int(_git(root, "rev-list", "--count", f"{commit}..HEAD")),
                   default=None)
    except Exception as error:  # noqa: BLE001 - not knowing means running every journey
        print(f"[ci] last green main commit unknown: {error}", file=sys.stderr)
    return None


def select_journeys(files: list[str], selector: Path = SELECTOR, directory: Path = JOURNEYS,
                    previous_map: str | None = None, named_only: bool = False) -> list[str] | None:
    """The journey files those changed files need; None for all, or when unsure.

    ``previous_map`` is the base's map.json text. With it an edited map selects
    what either map names for the other files; without it an edit runs them all.
    ``named_only`` keeps to the journeys a rule names (select.mjs --named-only).
    """
    with tempfile.TemporaryDirectory() as temporary:
        listing = Path(temporary) / "changed-files.txt"
        listing.write_text("\n".join(files) + "\n", encoding="utf-8")
        command = ["node", str(selector), "--ci", "--json", "--files-from", str(listing)]
        if named_only:
            command.append("--named-only")
        if previous_map is not None:
            previous = Path(temporary) / "base-map.json"
            previous.write_text(previous_map, encoding="utf-8")
            command += ["--previous-map", str(previous)]
        try:
            done = subprocess.run(command,
                                  cwd=ROOT, capture_output=True, text=True, timeout=120, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return None
    if done.returncode != 0:
        return None
    try:
        data = json.loads(done.stdout)
        if data["all"] is not False:
            return None
        return parse_only(",".join(data["journeys"]) if data["journeys"] else "", directory)
    except (ValueError, KeyError, TypeError):
        return None


def selection_for_event(event: str | None, root: Path = ROOT) -> tuple[list[str] | None, str]:
    """(journey files or None for all, why) for a workflow event (see event_selection)."""
    only, why, _ = event_selection(event, root)
    return only, why


def event_selection(event: str | None, root: Path = ROOT) -> tuple[list[str] | None, str, list[str] | None]:
    """(journey files or None for all, why, the changed files or None when not read) for a workflow event.

    A pull request runs the journeys a map rule names for the files its merge
    changes. A push to main runs what changed since the last commit CI passed
    on, with the `all` rules and the unmapped fallback: it is where every
    journey a change needs runs at least once, so main's run, not each push to
    a pull request, carries the wide selection. Both narrow only when the diff
    and the selection are readable; schedules, dispatches and other callers
    run all.
    """
    if event == "pull_request":
        base, files, what = "HEAD^1", pull_request_files(root), "the pull request's merge diff"
    elif event == "push":
        base = last_green_main(root)
        if base is None:
            return None, "every journey: no earlier commit that CI passed on was found", None
        files, what = files_since(base, root), f"the changes since {base[:12]}, which CI passed on"
    else:
        return None, f"every journey: a {event or 'local'} run is not narrowed", None
    if files is None:
        return None, f"every journey: {what} could not be read", None
    pull_request = event == "pull_request"
    only = select_journeys(files, previous_map=base_journey_map(root, base) if JOURNEY_MAP in files else None,
                           named_only=pull_request)
    if only is None:
        return None, f"every journey: {len(files)} changed files need the whole suite, or selection failed", files
    if pull_request:
        return only, (f"{len(only)} of the journeys are named for the {len(files)} files in {what}; "
                      "the run on main after the merge adds what the `all` rules and unmapped UI files select"), files
    return only, f"{len(only)} of the journeys cover the {len(files)} files in {what}", files


def phone_journeys(directory: Path = JOURNEYS) -> list[str]:
    """The journey files whose own code, or a module it imports, reads MOBILE_SHELL."""
    return sorted(name for name, modules in journey_modules(directory).items()
                  if any(READS_MOBILE_SHELL in (ROOT / module).read_text(encoding="utf-8") for module in modules))


def phone_selection(only: list[str] | None, files: list[str] | None, directory: Path = JOURNEYS) -> list[str]:
    """The journeys whose phone-app cases a run needs: every one when the run
    runs every journey, its changed files are unknown or one is under mobile/;
    else the selected journeys that have such cases."""
    every = phone_journeys(directory)
    if only is None or files is None or any(name.startswith(PHONE_UI) for name in files):
        return every
    return [name for name in every if name in set(only)]


def phone_case_ids(path: Path, timeout: float = 60) -> list[str]:
    """The cases a journey runs at phone and fold widths in the built phone app, in run order."""
    return [id for id in case_ids(path, MOBILE_SHELL, timeout=timeout)
            if any(variant in id for variant in PHONE_VARIANTS)]


def phone_plan(names: list[str], directory: Path = JOURNEYS,
               weights_path: Path = WEIGHTS) -> list[dict[str, list[str]]]:
    """Those journeys' phone-app cases in shards: per shard, journey file -> its exact case ids.

    A case is estimated at its file's measured seconds per case (the global
    per-case median for an unmeasured file). Cases keep their file and run
    order and are cut into equal-time runs, so a heavy file spans neighbouring
    shards and a shard holds each file once. A file whose cases cannot be
    listed here goes whole into one shard with no ids (LIST_WHEN_RUN): that
    shard lists its phone-width cases itself and fails if it still cannot.
    All the listing shares PHONE_LIST_SECONDS, so hung listings cannot hold
    up the plan (and the desktop shards) past it.
    """
    data = json.loads(weights_path.read_text(encoding="utf-8"))
    measured, per_case, counts = data["seconds"], data["seconds_per_case"], data.get("case_counts", {})
    cases = []
    deadline = time.monotonic() + PHONE_LIST_SECONDS
    for name in names:
        seconds = measured[name] / counts[name] if name in measured and counts.get(name) else per_case
        try:
            left = deadline - time.monotonic()
            if left < 1:
                raise TimeoutError(f"the {PHONE_LIST_SECONDS}s for listing phone-app cases ran out")
            ids = phone_case_ids(directory / name, timeout=left)
        except Exception as error:  # noqa: BLE001 - listing failed: run the whole file, never skip it
            print(f"[ci] could not list {name}'s phone-app cases ({error}); its shard lists them", file=sys.stderr)
            cases.append((name, None, measured.get(name, per_case * max(1, counts.get(name, 1)))))
            continue
        cases += [(name, id, seconds) for id in ids]
    total = sum(seconds for _, _, seconds in cases)
    if not cases:
        return []
    shards = min(PHONE_MAX_SHARDS, max(1, math.ceil(total / PHONE_SHARD_SECONDS)))
    buckets: list[dict[str, list[str]]] = [{} for _ in range(shards)]
    spent = 0.0
    for name, id, seconds in cases:
        # The shard whose time slot this case starts in.
        ids = buckets[min(shards - 1, int(spent * shards / total))].setdefault(name, [])
        if id is not None:
            ids.append(id)
        spent += seconds
    return [bucket for bucket in buckets if bucket]


def parse_phone(value: str | None, directory: Path = JOURNEYS) -> list[dict[str, list[str]]]:
    """A ``phone`` plan from ``matrix``; anything but a list of shards of known files'
    unique phone-width case ids (or LIST_WHEN_RUN) raises ValueError."""
    try:
        plan = json.loads(value or "[]")
    except ValueError as error:
        raise ValueError("--phone must be the JSON plan `matrix` printed") from error
    known = {path.name for path in journey_files(directory)}
    if not isinstance(plan, list) or not all(isinstance(shard, dict) and shard for shard in plan):
        raise ValueError("--phone must be a list of non-empty shards")
    for shard in plan:
        for name, ids in shard.items():
            if (name not in known or not isinstance(ids, list)
                    or not all(isinstance(id, str) and any(v in id for v in PHONE_VARIANTS) for id in ids)
                    or len(set(ids)) != len(ids)):
                raise ValueError(f"--phone names an unknown journey or a case that is not phone-width: {name}")
    return plan


def selection_key(only: list[str] | None, phone: list[str] | tuple = ()) -> str:
    """Names a selection in a pass record: which journeys (and phone-app journeys) a run proved."""
    if only is None:
        return "all"
    names = sorted(only) + [PHONE_UI + name for name in sorted(phone)]
    return hashlib.sha256("\n".join(names).encode()).hexdigest()[:16]


def already_proven(key: str, root: Path = ROOT) -> str | None:
    """On a push to main, what already passed this selection; None when it has to run.

    A pull request that passed the same selection on these exact files.
    """
    from scripts.ci import proven

    where = proven.environment()
    if where is None:
        return None
    try:
        tree = proven.head_tree(root)
        if any(proven.exists(proven.record_name("journeys", tree, name), *where, area="journeys", tree=tree)
               for name in dict.fromkeys((key, "all"))):
            return "a pull request already passed them on these exact files"
    except Exception as error:  # noqa: BLE001 - a failed lookup means running the journeys
        print(f"[ci] pass-record lookup failed: {error}", file=sys.stderr)
    return None


def matrix(shards: int) -> int:
    event = os.environ.get("GITHUB_EVENT_NAME")
    only, why, files = event_selection(event)
    phone = phone_selection(only, files)
    key = selection_key(only, phone)
    # Only a pull request's selection is split (PART_SECONDS); main keeps whole files.
    parts = (split_heavy(estimated_seconds(JOURNEYS, WEIGHTS, only), shards)
             if event == "pull_request" and only else {})
    buckets = plan(shards) if only is None else plan(shards, only=only, parts=parts)
    numbers = [index for index, bucket in enumerate(buckets, 1) if bucket]
    phone_buckets = phone_plan(phone)
    proven_by = already_proven(key) if numbers or phone_buckets else None
    if proven_by:
        numbers, phone_buckets, why = [], [], f"none: {proven_by} ({why})"
    phone_why = (f"{sum(len(ids) for bucket in phone_buckets for ids in bucket.values())} phone-width cases of "
                 f"{len({name for bucket in phone_buckets for name in bucket})} journeys in "
                 f"{len(phone_buckets)} shards") if phone_buckets else "none"
    print(f"[ci] UI journeys: {why}; phone app: {phone_why}", file=sys.stderr, flush=True)
    _write_summary(f"\n**UI journeys for this run:** {why}.\n\n**Phone app journeys:** {phone_why}.\n")
    # stdout is the step's output file: exactly these six lines.
    print(f"only={EVERY_JOURNEY if only is None else ','.join(name.removesuffix(SUFFIX) for name in only)}")
    print(f"shards={json.dumps(numbers, separators=(',', ':'))}")
    print(f"key={key}")
    print(f"parts={json.dumps(parts if numbers else {}, separators=(',', ':'))}")
    print(f"phone_shards={json.dumps(list(range(1, len(phone_buckets) + 1)), separators=(',', ':'))}")
    print(f"phone={json.dumps(phone_buckets, separators=(',', ':'))}")
    return 0


# ─── refresh hosted runtime measurements ────────────────────────────────────


def parse_journey_log(log: str) -> list[tuple[str, float, int]]:
    """One job's timestamped log -> (file, seconds, cases), excluding teardown.

    A journey's own completed footer closes its interval, including the last
    journey in a shard. Known bugs count as completed cases, as in the runner;
    missing/failed results must not become short weights.
    """
    samples = []
    pending = None
    for line in log.splitlines():
        stamp, _, message = line.partition(" ")
        start = re.fullmatch(r"\[ci\] running (\S+\.journey\.mjs)", message)
        if start:
            if pending is not None:
                raise ValueError(f"Incomplete journey log: {pending[0]}")
            pending = (start[1], datetime.fromisoformat(stamp))
        elif pending is not None:
            name, started = pending
            footer = re.fullmatch(re.escape(name.removesuffix(".journey.mjs"))
                                  + r": (\d+)/(\d+) passed(?:, (\d+) known bug)?; timelines in .+", message)
            if footer:
                seconds = (datetime.fromisoformat(stamp) - started).total_seconds()
                passed, cases = int(footer[1]), int(footer[2])
                known_bugs = int(footer[3] or 0)
                if passed + known_bugs != cases or cases == 0 or seconds <= 0:
                    raise ValueError(f"Not a completed passing journey: {name}")
                samples.append((name, seconds, cases))
                pending = None
    if pending is not None:
        raise ValueError(f"Incomplete journey log: {pending[0]}")
    return samples


RETRY_MARKER = re.compile(r"\[ci\] retrying \S+\.journey\.mjs:")
# What a hosted journey's runtime depends on. Documentation, unit-test
# implementations and selection metadata are ignored. Never exclude whole test
# directories: fake_claude/cli.py dynamically loads
# fluid/tests/fixtures/fake_claude_script.py, which imports fake_guard_ready.
# Runtime fixtures, helpers, dependencies and fake providers stay protected.
# The journeys workflow and this file count too: they set how journeys run
# (environment such as JOURNEY_SHEETS, runner flags and defaults), so a change
# to either makes every earlier sample stale. Only the weights file is exempt.
WORKLOAD_PATHS = ["app", "fluid", "frontend", "browser-mcp", "tools", "requirements*.txt",
                  "scripts/devloop", ".github/workflows/ci-frontend.yml",
                  ":(exclude)scripts/devloop/journey_weights.json",
                  ":(exclude,glob)**/README*", ":(exclude,glob)**/docs/**",
                  ":(exclude,glob)**/*.test.*", ":(exclude,glob)**/*.spec.*",
                  ":(exclude,glob)**/test_*.py", ":(exclude,glob)**/conftest.py",
                  ":(exclude)frontend/tests/journeys/map.json",
                  ":(exclude)frontend/tests/journeys/select.mjs"]
RELATIVE_IMPORT = re.compile(
    r"""(?:\bfrom|\bimport|\brequire)\s*\(?\s*['"](\.{1,2}/[^'"]+)['"]""")


def journey_modules(directory: Path | None = None) -> dict[str, set[str]]:
    """Each journey file's own code: itself and every module it reaches by relative import."""
    directory = JOURNEYS if directory is None else directory
    def imports(path: Path) -> list[Path]:
        found = (path.parent / spec for spec in RELATIVE_IMPORT.findall(path.read_text(encoding="utf-8")))
        return [module.resolve() for module in found if module.suffix == ".mjs" and module.is_file()]

    modules = {}
    for journey in journey_files(directory):
        seen, pending = set(), [journey.resolve()]
        while pending:
            module = pending.pop()
            if module not in seen:
                seen.add(module)
                pending.extend(imports(module))
        modules[journey.name] = {module.relative_to(ROOT.resolve()).as_posix() for module in seen}
    return modules


def changed_workload(run_id: int, revision: str) -> list[str] | None:
    """Workload paths that differ between REVISION and this checkout; None if git cannot tell."""
    changed = []
    for command in (["git", "diff", "--name-only", revision, "--", *WORKLOAD_PATHS],
                    ["git", "ls-files", "--others", "--exclude-standard", "--", *WORKLOAD_PATHS]):
        result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=120)
        if result.returncode != 0:
            print(f"[ci] run {run_id}: cannot compare its revision {revision} with this checkout "
                  "(fetch it to use this run); its samples are not used", file=sys.stderr)
            return None
        changed += result.stdout.split()
    return sorted(set(changed))


def stale_journeys(run_id: int, changed: list[str], modules: dict[str, set[str]]) -> set[str] | None:
    """Journeys whose workload changed since the run; None when shared runtime changed (all of them).

    Timings describe the code that ran, not the case list: a journey or what it
    runs on can get slower without its case count changing. A journey module
    only affects the journeys that import it. Any other workload change (app,
    frontend, fakes, dependencies) affects every journey.
    """
    stale = set()
    owned = set().union(*modules.values())
    journeys = JOURNEYS.resolve().relative_to(ROOT.resolve()).as_posix() + "/"
    for path in changed:
        if path in owned:
            stale.update(name for name, used in modules.items() if path in used)
        elif path.startswith(journeys) and path.endswith(".mjs") and not (ROOT / path).exists():
            continue  # Deleted: any journey that still ran it had to change too.
        else:
            print(f"[ci] run {run_id}: shared journey runtime changed since the run ({path}); "
                  "its samples are not used", file=sys.stderr)
            return None
    return stale


def _run_revision(run_id: int, repo: str) -> str:
    """The checked-out revision of one clean green CI run; refuses any other run."""
    state = json.loads(subprocess.check_output(
        ["gh", "run", "view", str(run_id), "--repo", repo, "--json",
         "status,conclusion,attempt,headSha,event,headBranch,workflowName"],
        cwd=ROOT, text=True, timeout=120))
    if state.get("status") != "completed" or state.get("conclusion") != "success":
        raise ValueError(f"Run {run_id} must be completed and green: {state}")
    if state.get("attempt") != 1:
        raise ValueError(f"Run {run_id} cannot be used for runtime weights: "
                         f"attempt {state.get('attempt')} is not 1; re-run logs omit earlier jobs. "
                         "Choose a clean first-attempt run.")
    # CI push jobs check out headSha. PR runs check out a merge revision
    # the run's headSha does not name, so their source is not recorded.
    if (state.get("event"), state.get("headBranch"), state.get("workflowName")) != (
            "push", "main", "CI"):
        raise ValueError(f"Run {run_id} must be a push to main from CI; "
                         "PR/other runs do not establish the checkout revision. "
                         "No weights were replaced.")
    revision = state.get("headSha")
    if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError(f"Run {run_id} has no valid source revision")
    return revision


def _run_samples(run_id: int, repo: str) -> list[tuple[str, float, int]]:
    """First-pass samples of a run. A job log with a retry or an unfinished
    journey is skipped whole: a retry's footer must never pass for the first
    attempt's runtime."""
    logs = subprocess.check_output(
        ["gh", "api", f"repos/{repo}/actions/runs/{run_id}/logs"], cwd=ROOT, timeout=120)
    with zipfile.ZipFile(io.BytesIO(logs)) as archive:
        # The archive includes both whole-job logs and copies per step.
        job_logs = [(name, archive.read(name).decode("utf-8-sig")) for name in sorted(archive.namelist())
                    if "/" not in name and "UI journeys" in name and name.endswith(".txt")]
    samples = []
    for name, log in job_logs:
        if RETRY_MARKER.search(log):
            print(f"[ci] run {run_id}: skipping {name}: it retried a journey", file=sys.stderr)
            continue
        try:
            samples.extend(parse_journey_log(log))
        except ValueError as error:
            print(f"[ci] run {run_id}: skipping {name}: {error}", file=sys.stderr)
    measured = [name for name, _, _ in samples]
    if len(set(measured)) != len(measured):
        raise ValueError(f"Run {run_id} has duplicate journey measurements")
    return samples


def refresh_weights(run_ids: list[int], weights_path: Path = WEIGHTS, out: Path | None = None) -> None:
    """Median hosted seconds per journey file from clean green first-attempt CI runs.

    A sample counts only when the code it timed is still what this checkout
    runs: the journey file and the modules it imports are unchanged since the
    run's revision and so is the shared runtime (see ``WORKLOAD_PATHS``), and
    its case count matches the file's current ``--list`` count. A run that
    lacks a file, or measured other code or other cases, adds nothing for it. A file with no usable sample keeps its existing
    entry and the case count it was measured at, so planning still treats a
    changed file as stale. Files no longer in the checkout are dropped. Writes
    ``out`` (default: ``weights_path``) only after every run has been read.
    """
    out = weights_path if out is None else out
    expected_cases = {path.name: case_count(path, strict=True) for path in journey_files(JOURNEYS)}
    repo = subprocess.check_output(["gh", "repo", "view", "--json", "nameWithOwner",
                                    "--jq", ".nameWithOwner"], cwd=ROOT, text=True, timeout=120).strip()
    modules = journey_modules(JOURNEYS)
    durations = defaultdict(list)
    per_case = []
    revisions = {}
    for run_id in sorted(set(run_ids)):
        revision = _run_revision(run_id, repo)
        changed = changed_workload(run_id, revision)
        stale = None if changed is None else stale_journeys(run_id, changed, modules)
        if stale is None:
            continue  # Reported above; no sample from this run describes this checkout.
        for name, seconds, cases in _run_samples(run_id, repo):
            if name not in expected_cases:
                print(f"[ci] run {run_id}: {name} is no longer a journey file", file=sys.stderr)
            elif name in stale:
                print(f"[ci] run {run_id}: {name} or a module it imports changed since the run; "
                      "sample not used", file=sys.stderr)
            elif cases != expected_cases[name]:
                print(f"[ci] run {run_id}: {name} ran {cases} cases, the file now has "
                      f"{expected_cases[name]}; sample not used", file=sys.stderr)
            else:
                durations[name].append(seconds)
                per_case.append(seconds / cases)
                revisions[str(run_id)] = revision
    if not durations:
        raise ValueError("No usable UI journey measurements in those runs; no weights were replaced")
    existing = json.loads(weights_path.read_text(encoding="utf-8")) if weights_path.is_file() else {}
    old_seconds, old_counts = existing.get("seconds", {}), existing.get("case_counts", {})
    kept = sorted(name for name in expected_cases
                  if name not in durations and name in old_seconds and name in old_counts)
    for name in sorted(set(expected_cases) - set(durations)):
        print(f"[ci] no usable sample for {name}: "
              + ("kept its existing weight" if name in kept else "it keeps the per-case fallback"),
              file=sys.stderr)
    sources = dict(revisions)
    if kept:  # Kept values still come from the runs that measured them.
        sources = {**existing.get("source_revisions", {}), **sources}
    seconds = {name: round(median(values), 2) for name, values in durations.items()}
    seconds.update({name: old_seconds[name] for name in kept})
    counts = {name: expected_cases[name] for name in durations}
    counts.update({name: old_counts[name] for name in kept})
    data = {
        "_comment": "Median hosted journey seconds, excluding instance setup/teardown. Refresh from "
                    "green CI push-to-main runs: python -m scripts.devloop.ci refresh-weights "
                    "RUN_ID [RUN_ID ...] [--out PATH] in a checkout of the runs' revision. Only samples whose "
                    "workload is unchanged and whose case count matches the file count; a file with no "
                    "such sample keeps its entry. seconds_per_case is the median "
                    "of seconds/cases per sample.",
        "source_runs": sorted(int(run_id) for run_id in sources),
        "source_revisions": dict(sorted(sources.items(), key=lambda item: int(item[0]))),
        "case_counts": dict(sorted(counts.items())),
        "seconds_per_case": round(median(per_case), 2),
        "seconds": dict(sorted(seconds.items())),
    }
    out.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    print(f"[ci] refreshed {len(durations)} journey weights from {len(revisions)} green runs "
          f"({len(kept)} kept): {out}")


def commands_for(shard_files: list[str], shards: int, directory: Path = JOURNEYS,
                 *, per_file: bool = False, parts: dict[str, list[str]] | None = None) -> list[list[str]]:
    """Use the unfiltered aggregate only for a full, single-shard run; a part runs its assigned ids."""
    if shard_files and not per_file and shards == 1 and (directory / RUN_ALL).is_file():
        return [["node", str(directory / RUN_ALL)]]
    parts = parts or {}
    if any(PART.fullmatch(entry) and entry not in parts for entry in shard_files):
        raise ValueError("a planned part has no assigned case ids")
    files = [entry_file(entry) for entry in shard_files]
    if len(files) != len(set(files)):  # their logs and summaries would overwrite each other
        raise ValueError("two parts of one journey file landed on one shard")
    return [["node", str(directory / entry_file(entry)), *[f"--case={id}" for id in parts.get(entry, [])]]
            for entry in shard_files]


def selected_cases(command: list[str]) -> list[str] | None:
    """The exact case ids a command selects, or None when it runs the whole file."""
    return [arg.removeprefix("--case=") for arg in command[2:] if arg.startswith("--case=")] or None


# ─── the dev instance ──────────────────────────────────────────────────────


class DevInstance:
    """``devloop up --ci`` as a child; its output goes to ``devloop.log``."""

    def __init__(self, out: Path, ttl: int, *, fake_antigravity: bool = False, fake_fal: bool = False) -> None:
        from scripts.devloop.__main__ import FAILED_LINE, READY_LINE

        self.ready_line, self.failed_line = READY_LINE, FAILED_LINE
        # A private (0700) directory of our own, as `up` requires.
        self.status = Path(tempfile.mkdtemp(prefix="ai-shuffle-devloop-ci-")) / "status.json"
        self.log_path = out / "devloop.log"
        self.ready = threading.Event()
        self.failure: str | None = None
        self.process = subprocess.Popen(
            [sys.executable, "-m", "scripts.devloop", "up", "--ci", "--status", str(self.status),
             "--ttl-seconds", str(ttl), *(["--fake-antigravity"] if fake_antigravity else []),
             *(["--fake-fal"] if fake_fal else [])],
            cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
        )
        self.reader = threading.Thread(target=self._read, name="devloop-log", daemon=True)
        self.reader.start()

    def _read(self) -> None:
        with self.log_path.open("w", encoding="utf-8") as log:
            for line in self.process.stdout:
                log.write(line)
                log.flush()
                if line.startswith(("[devloop]", "DEVLOOP_", "Traceback")):
                    print(line, end="", flush=True)
                if line.startswith(self.ready_line):
                    self.ready.set()
                elif line.startswith(self.failed_line):
                    self.failure = line[len(self.failed_line):].strip()

    def wait_ready(self, timeout: float) -> str | None:
        """None once ready, else why not."""
        deadline = time.monotonic() + timeout
        while not self.ready.is_set():
            if self.failure:
                return self.failure
            if self.process.poll() is not None:
                self.reader.join(5)
                return self.failure or f"devloop up exited ({self.process.returncode}) before ready"
            if time.monotonic() >= deadline:
                return f"the dev instance was not ready within {timeout:.0f}s"
            time.sleep(0.5)
        # The same check every consumer uses: a live launcher and state "ready".
        checked = subprocess.run([sys.executable, "-m", "scripts.devloop", "status", "--status",
                                  str(self.status), "--wait", "30"], cwd=ROOT,
                                 capture_output=True, text=True, timeout=60, check=False)
        if checked.returncode != 0:
            return f"devloop status refused the instance: {checked.stdout}{checked.stderr}"
        return None

    def alive(self) -> bool:
        return self.process.poll() is None

    def down(self) -> None:
        if self.alive():
            subprocess.run([sys.executable, "-m", "scripts.devloop", "down", "--status",
                            str(self.status)], cwd=ROOT, timeout=90, check=False)
        try:
            self.process.wait(timeout=60)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=10)
        self.reader.join(10)
        # The guardian notes a cut-off teardown beside the status file: keep it visible.
        note = self.status.with_name(self.status.name + ".guardian.log")
        if note.is_file():
            print("[ci] guardian: " + note.read_text(encoding="utf-8"), end="", flush=True)
        shutil.rmtree(self.status.parent, ignore_errors=True)

    def log_tail(self, lines: int = 120) -> str:
        try:
            return "".join(self.log_path.read_text(encoding="utf-8").splitlines(True)[-lines:])
        except OSError:
            return ""


# ─── running ───────────────────────────────────────────────────────────────


def run_command(command: list[str], env: dict, log_path: Path, timeout: float) -> tuple[int, float]:
    """Run one journey command, streaming its output to the log and stdout."""
    started = time.monotonic()
    with log_path.open("w", encoding="utf-8") as log:
        process = subprocess.Popen(command, cwd=FRONTEND, env=env, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, text=True, bufsize=1,
                                   start_new_session=True)
        timer = threading.Timer(timeout, lambda: _kill_group(process))
        timer.start()
        try:
            for line in process.stdout:
                log.write(line)
                print(line, end="", flush=True)
            code = process.wait()
        finally:
            timer.cancel()
            _kill_group(process)
    if time.monotonic() - started >= timeout:
        print(f"::error::{' '.join(command)} exceeded {timeout:.0f}s and was killed", flush=True)
        code = code or 124
    return code, time.monotonic() - started


def _kill_group(process: subprocess.Popen) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def case_reports(directory: Path) -> list[dict]:
    """Every per-case text report the runner wrote: ``# id  PASS|FAIL  (ms)``."""
    reports = []
    for path in sorted(directory.rglob("*.txt")):
        text = path.read_text(encoding="utf-8", errors="replace")
        head = text.split("\n", 1)[0].split()
        if len(head) >= 3 and head[0] == "#" and head[2] in ("PASS", "FAIL"):
            reports.append({"id": head[1], "ok": head[2] == "PASS", "path": path, "text": text})
    return reports


def summarize(label: str, results: list[dict], reports: list[dict], problem: str | None) -> str:
    lines = [f"### UI journeys ({label})", ""]
    if problem:
        lines += [f"**The dev instance could not be used:** {problem}", ""]
    if results:
        lines += ["| Journey | Result | Time |", "| --- | --- | --- |"]
        for result in results:
            verdict = "pass" if result["code"] == 0 else ("not run" if result["code"] is None
                                                          else f"FAIL (exit {result['code']})")
            lines.append(f"| `{result['name']}` | {verdict} | {result['seconds']:.0f}s |")
        lines.append("")
    passed = sum(report["ok"] for report in reports)
    lines.append(f"Cases: {passed}/{len(reports)} passed.")
    budget = SUMMARY_TOTAL_CHARS
    for report in (r for r in reports if not r["ok"]):
        text = report["text"]
        if len(text) > SUMMARY_CASE_CHARS:
            text = text[:SUMMARY_CASE_CHARS] + "\n… (truncated; the full report is in the artifact)"
        if budget - len(text) < 0:
            lines.append("\nMore failing cases: see the uploaded artifact.")
            break
        budget -= len(text)
        lines += ["", f"<details><summary>FAIL {report['id']}</summary>", "", "```text",
                  text.replace("```", "'''"), "```", "</details>"]
    return "\n".join(lines) + "\n"


def journeys(args: argparse.Namespace) -> int:
    from scripts.devloop import journey_retry as retry

    started = retry.time.monotonic()
    index, shards = args.shard
    out = args.out.resolve()
    attempt_out = out
    if args.retry_failures:
        # Never consume stale summaries or overwrite earlier evidence.
        attempt_out = out / "attempt-1"
        attempt_out.mkdir(parents=True, exist_ok=False)
        if (out / "attempt-2").exists():
            raise ValueError("retry output already exists; use a fresh --out directory")
    (attempt_out / "logs").mkdir(parents=True, exist_ok=True)
    (attempt_out / "journeys").mkdir(parents=True, exist_ok=True)
    totals: dict[str, int] = defaultdict(int)
    flags: tuple[str, ...] = ()
    if args.phone is not None:
        # A phone-app shard: the exact phone-width cases `matrix` gave it, in /mobile/.
        label, flags = f"phone app shard {index}/{shards}", (MOBILE_SHELL,)
        assigned = parse_phone(args.phone)
        if len(assigned) != shards:
            raise ValueError(f"the phone plan has {len(assigned)} shards, not {shards}")
        mine = list(assigned[index - 1])
        for name, ids in assigned[index - 1].items():
            if ids == LIST_WHEN_RUN:
                # The plan could not list this file: list it now, and fail if it still cannot.
                assigned[index - 1][name] = phone_case_ids(JOURNEYS / name)
                if not assigned[index - 1][name]:
                    raise ValueError(f"{name} lists no phone-width cases in the phone app")
        commands = [["node", str(JOURNEYS / name), MOBILE_SHELL, *[f"--case={id}" for id in ids]]
                    for name, ids in assigned[index - 1].items()]
        # A retry of a crashed file is judged by these cases' share of its measured runtime.
        counts = json.loads(WEIGHTS.read_text(encoding="utf-8")).get("case_counts", {})
        for name, ids in assigned[index - 1].items():
            totals[name] = max(len(ids), counts.get(name, 0))
    else:
        label = f"shard {index}/{shards}"
        only, parts = parse_only(args.only), parse_parts(args.parts)
        mine = (plan(shards, only=only, parts=parts) if parts
                else plan(shards) if only is None else plan(shards, only=only))[index - 1]
        commands = commands_for(mine, shards, per_file=args.only is not None or args.retry_failures, parts=parts)
        # A part's share of its file's cases scales the whole-file retry estimate.
        for entry, ids in parts.items():
            totals[entry_file(entry)] += len(ids)
    shown = [Path(c[1]).name + (f" ({len(cases)} cases)" if (cases := selected_cases(c)) else "")
             for c in commands]
    print(f"[ci] {label}: {', '.join(shown) or 'nothing'}", flush=True)
    if not commands:
        _write_summary(f"### UI journeys ({label})\n\nNo journey files in this shard.\n")
        return 0
    if args.build:
        build_frontend(phone=args.phone is not None)
    instance = None
    results: list[dict] = []
    attempts: list[dict] = []
    receipt = None
    problem = None

    def stop(signum, frame):
        raise SystemExit(128 + signum)

    old = {sig: signal.signal(sig, stop) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    try:
        instance = DevInstance(out, args.ttl_seconds,
                               fake_antigravity="antigravity-usage.journey.mjs" in map(entry_file, mine),
                               fake_fal=any(entry_file(entry).startswith("generation-") for entry in mine))
        problem = instance.wait_ready(args.ready_timeout)
        env = {**os.environ, "DEVLOOP_STATUS": str(instance.status),
               "DEVLOOP_PYTHON": sys.executable, "JOURNEY_OUT": str(attempt_out / "journeys")}
        if args.retry_failures:
            env.pop("JOURNEY_ONLY", None)  # a developer filter must not narrow a CI shard
        env.setdefault("JOURNEY_SHEETS", "1")
        for command in commands:
            name, cases = Path(command[1]).name, selected_cases(command)
            if problem is None and not instance.alive():
                problem = "the dev instance died during the journeys"
            if problem is not None:
                results.append({"name": name, "code": None, "seconds": 0.0})
                continue
            print(f"[ci] running {name}", flush=True)
            code, seconds = run_command(command, env, attempt_out / "logs" / f"{Path(command[1]).stem}.log",
                                        args.journey_timeout)
            results.append({"name": name, "code": code, "seconds": seconds})
            if args.retry_failures:
                # A part's summary must hold exactly its own cases.
                attempt = retry.read_attempt(name, attempt_out, code, seconds, expected=cases)
                if cases:
                    attempt["selection"] = cases
                    attempt["share"] = len(cases) / totals[name]
                attempts.append(attempt)
        if args.retry_failures:
            receipt = retry.retry_failed(attempts, out, env, run_command, directory=JOURNEYS,
                                         timeout=args.journey_timeout, started=started,
                                         alive=lambda: problem is None and instance.alive(),
                                         weights_path=WEIGHTS, args=flags)
            retry.write_receipt(out, receipt)
    finally:
        if instance is not None:
            if problem is not None:
                print(f"::error::{problem}", flush=True)
                print("[ci] last lines of the dev instance log:\n" + instance.log_tail(), flush=True)
            instance.down()
        for sig, handler in old.items():
            signal.signal(sig, handler)
    if receipt is not None:
        summary = retry.summarize(label, receipt)
        if problem:
            summary += f"\n**The dev instance could not be used:** {problem}\n"
        failed = problem is not None or any(r["status"] in retry.BAD for r in receipt["rows"])
    else:
        reports = case_reports(out / "journeys")
        summary = summarize(label, results, reports, problem)
        failed = problem is not None or any(result["code"] != 0 for result in results)
    _write_summary(summary)
    print(f"[ci] {label}: {'FAILED' if failed else 'passed'}; output in {out}", flush=True)
    return 1 if failed else 0


def build_frontend(*, phone: bool = False) -> None:
    """Build and stamp the desktop UI (and the phone app, for phone shards) when
    the stamp is missing or stale or the phone app is missing."""
    from scripts.devloop.__main__ import stamped_build_problem

    if stamped_build_problem() is None and (not phone or (FRONTEND / "build" / "mobile" / "index.html").is_file()):
        return
    env = dict(os.environ)
    if phone:
        env.pop("SHUFFLE_SKIP_MOBILE_UI", None)
    else:
        env["SHUFFLE_SKIP_MOBILE_UI"] = "1"
    subprocess.run(["npm", "run", "build"], cwd=FRONTEND, env=env, check=True)
    subprocess.run([sys.executable, "-m", "app.preview", "stamp"], cwd=ROOT, check=True)


def _write_summary(text: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as summary:
            summary.write(text)


def _shard(value: str) -> tuple[int, int]:
    try:
        index, total = (int(part) for part in value.split("/"))
    except ValueError:
        raise argparse.ArgumentTypeError("use I/N, e.g. 2/3") from None
    if not 1 <= index <= total:
        raise argparse.ArgumentTypeError("I/N needs 1 <= I <= N")
    return index, total


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m scripts.devloop.ci", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    show = commands.add_parser("plan", help="Print the journey files of every shard as JSON")
    show.add_argument("--shards", type=int, default=1)
    only_help = f"Comma-separated journey names to split instead of all ({EVERY_JOURNEY} = all)"
    show.add_argument("--only", help=only_help)
    parts_help = ("JSON from `matrix` (a pull request's split): name.journey.mjs#k/n -> its exact case ids. "
                  "Empty or {} runs every file whole")
    show.add_argument("--parts", default="", help=parts_help)
    choose =commands.add_parser("matrix", help="Print this workflow event's journey selection and shards")
    choose.add_argument("--shards", type=int, default=HOSTED_SHARDS)
    refresh = commands.add_parser("refresh-weights", help="Measure journey runtimes from green hosted runs")
    refresh.add_argument("run_ids", type=int, nargs="+", metavar="RUN_ID")
    refresh.add_argument("--out", type=Path, default=None,
                         help=f"Write the refreshed weights here instead of {WEIGHTS.name}")
    run = commands.add_parser("journeys", help="Run a shard of the journeys on a fresh instance")
    run.add_argument("--shard", type=_shard, default=(1, 1), metavar="I/N")
    run.add_argument("--only", help=only_help)
    run.add_argument("--parts", default="", help=parts_help)
    run.add_argument("--out", type=Path,
                     default=Path(tempfile.gettempdir()) / "ai-shuffle-journeys-ci")
    run.add_argument("--build", action="store_true",
                     help="Build and stamp the frontend first if its stamp is missing or stale")
    run.add_argument("--ttl-seconds", type=int, default=3600)
    run.add_argument("--ready-timeout", type=float, default=READY_SECONDS)
    run.add_argument("--journey-timeout", type=float, default=JOURNEY_SECONDS)
    run.add_argument("--phone", default=None,
                     help="JSON phone plan from `matrix`: run shard I's phone-width cases in the built /mobile/ app")
    run.add_argument("--retry-failures", action="store_true",
                     help="CI only: retry up to three failed cases/crashed files once, in the same instance")
    args = parser.parse_args(argv)
    if args.command == "plan":
        only, parts = parse_only(args.only), parse_parts(args.parts)
        print(json.dumps(plan(args.shards) if only is None and not parts
                         else plan(args.shards, only=only, parts=parts)))
        return 0
    if args.command == "matrix":
        return matrix(args.shards)
    if args.command == "refresh-weights":
        refresh_weights(args.run_ids, out=args.out)
        return 0
    return journeys(args)


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    raise SystemExit(main())
