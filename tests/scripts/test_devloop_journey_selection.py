"""Which UI journeys a workflow run needs (no app or browser)."""
from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import pytest

from scripts.devloop import ci

NAMES = sorted(path.name for path in ci.journey_files())


def _git(repo, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                   cwd=repo, check=True, capture_output=True)


def _merge_checkout(tmp_path):
    """A repository whose HEAD is the merge of a branch into its base, like a PR run."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "kept.txt").write_text("base\n")
    (repo / "old name.txt").write_text("renamed later\n" * 20)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "checkout", "-q", "-b", "feature")
    (repo / "added.txt").write_text("new\n")
    _git(repo, "mv", "old name.txt", "new name.txt")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "feature")
    _git(repo, "checkout", "-q", "main")
    (repo / "base-only.txt").write_text("landed on main meanwhile\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "main moved")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge", "feature")
    return repo


def test_pull_request_files_are_the_merge_commits_own_changes(tmp_path):
    repo = _merge_checkout(tmp_path)
    # Not what main gained meanwhile; a rename lists the old and the new path.
    assert ci.pull_request_files(repo) == ["added.txt", "new name.txt", "old name.txt"]


def test_unreadable_merge_diff_is_reported_as_unknown(tmp_path):
    repo = _merge_checkout(tmp_path)
    _git(repo, "checkout", "-q", "feature")  # an ordinary one-parent commit
    assert ci.pull_request_files(repo) is None
    assert ci.pull_request_files(tmp_path / "missing") is None
    empty = tmp_path / "not-a-repository"
    empty.mkdir()
    assert ci.pull_request_files(empty) is None


@pytest.mark.parametrize("event", [None, "workflow_dispatch", "workflow_call", "schedule"])
def test_only_a_pull_request_or_a_push_is_narrowed(event, monkeypatch):
    monkeypatch.setattr(ci, "files_since", lambda base, root=ci.ROOT: pytest.fail("must not read a diff"))
    monkeypatch.setattr(ci, "last_green_main", lambda root=ci.ROOT: pytest.fail("must not look for a base"))
    only, why = ci.selection_for_event(event)
    assert only is None and why.startswith("every journey")


def test_a_pull_request_falls_back_to_every_journey_when_unsure(monkeypatch):
    monkeypatch.setattr(ci, "pull_request_files", lambda root=ci.ROOT: None)
    assert ci.selection_for_event("pull_request")[0] is None
    monkeypatch.setattr(ci, "pull_request_files", lambda root=ci.ROOT: ["docs/readme.md"])
    monkeypatch.setattr(ci, "select_journeys", lambda files, previous_map=None, named_only=False: None)
    assert ci.selection_for_event("pull_request")[0] is None


def test_real_selector_narrows_covers_and_widens():
    # A docs or unmapped backend change needs no journey.
    assert ci.select_journeys(["docs/ci/pr-checks.md", "README.md"]) == []
    # A journey file selects itself.
    assert ci.select_journeys([f"frontend/tests/journeys/{NAMES[0]}"]) == [NAMES[0]]
    # The harness, the selection itself and the workflow run everything (None).
    for path in ("frontend/tests/journeys/runner.mjs", "frontend/tests/journeys/select.mjs",
                 "scripts/devloop/ci.py",
                 ".github/workflows/ci-frontend.yml", "frontend/src/app.css"):
        assert ci.select_journeys([path]) is None, path
    # A UI source file no rule covers runs everything; its unit test alone does not.
    assert ci.select_journeys(["frontend/src/lib/__no_rule_covers_this__.ts"]) is None
    assert ci.select_journeys(["frontend/src/lib/__no_rule_covers_this__.test.ts"]) == []


def test_an_edited_map_is_judged_against_the_base_copy_and_never_drops_a_journey(tmp_path, monkeypatch):
    current = json.loads((ci.ROOT / ci.JOURNEY_MAP).read_text())
    text = json.dumps(current)
    probe = "frontend/src/lib/__no_rule_covers_this__.ts"
    # Without the base's copy an edited map still runs everything.
    assert ci.select_journeys([ci.JOURNEY_MAP]) is None
    # With it, the edit alone needs nothing and other files select as usual.
    assert ci.select_journeys([ci.JOURNEY_MAP, "docs/readme.md"], previous_map=text) == []
    assert ci.select_journeys([ci.JOURNEY_MAP, f"frontend/tests/journeys/{NAMES[2]}"], previous_map=text) == [NAMES[2]]
    assert ci.select_journeys([ci.JOURNEY_MAP, probe], previous_map=text) is None
    # A base map that names journeys for a file still applies if this change's map dropped the rule.
    stricter = {**current, "rules": [*current["rules"], {
        "why": "base-only rule", "globs": ["docs/readme.md"],
        "journeys": [NAMES[4].removesuffix(ci.SUFFIX)]}]}
    assert ci.select_journeys([ci.JOURNEY_MAP, "docs/readme.md"], previous_map=json.dumps(stricter)) == [NAMES[4]]
    stricter["all"] = [*current["all"], {"why": "base-only all rule", "globs": ["docs/readme.md"]}]
    assert ci.select_journeys([ci.JOURNEY_MAP, "docs/readme.md"], previous_map=json.dumps(stricter)) is None
    # The workflow passes the base copy only when the map changed, and all when it cannot be read.
    seen = []
    monkeypatch.setattr(ci, "select_journeys",
                        lambda files, previous_map=None, named_only=False: seen.append(previous_map) or [])
    monkeypatch.setattr(ci, "base_journey_map", lambda root=ci.ROOT, base="HEAD^1": f"MAP AT {base}")
    monkeypatch.setattr(ci, "pull_request_files", lambda root=ci.ROOT: ["docs/readme.md"])
    ci.selection_for_event("pull_request")
    monkeypatch.setattr(ci, "pull_request_files", lambda root=ci.ROOT: [ci.JOURNEY_MAP])
    ci.selection_for_event("pull_request")
    # A push compares with the map at the commit it narrows from.
    monkeypatch.setattr(ci, "last_green_main", lambda root=ci.ROOT: "c" * 40)
    monkeypatch.setattr(ci, "files_since", lambda base, root=ci.ROOT: [ci.JOURNEY_MAP])
    ci.selection_for_event("push")
    assert seen == [None, "MAP AT HEAD^1", "MAP AT " + "c" * 40]


def _main_history(tmp_path):
    """main with three commits; returns (repo, [first, second, third])."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    commits = []
    for name in ("one.txt", "two.txt", "three.txt"):
        (repo / name).write_text(name)
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", name)
        commits.append(subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True,
                                      capture_output=True, text=True).stdout.strip())
    return repo, commits


