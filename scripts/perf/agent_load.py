"""Run many agents at once on a dev instance and report what that costs.

    python -m scripts.devloop up --no-vite --no-pause --durable-db    # under Monitor
    python -m scripts.perf.agent_load --agents 120 [--script load-agent] [--json OUT]

Every agent is a chat message sent over the UI's own socket, so it takes the real
path: turn queue, run lease, engine, tools, recorder. The model is the dev loop's fake AI, so nothing is spent. Only an instance described
by a dev loop status file is touched: the database is reached through that
instance's private socket, never through the app's own settings.

Reported: start latency (request sent to ``turn.started``), turns that
failed, never started or were held back, commits and WAL per agent, pool
pressure, and memory by process kind (PSS, so shared pages count once; the app
itself only exposes its resident size).
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import math
import re
import sys
import threading
import time
from pathlib import Path

TERMINAL = ("turn.completed", "turn.aborted", "turn.parked")
MIB = 1024


def percentile(values: list[float], share: float) -> float | None:
    """Nearest-rank percentile; None for no values."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(1, math.ceil(share * len(ordered))) - 1]


def process_kind(command: str) -> str:
    for pattern, kind in (
        (r"^postgres", "postgres"),
        (r"app\.main|devloop\.child", "app"),
        (r"browser_relay\.py", "browser relay"),
        (r"browser-mcp", "browser relay (node)"),
        (r"bridge_child\.py", "tool relay"),
        (r"(^|/)claude( |$)|fake_claude", "claude CLI"),
    ):
        if re.search(pattern, command):
            return kind
    return "other"


def _children() -> dict[int, list[int]]:
    tree: dict[int, list[int]] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            parent = int((entry / "stat").read_text().rsplit(")", 1)[1].split()[1])
        except (OSError, IndexError, ValueError):
            continue
        tree.setdefault(parent, []).append(int(entry.name))
    return tree


def memory(roots: list[int]) -> dict[str, dict[str, float]]:
    """PSS MiB and process count per kind for these trees."""
    tree, stack, seen = _children(), list(roots), set()
    out: dict[str, dict[str, float]] = {}
    while stack:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        stack.extend(tree.get(pid, ()))
        try:
            command = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
            usage = Path(f"/proc/{pid}/status").read_text()
        except OSError:
            continue
        try:
            usage = Path(f"/proc/{pid}/smaps_rollup").read_text()
        except OSError:
            pass  # the app is not dumpable: its resident size stands in
        pss = re.search(r"^(?:Pss|VmRSS):\s+(\d+)", usage, re.M)
        kind = out.setdefault(process_kind(command.strip()), {"processes": 0, "pss_mib": 0.0})
        kind["processes"] += 1
        kind["pss_mib"] += int(pss.group(1)) / MIB if pss else 0
    for kind in out.values():
        kind["pss_mib"] = round(kind["pss_mib"], 1)
    return out


class Instance:
    def __init__(self, status: dict) -> None:
        import psycopg2

        self.status = status
        directory = Path(status["postgres"]["socket_dir"])
        # The port is random; the private directory holds exactly one server socket.
        port = next(path.suffix[1:] for path in directory.glob(".s.PGSQL.*") if path.suffix != ".lock")
        self.db = psycopg2.connect(host=str(directory), port=port,
                                   dbname="ai_shuffle", user="shuffle_admin")
        self.db.set_session(readonly=True, autocommit=True)

    def rows(self, sql: str, params: tuple = ()) -> list[tuple]:
        with self.db.cursor() as cursor:
            cursor.execute(sql, params)
            return cursor.fetchall()

    def counters(self) -> dict[str, float]:
        commits, = self.rows("SELECT xact_commit FROM pg_stat_database WHERE datname = current_database()")[0]
        wal, syncs = self.rows("SELECT wal_bytes, wal_sync FROM pg_stat_wal")[0]
        size, = self.rows("SELECT pg_database_size(current_database())")[0]
        return {"commits": int(commits), "wal_mib": float(wal) / 2**20,
                "wal_syncs": int(syncs), "db_mib": size / 2**20}


def _start(client, project: str | None, args: argparse.Namespace, number: int) -> dict:
    from scripts.live_smoke.client import ClientError

    began = time.time()
    row: dict = {"began": began}

    def created(session_id: str) -> None:
        row.update(session=session_id, accepted_s=time.time() - began)

    try:
        client.send(f"Load agent {number}. [script:{args.script}]", profile=args.profile, project=project,
                    permission_mode="bypassPermissions", on_created=created)
    except ClientError as exc:
        row["error"] = f"{type(exc).__name__}: {exc}"
    return row