def test_a_push_runs_what_changed_since_the_last_commit_main_suite_passed_on(tmp_path, monkeypatch):
    from scripts.ci import proven

    repo, (first, second, third) = _main_history(tmp_path)
    assert ci.files_since(first, repo) == ["three.txt", "two.txt"]
    assert ci.files_since("f" * 40, repo) is None
    monkeypatch.setattr(proven, "environment", lambda: ("o/r", "token"))
    # The nearest green ancestor wins; HEAD itself and commits not in this history never do.
    monkeypatch.setattr(proven, "green_main_commits", lambda *where: [third, "e" * 40, second, first])
    assert ci.last_green_main(repo) == second
    # In whatever order the runs are listed.
    monkeypatch.setattr(proven, "green_main_commits", lambda *where: [first, "e" * 40, second, third])
    assert ci.last_green_main(repo) == second
    monkeypatch.setattr(proven, "green_main_commits", lambda *where: [third, "e" * 40])
    assert ci.last_green_main(repo) is None
    monkeypatch.setattr(proven, "green_main_commits", lambda *where: 1 / 0)
    assert ci.last_green_main(repo) is None
    # Off a push to main nothing is looked up at all.
    monkeypatch.setattr(proven, "environment", lambda: None)
    monkeypatch.setattr(proven, "green_main_commits", lambda *where: pytest.fail("must not ask"))
    assert ci.last_green_main(repo) is None

    seen = []
    monkeypatch.setattr(ci, "select_journeys",
                        lambda files, previous_map=None, named_only=False: seen.append((files, named_only)) or [NAMES[0]])
    monkeypatch.setattr(ci, "last_green_main", lambda root=ci.ROOT: first)
    only, why = ci.selection_for_event("push", repo)
    assert only == [NAMES[0]] and seen == [(["three.txt", "two.txt"], False)] and first[:12] in why
    # No green base, or a base whose diff cannot be read: every journey.
    monkeypatch.setattr(ci, "last_green_main", lambda root=ci.ROOT: "f" * 40)
    assert ci.selection_for_event("push", repo)[0] is None
    monkeypatch.setattr(ci, "last_green_main", lambda root=ci.ROOT: None)
    assert ci.selection_for_event("push", repo)[0] is None
    assert len(seen) == 1


def test_a_pull_request_runs_only_what_a_rule_names_and_main_runs_the_rest(monkeypatch):
    harness, unmapped = "frontend/tests/journeys/runner.mjs", "frontend/src/lib/__no_rule_covers_this__.ts"
    journey = f"frontend/tests/journeys/{NAMES[0]}"
    # The real selector: what runs everything in main's selection is left to main.
    assert ci.select_journeys([harness, unmapped]) is None
    assert ci.select_journeys([harness, unmapped], named_only=True) == []
    assert ci.select_journeys([harness, unmapped, journey], named_only=True) == [NAMES[0]]
    assert ci.select_journeys([ci.JOURNEY_MAP, journey], named_only=True) == [NAMES[0]]

    seen = []
    monkeypatch.setattr(ci, "select_journeys",
                        lambda files, previous_map=None, named_only=False: seen.append(named_only) or [NAMES[0]])
    monkeypatch.setattr(ci, "pull_request_files", lambda root=ci.ROOT: [harness])
    only, why = ci.selection_for_event("pull_request")
    assert only == [NAMES[0]] and "the run on main after the merge adds" in why
    assert seen == [True]
    # A diff that cannot be read still runs everything.
    monkeypatch.setattr(ci, "pull_request_files", lambda root=ci.ROOT: None)
    assert ci.selection_for_event("pull_request")[0] is None
    # The push to main after the merge selects in full.
    monkeypatch.setattr(ci, "last_green_main", lambda root=ci.ROOT: "c" * 40)
    monkeypatch.setattr(ci, "files_since", lambda base, root=ci.ROOT: [harness])
    ci.selection_for_event("push")
    assert seen == [True, False]


def test_a_selection_key_names_exactly_the_journeys_chosen():
    assert ci.selection_key(None) == "all"
    one = ci.selection_key([NAMES[0], NAMES[3]])
    assert one == ci.selection_key([NAMES[3], NAMES[0]]) and len(one) == 16
    assert len({one, ci.selection_key([NAMES[0]]), ci.selection_key([]), "all"}) == 4


def test_journeys_are_skipped_only_for_a_record_of_the_same_files_and_selection(tmp_path, monkeypatch, capsys):
    from scripts.ci import proven

    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")  # records are read on a push to main
    only = [NAMES[0], NAMES[3]]
    key = ci.selection_key(only, ci.phone_selection(only, []))
    monkeypatch.setattr(ci, "event_selection", lambda event: (only, "test", []))
    monkeypatch.setattr(proven, "head_tree", lambda root=ci.ROOT: "t" * 40)
    asked, said = [], []

    def shards(records, where=("o/r", "token")):
        asked.clear()
        monkeypatch.setattr(proven, "environment", lambda: where)
        monkeypatch.setattr(proven, "exists", lambda name, *rest, area, tree: asked.append(name) or (area == "journeys" and tree == "t" * 40 and name in records))
        assert ci.main(["matrix"]) == 0
        printed = capsys.readouterr()
        lines = printed.out.splitlines()
        said.append(printed.err)
        assert lines[2] == f"key={key}" and lines[0] != "only="
        return json.loads(lines[1].split("=", 1)[1])

    mine, whole = f"proven-journeys-{'t' * 40}-{key}", f"proven-journeys-{'t' * 40}-all"
    assert shards({mine}) == [] and asked == [mine]
    # A pull request that passed every journey on these files covers any selection.
    assert shards({whole}) == [] and asked == [mine, whole]
    assert len(shards({f"proven-journeys-{'u' * 40}-{key}", "proven-journeys-" + "t" * 40})) == 2
    # Not a push to main: the records are not even read.
    assert len(shards({mine}, where=None)) == 2 and asked == []
    assert "a pull request already passed them" in said[0]
    monkeypatch.setattr(proven, "exists", lambda name, *rest, area, tree: 1 / 0)
    assert ci.main(["matrix"]) == 0
    assert len(json.loads(capsys.readouterr().out.splitlines()[1].split("=", 1)[1])) == 2