def _sample(instance: Instance, roots: list[int], stop: threading.Event, peaks: dict) -> None:
    while not stop.wait(3):
        now = memory(roots)
        total = sum(kind["pss_mib"] for kind in now.values())
        if total > peaks.get("total_mib", 0):
            peaks.update(total_mib=round(total, 1), by_kind=now)


def run(instance: Instance, args: argparse.Namespace) -> dict:
    from scripts.live_smoke.client import HttpWorkerClient

    status = instance.status
    client = HttpWorkerClient(f"http://127.0.0.1:{status['app']['local_port']}", timeout=120, ack_timeout=120)
    project = next((row["id"] for row in client.projects() if row.get("name") == args.project), None)
    roots = [status["app"]["pid"], status["postgres"]["pid"]]
    idle = memory(roots)
    before = instance.counters()
    stop, peaks = threading.Event(), {}
    sampler = threading.Thread(target=_sample, args=(instance, roots, stop, peaks), daemon=True)
    sampler.start()
    began = time.monotonic()
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.agents) as pool:
        started = list(pool.map(lambda n: _start(client, project, args, n), range(args.agents)))
    agents = {row["session"]: row for row in started if "session" in row}
    ids, live_peak = list(agents), 0
    ended: dict[str, tuple[str, bool]] = {}
    while ids and time.monotonic() - began < args.timeout:
        ended = {sid: (kind, bool(error)) for sid, kind, error in instance.rows(
            "SELECT session_id, event_type, (payload->>'is_error')::boolean FROM session_events "
            "WHERE session_id = ANY(%s) AND event_type = ANY(%s)", (ids, list(TERMINAL)))}
        live, = instance.rows("SELECT count(*) FROM turns WHERE session_id = ANY(%s) "
                              "AND state IN ('running', 'interrupting', 'draining')", (ids,))[0]
        live_peak = max(live_peak, live)
        if len(ended) == len(ids):
            break
        time.sleep(0.5)
    seconds = time.monotonic() - began
    stop.set()
    sampler.join()
    after = instance.counters()
    first = dict(instance.rows(
        "SELECT session_id, EXTRACT(EPOCH FROM MIN(created_at))::float8 FROM session_events "
        "WHERE event_type = 'turn.started' AND session_id = ANY(%s) GROUP BY session_id", (ids,)))
    waits = [first[sid] - agents[sid]["began"] for sid in ids if sid in first]
    events, = instance.rows("SELECT count(*) FROM session_events WHERE session_id = ANY(%s)", (ids,))[0]
    count = max(1, len(ids))
    outcomes: dict[str, int] = {}
    for kind, error in ended.values():
        name = kind + (" (error)" if error else "")
        outcomes[name] = outcomes.get(name, 0) + 1
    return {
        "agents": args.agents, "script": args.script, "accepted": len(ids),
        "refused": [row["error"] for row in started if "error" in row][:5],
        "never_started": len(ids) - len(first), "live_peak": live_peak,
        "outcomes": outcomes, "unfinished": len(ids) - len(ended), "seconds": round(seconds, 1),
        "start_latency_s": {name: round(value, 2) if value is not None else None for name, value in (
            ("p50", percentile(waits, 0.5)), ("p95", percentile(waits, 0.95)), ("max", max(waits, default=None)))},
        "per_agent": {name: round((after[name] - before[name]) / count, 2) for name in before},
        "commits_per_s": round((after["commits"] - before["commits"]) / seconds, 1),
        "wal_syncs_per_s": round((after["wal_syncs"] - before["wal_syncs"]) / seconds, 1),
        "events": events, "idle_memory": idle, "peak_memory": peaks,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--agents", type=int, default=100)
    parser.add_argument("--script", default="load-agent", help="fake AI scenario every agent plays")
    parser.add_argument("--profile", help="agent id (default: the seeded Dev agent)")
    parser.add_argument("--project", default="dev-sandbox", help="project name the chats run in")
    parser.add_argument("--timeout", type=float, default=900)
    parser.add_argument("--status", type=Path, help="dev loop status file (default: this checkout's)")
    parser.add_argument("--json", type=Path, help="also write the result here")
    args = parser.parse_args(argv)

    from scripts.devloop.__main__ import default_status_path, read_status

    status = read_status(args.status or default_status_path())
    if not status or status.get("state") != "ready":
        parser.exit(2, "No ready dev instance. Start one: python -m scripts.devloop up --no-vite --no-pause --durable-db\n")
    args.profile = args.profile or status["seed"]["agent_id"]
    result = run(Instance(status), args)
    text = json.dumps(result, indent=2)
    print(text)
    if args.json:
        args.json.write_text(text)
    return 0 if result["outcomes"] == {"turn.completed": args.agents} else 1


if __name__ == "__main__":
    sys.exit(main())