def test_base_map_is_read_from_the_merge_commits_first_parent(tmp_path):
    repo = _merge_checkout(tmp_path)
    assert ci.base_journey_map(repo) is None  # the base has no map
    target = repo / ci.JOURNEY_MAP
    target.parent.mkdir(parents=True)
    _git(repo, "checkout", "-q", "-b", "with-map", "HEAD^1")
    target.write_text('{"all": [], "rules": []}')
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base map")
    _git(repo, "checkout", "-q", "-b", "edits-map")
    target.write_text('{"all": [], "rules": [], "edited": true}')
    _git(repo, "commit", "-q", "-am", "edit map")
    _git(repo, "checkout", "-q", "with-map")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge", "edits-map")
    assert json.loads(ci.base_journey_map(repo)) == {"all": [], "rules": []}
    _git(repo, "checkout", "-q", "-b", "broken", "HEAD^1")
    target.write_text("not json")
    _git(repo, "commit", "-q", "-am", "broken base map")
    _git(repo, "checkout", "-q", "-b", "fixes")
    target.write_text('{"all": [], "rules": []}')
    _git(repo, "commit", "-q", "-am", "fix")
    _git(repo, "checkout", "-q", "broken")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge", "fixes")
    assert ci.base_journey_map(repo) is None


@pytest.mark.parametrize("answer", [
    "not json", "{}", json.dumps({"all": True, "journeys": []}),
    json.dumps({"all": False, "journeys": ["__unknown_journey__"]}),
    json.dumps({"all": False, "journeys": "chat"}), json.dumps({"journeys": []}),
])
def test_an_unusable_selector_answer_runs_every_journey(answer, tmp_path):
    selector = tmp_path / "selector.mjs"
    selector.write_text(f"console.log({json.dumps(answer)});\n")
    assert ci.select_journeys(["docs/readme.md"], selector) is None
    failing = tmp_path / "failing.mjs"
    failing.write_text('console.log(JSON.stringify({ all: false, journeys: [] })); process.exit(2);\n')
    assert ci.select_journeys(["docs/readme.md"], failing) is None
    assert ci.select_journeys(["docs/readme.md"], tmp_path / "missing.mjs") is None


def test_only_values_round_trip_and_reject_unknown_names():
    assert ci.parse_only(None) is None and ci.parse_only("*") is None
    assert ci.parse_only("") == []
    short = NAMES[1].removesuffix(ci.SUFFIX)
    assert ci.parse_only(f"{short}, {NAMES[0]},{short}") == sorted({NAMES[0], NAMES[1]})
    with pytest.raises(ValueError, match="__unknown_journey__"):
        ci.parse_only("__unknown_journey__")


def test_a_selection_is_split_exactly_and_the_shards_repeat_it():
    only = [NAMES[0], NAMES[3], NAMES[5]]
    buckets = ci.plan(ci.HOSTED_SHARDS, only=only)
    assert len(buckets) == ci.HOSTED_SHARDS
    assert sorted(name for bucket in buckets for name in bucket) == sorted(only)
    assert buckets == ci.plan(ci.HOSTED_SHARDS, only=list(reversed(only)))  # each shard recomputes it
    assert ci.plan(ci.HOSTED_SHARDS, only=[]) == [[] for _ in range(ci.HOSTED_SHARDS)]


@pytest.mark.parametrize("event", ["push", "pull_request"])
@pytest.mark.parametrize(("only", "expected_only", "count"), [
    (None, "*", ci.HOSTED_SHARDS), ([], "", 0), ([NAMES[0], NAMES[3]], None, 2),
])
def test_matrix_prints_exactly_the_six_step_outputs(only, expected_only, count, event, monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setenv("GITHUB_EVENT_NAME", event)
    monkeypatch.setattr(ci, "event_selection", lambda event: (only, "test", []))
    monkeypatch.setattr(ci, "already_proven", lambda key: None)
    assert ci.main(["matrix"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert [line.split("=", 1)[0] for line in lines] == ["only", "shards", "key", "parts", "phone_shards", "phone"]
    phone = ci.phone_selection(only, [])
    assert lines[2] == f"key={ci.selection_key(only, phone)}"
    # The phone app shards are exactly the plan's, numbered from 1.
    plan = ci.parse_phone(lines[5].split("=", 1)[1])
    assert plan == ci.phone_plan(phone)
    assert json.loads(lines[4].split("=", 1)[1]) == list(range(1, len(plan) + 1))
    assert " " not in lines[4] and " " not in lines[5]
    shown, shards = lines[0].split("=", 1)[1], json.loads(lines[1].split("=", 1)[1])
    parts = ci.parse_parts(lines[3].split("=", 1)[1])
    if expected_only is None:
        expected_only = ",".join(name.removesuffix(ci.SUFFIX) for name in only)
    assert shown == expected_only
    assert ci.parse_only(shown) == only
    assert " " not in lines[1] and " " not in lines[3]
    # The shards a job starts for are exactly those the same selection and parts give a file.
    buckets = ci.plan(ci.HOSTED_SHARDS) if only is None else ci.plan(ci.HOSTED_SHARDS, only=only, parts=parts)
    assert shards == [index for index, bucket in enumerate(buckets, 1) if bucket]
    if event == "push" or not only:
        # Main never splits, and an empty selection (S1) starts nothing.
        assert parts == {} and len(shards) == count


def _heaviest(monkeypatch, tmp_path):
    """No journey is heavy enough to split any more: weigh the one with the most cases as if it were."""
    name = max(NAMES, key=lambda n: (len(ci.case_ids(ci.JOURNEYS / n)), n))
    data = json.loads(ci.WEIGHTS.read_text())
    data["seconds"][name] = ci.PART_SECONDS * 3
    data["case_counts"][name] = len(ci.case_ids(ci.JOURNEYS / name))
    weights = tmp_path / "journey_weights.json"
    weights.write_text(json.dumps(data))
    monkeypatch.setattr(ci, "WEIGHTS", weights)
    return name


@pytest.mark.parametrize("event", ["push", "pull_request"])
def test_only_a_pull_request_splits_a_heavy_selected_file(event, monkeypatch, capsys, tmp_path):
    """A main push that selects one heavy file runs it whole (refresh-weights measures those)."""
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setenv("GITHUB_EVENT_NAME", event)
    heavy = _heaviest(monkeypatch, tmp_path)
    monkeypatch.setattr(ci, "event_selection", lambda event: ([heavy], "test", []))
    monkeypatch.setattr(ci, "already_proven", lambda key: None)
    assert ci.main(["matrix"]) == 0
    lines = capsys.readouterr().out.splitlines()
    parts = ci.parse_parts(lines[3].split("=", 1)[1])
    shards = json.loads(lines[1].split("=", 1)[1])
    if event == "push":
        assert parts == {} and len(shards) == 1
        return
    assert len(parts) >= 2 and len(shards) == len(parts)
    # Every case of the file exactly once, as the matrix job listed it.
    assert sorted(id for ids in parts.values() for id in ids) == sorted(ci.case_ids(ci.JOURNEYS / heavy))
    buckets = ci.plan(ci.HOSTED_SHARDS, weights_path=ci.WEIGHTS, only=[heavy], parts=parts)
    assert sorted(entry for bucket in buckets for entry in bucket) == sorted(parts)
    assert all(len(bucket) <= 1 for bucket in buckets)


def test_an_empty_selection_plans_nothing_from_the_command_line(capsys):
    assert ci.main(["plan", "--shards", "19", "--only", ""]) == 0
    assert json.loads(capsys.readouterr().out) == [[] for _ in range(19)]
    assert ci.main(["plan", "--shards", "19", "--only", "", "--parts", "{}"]) == 0
    assert json.loads(capsys.readouterr().out) == [[] for _ in range(19)]


def test_phone_app_journeys_are_those_whose_code_reads_the_flag():
    phone = ci.phone_journeys()
    # Its own code, and through a shared module (lib/stop-queue.mjs).
    assert {"rewind-transcript.journey.mjs", "stop-with-queued-messages.journey.mjs"} <= set(phone)
    # Names the flag only in a screenshot path: it has no phone app cases.
    assert "update-runtime.journey.mjs" not in phone
    assert all(ci.READS_MOBILE_SHELL in "".join((ci.ROOT / module).read_text() for module in modules)
               for name, modules in ci.journey_modules().items() if name in phone)


def test_phone_app_journeys_follow_the_selection_unless_the_phone_app_changed():
    every = ci.phone_journeys()
    other = next(name for name in NAMES if name not in every)
    assert ci.phone_selection(None, ["docs/readme.md"]) == every
    assert ci.phone_selection([], None) == every  # changed files unknown: run them all
    assert ci.phone_selection([], ["mobile/src/App.svelte"]) == every
    assert ci.phone_selection([], ["frontend/src/app.css"]) == []
    assert ci.phone_selection([other, every[0]], ["frontend/src/app.css"]) == [every[0]]
    # The record key names the phone app journeys; without any it is unchanged.
    assert ci.selection_key([other], []) == ci.selection_key([other])
    assert ci.selection_key([other], [every[0]]) != ci.selection_key([other])


def test_the_phone_plan_runs_every_phone_width_case_once_in_balanced_shards():
    names = ci.phone_journeys()
    plan = ci.phone_plan(names)
    assert 1 <= len(plan) <= ci.PHONE_MAX_SHARDS and ci.parse_phone(json.dumps(plan)) == plan
    planned = [(name, id) for shard in plan for name, ids in shard.items() for id in ids]
    expected = [(name, id) for name in names for id in ci.phone_case_ids(ci.JOURNEYS / name)]
    assert sorted(planned) == sorted(expected) and len(set(planned)) == len(planned)
    assert all(any(variant in id for variant in ci.PHONE_VARIANTS) for _, id in planned)
    # The phone app's own cases (listed only with the flag) are included.
    assert any(id.startswith("native-") for _, id in planned)
    data = json.loads(ci.WEIGHTS.read_text())

    def seconds(name):
        if name in data["seconds"] and data["case_counts"].get(name):
            return data["seconds"][name] / data["case_counts"][name]
        return data["seconds_per_case"]
    loads = [sum(seconds(name) * len(ids) for name, ids in shard.items()) for shard in plan]
    # Cut by case: no shard is more than one case's cost over an even share.
    assert max(loads) - sum(loads) / len(loads) <= max(seconds(name) for name in names)
    assert ci.phone_plan([]) == []


def test_a_journey_whose_phone_cases_cannot_be_listed_still_runs_whole(monkeypatch):
    listed = ci.phone_case_ids
    # A journey that reads the flag but lists no phone-width case is in no shard.
    names = [name for name in ci.phone_journeys() if listed(ci.JOURNEYS / name)][:3]

    def listing(path, timeout=60):
        if path.name == names[1]:
            raise subprocess.TimeoutExpired(["node", str(path)], 60)
        return listed(path)
    monkeypatch.setattr(ci, "phone_case_ids", listing)
    plan = ci.phone_plan(names)
    # In exactly one shard, with no ids: that shard lists it (parse_phone accepts it).
    assert [shard[names[1]] for shard in plan if names[1] in shard] == [ci.LIST_WHEN_RUN]
    assert ci.parse_phone(json.dumps(plan)) == plan
    planned = {name for shard in plan for name in shard}
    assert planned == set(names)


def test_hung_phone_listings_share_one_deadline(monkeypatch):
    names = ci.phone_journeys()
    now, asked = [0.0], []

    def hangs(path, timeout=60):
        asked.append(timeout)
        now[0] += timeout
        raise ValueError(f"Cannot read case count for {path.name}: --list failed")
    monkeypatch.setattr(ci, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(ci, "phone_case_ids", hangs)
    plan = ci.phone_plan(names)
    # The first hang spends the whole budget; the rest are left to their shards.
    assert asked == [ci.PHONE_LIST_SECONDS] and now[0] == ci.PHONE_LIST_SECONDS
    assert sorted(name for shard in plan for name, ids in shard.items() if ids == ci.LIST_WHEN_RUN) == sorted(names)
    assert ci.parse_phone(json.dumps(plan)) == plan
