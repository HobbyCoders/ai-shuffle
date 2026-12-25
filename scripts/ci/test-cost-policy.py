"""CI policy: fast local push checks, one CI workflow on standard free runners.

Publishing still requires explicit dispatch or an attested local full pass.
One workflow (ci.yml) checks every pull request and every push to main, and
starts only the areas whose files changed since they last passed
(scripts/ci/plan.py); the area workflows it calls have no trigger of their own
besides a manual run. None of them reads a secret or publishes. Android's
release-only steps stay owner-gated. UI journeys run whole on main; a pull
request runs the ones its changed files need.
"""
from pathlib import Path
import json
import re
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github/workflows"
# The area workflows ci.yml calls: no pull request or push starts them directly.
CALLED = {
    "ci-backend.yml", "ci-fluid.yml", "ci-frontend.yml", "desktop.yml",
    "desktop-source-checks.yml", "windows-suite.yml", "ci-instance-identity.yml",
    "ci-artifact-policy.yml", "ci-browser-workspace.yml", "container-postgres.yml",
}
ANDROID = {"android.yml", "ci-android-minified.yml"}
# The only workflows that may start without a person dispatching them.
AUTOMATIC = {
    # The nightly: 12:00 AM New York time or the owner's dispatch, never a merge.
    "desktop-source.yml": {"schedule", "workflow_dispatch"},
    "ci.yml": {"pull_request", "push", "schedule", "workflow_dispatch"},
    "android-webview-cache.yml": {"push", "schedule", "workflow_dispatch"},
    "runtime-overlay-acceptance.yml": {"pull_request", "workflow_dispatch"},
}
DAILY_OR_MANUAL = "${{ github.event_name == 'schedule' && '-daily' || github.event_name == 'workflow_dispatch' && '-manual' || '' }}"
# Linux jobs pin the image: ubuntu-latest moved to 26.04, which lacks the
# preinstalled PostgreSQL 16 the backend jobs use. Moving on is deliberate.
LINUX_RUNNER = "ubuntu-24.04"
RECORD_PASS = "./.github/workflows/record-pass.yml"
FORBIDDEN = {"pull_request", "pull_request_target", "merge_group", "schedule", "workflow_run",
             "check_run", "check_suite", "issue_comment", "pull_request_review"}


def workflow(name):
    return yaml.load((WORKFLOWS / name).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def expression(text, github):
    """Evaluate one `${{ }}` of ==, &&, ||, parentheses, literals, github.* and format()."""
    body = text.strip()
    assert body.startswith("${{") and body.endswith("}}"), text
    body = body[3:-2]
    tokens = re.findall(r"'[^']*'|&&|\|\||==|[(),]|[A-Za-z_][\w.-]*", body)
    assert "".join(tokens) == "".join(body.split()), body

    def look(path):
        value = {"github": github}
        for part in path.split("."):
            value = value.get(part) if isinstance(value, dict) else None
        return value

    words = {"&&": " and ", "||": " or ", "format": "fmt"}
    python = "".join(words.get(t) or (f"look({t!r})" if t.startswith("github") else t) for t in tokens)
    return eval(python, {"look": look, "fmt": lambda f, *args: f.format(*args)})


def triggers(config):
    on = config["on"]
    if isinstance(on, str):
        return {on}
    return set(on)


class CostPolicyTests(unittest.TestCase):
    def test_only_pr_checks_and_attested_publication_run_automatically(self):
        names = sorted(path.name for path in WORKFLOWS.glob("*.yml"))
        self.assertGreater(len(names), 10)
        for name in names:
            with self.subTest(workflow=name):
                found = triggers(workflow(name))
                self.assertFalse((found - AUTOMATIC.get(name, set())) & FORBIDDEN,
                                 f"{name} starts on forbidden events")
                if name in AUTOMATIC:
                    self.assertEqual(found, AUTOMATIC[name])
                else:
                    self.assertLessEqual(found, {"workflow_dispatch", "workflow_call"},
                                         f"{name} must be manual or called by a release")

    def test_one_workflow_checks_every_pull_request_and_calls_the_rest(self):
        config = workflow("ci.yml")
        # Unfiltered: the plan decides what runs, and one check answers for every pull request.
        self.assertEqual(config["on"]["pull_request"], "")
        self.assertEqual(config["on"]["push"], {"branches": ["main"]})
        self.assertEqual(config["permissions"], {"contents": "read"})
        self.assertEqual(config["concurrency"], {
            "group": "ci-${{ github.event.pull_request.number || github.ref }}" + DAILY_OR_MANUAL,
            # A newer push replaces a pull request's run; runs on main each finish.
            "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
        })
        text = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
        for forbidden in ("secrets", "pull_request_target", ".draft"):
            self.assertNotIn(forbidden, text)
        called = {job["uses"].rsplit("/", 1)[1] for job in config["jobs"].values() if "uses" in job}
        self.assertEqual(called, CALLED | ANDROID | {"source-ui-bundle.yml"})
        for name in sorted(CALLED | ANDROID):
            with self.subTest(workflow=name):
                self.assertEqual(triggers(workflow(name)), {"workflow_dispatch", "workflow_call"})

    def test_called_suites_are_read_only_and_cancel_superseded_runs(self):
        for name in sorted(CALLED):
            config = workflow(name)
            text = (WORKFLOWS / name).read_text(encoding="utf-8")
            with self.subTest(workflow=name):
                self.assertEqual(config["permissions"], {"contents": "read"})
                self.assertEqual(config["concurrency"], {
                    "group": name[:-4] + "-${{ github.event.pull_request.number || github.ref }}" + DAILY_OR_MANUAL,
                    "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
                })
                for forbidden in ("secrets.", "pull_request_target", ".draft", "secrets: inherit"):
                    self.assertNotIn(forbidden, text)
                for key, job in config["jobs"].items():
                    if job.get("uses") == RECORD_PASS:
                        # Only the UI journeys keep a record of their own; ci.yml records the rest.
                        self.assertEqual((name, key), ("ci-frontend.yml", "record-journeys"))
                        self.assertEqual(set(job), {"needs", "if", "uses", "with"})
                        self.assertIn("github.event_name == 'pull_request'", job["if"])
                        continue
                    # Only the journey selection reads earlier runs and pass records.
                    allowed = ({"contents": "read", "actions": "read", "pull-requests": "read"}
                               if (name, key) == ("ci-frontend.yml", "journey-plan") else {"contents": "read"})
                    self.assertEqual(job.get("permissions", {"contents": "read"}), allowed)
                    runner = job.get("runs-on")
                    if runner == "${{ matrix.os }}":
                        self.assertEqual(job["strategy"]["matrix"]["os"],
                            "${{ fromJSON((github.event_name == 'pull_request' || inputs.main_suite == true) && "
                            "'[\"windows-latest\"]' || '[\"windows-latest\", \"macos-latest\"]') }}")
                    else:
                        self.assertIn(runner, {LINUX_RUNNER, "windows-latest"})

    def test_android_native_checks_run_from_ci_on_free_runners(self):
        config = workflow("android.yml")
        self.assertEqual(config["permissions"], {"contents": "read"})
        self.assertEqual(config["concurrency"], {
            "group": "android-${{ github.workflow }}-${{ github.event.pull_request.number || github.ref }}" + DAILY_OR_MANUAL,
            "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
        })
        self.assertEqual(set(config["jobs"]), {"build", "android-ui", "publish"})
        for name in ("build", "android-ui"):
            job = config["jobs"][name]
            self.assertNotIn("if", job)  # Includes drafts and forks.
            self.assertEqual(job.get("permissions", config["permissions"]), {"contents": "read"})
        for job in config["jobs"].values():
            self.assertEqual(job["runs-on"], LINUX_RUNNER)
        # Each API level runs as four parts on four standard runners, not one larger runner.
        legs = config["jobs"]["android-ui"]["strategy"]["matrix"]["include"]
        self.assertEqual([(leg["api"], leg["part"]) for leg in legs],
                         [(api, part) for api in ("34", "36") for part in ("1", "2", "3", "4")])
        # ci.yml calls it with no input, so it can only build and test.
        inputs = config["on"]["workflow_call"]["inputs"]
        self.assertEqual(inputs["publish_download"]["default"], "false")
        self.assertEqual(inputs["release_tag"]["default"], "")
        self.assertNotIn("required", inputs["release_tag"])
        self.assertNotIn("with", workflow("ci.yml")["jobs"]["android"])

    def test_both_android_areas_run_when_what_the_apk_is_built_from_changes(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("cost_policy_plan", ROOT / "scripts/ci/plan.py")
        plan = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(plan)
        for area, own in (("android", "android.yml"), ("android-minified", "ci-android-minified.yml")):
            with self.subTest(area=area):
                for path in ("android/app/build.gradle.kts", "mobile/src/App.svelte", "frontend/package-lock.json",
                             f".github/workflows/{own}", ".github/workflows/ci.yml", "scripts/ci/plan.py"):
                    self.assertTrue(plan.reads(area, path), path)
                # The server and the desktop app are not in the APK.
                for path in ("app/main.py", "fluid/fluid/engine.py", "desktop/main.js", "docs/ci/pr-checks.md",
                             "tests/scripts/test_main_gate.py"):
                    self.assertFalse(plan.reads(area, path), path)

    def test_minified_android_smoke_stays_read_only(self):
        name = "ci-android-minified.yml"
        config = workflow(name)
        self.assertEqual(config["permissions"], {"contents": "read"})
        self.assertEqual(config["concurrency"], {
            "group": name[:-4] + "-${{ github.event.pull_request.number || github.ref }}" + DAILY_OR_MANUAL,
            "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
        })
        text = (WORKFLOWS / name).read_text(encoding="utf-8")
        for forbidden in ("secrets.", "pull_request_target", ".draft", "secrets: inherit"):
            self.assertNotIn(forbidden, text)
        for job in config["jobs"].values():
            self.assertNotIn("if", job)  # Includes drafts and forks.
            self.assertEqual(job.get("permissions", {"contents": "read"}), {"contents": "read"})
            self.assertEqual(job["runs-on"], LINUX_RUNNER)

    def test_ui_journeys_run_whole_off_pull_requests_and_skip_only_on_an_empty_selection(self):
        jobs = workflow("ci-frontend.yml")["jobs"]
        plan, journeys, gate = jobs["journey-plan"], jobs["journeys"], jobs["javascript"]
        for forbidden in ("if", "continue-on-error"):
            self.assertNotIn(forbidden, plan)
        self.assertEqual(plan["outputs"], {"only": "${{ steps.select.outputs.only }}",
                                           "shards": "${{ steps.select.outputs.shards }}",
                                           "key": "${{ steps.select.outputs.key }}",
                                           "parts": "${{ steps.select.outputs.parts }}",
                                           "phone": "${{ steps.select.outputs.phone }}",
                                           "phone_shards": "${{ steps.select.outputs.phone_shards }}"})
        # Reads earlier CI runs, pass records and the merged pull request; never writes.
        self.assertEqual(plan["permissions"], {"contents": "read", "actions": "read", "pull-requests": "read"})
        # The last two steps only name the selections for CI's gate (main_gate.py).
        checkout, select, shown, phone_shown = plan["steps"]
        self.assertEqual(shown, {"name": "Selected UI journey shards: ${{ steps.select.outputs.shards }}",
                                 "run": "true"})
        self.assertEqual(phone_shown, {"name": "Selected phone journey shards: ${{ steps.select.outputs.phone_shards }}",
                                       "run": "true"})
        # A pull request needs the merge commit's parents; a push the history
        # back to the last commit CI passed on.
        self.assertEqual(checkout["with"], {"fetch-depth": "${{ github.event_name == 'pull_request' && 2 || 0 }}"})
        self.assertEqual(select["env"], {"GH_TOKEN": "${{ github.token }}"})
        self.assertEqual(select["run"], 'python3 -m scripts.devloop.ci matrix --shards 8 >> "$GITHUB_OUTPUT"')
        for step in plan["steps"]:
            for forbidden in ("if", "continue-on-error", "shell"):
                self.assertNotIn(forbidden, step)
        self.assertEqual(journeys["needs"], "journey-plan")
        self.assertEqual(journeys["if"], "needs.journey-plan.outputs.shards != '[]'")
        self.assertNotIn("continue-on-error", journeys)
        self.assertEqual(journeys["strategy"]["matrix"]["shard"],
                         "${{ fromJSON(needs.journey-plan.outputs.shards) }}")
        # Split parts reach the shards only on a pull request; every other event runs whole files.
        self.assertEqual(journeys["env"], {
            "JOURNEY_SELECTION": "${{ needs.journey-plan.outputs.only }}",
            "JOURNEY_PARTS": "${{ github.event_name == 'pull_request' && needs.journey-plan.outputs.parts || '{}' }}",
        })
        for step in journeys["steps"]:
            if "scripts.devloop.ci" in step.get("run", ""):
                self.assertIn('--parts "$JOURNEY_PARTS"', step["run"])
        # The phone app's shards run beside the desktop ones, chosen by the same plan job.
        phone = jobs["phone-journeys"]
        self.assertEqual(phone["needs"], "journey-plan")
        self.assertEqual(phone["if"], "needs.journey-plan.outputs.phone_shards != '[]'")
        self.assertNotIn("continue-on-error", phone)
        self.assertEqual(phone["strategy"]["matrix"]["shard"],
                         "${{ fromJSON(needs.journey-plan.outputs.phone_shards) }}")
        runs = [step["run"] for step in phone["steps"] if "scripts.devloop.ci journeys" in step.get("run", "")]
        self.assertEqual(len(runs), 1)
        self.assertIn('--phone "$PHONE_PLAN"', runs[0])
        self.assertFalse(any("SHUFFLE_SKIP_MOBILE_UI" in (step.get("env") or {}) for step in phone["steps"]))
        # The generation journeys run the real Node worker, which starts from tools/dist.
        for job in (journeys, phone):
            builds = [step["if"] for step in job["steps"] if "npm run build --prefix tools" in step.get("run", "")]
            self.assertEqual(builds, ["contains(steps.plan.outputs.files, 'generation-')"])
        self.assertLessEqual({"journey-plan", "journeys", "phone-journeys"}, set(gate["needs"]))
        check = gate["steps"][0]["run"]
        expected = json.loads(check.split("const expected = ", 1)[1].split(";", 1)[0])
        self.assertLessEqual({"journey-plan", "journeys", "phone-journeys"}, set(expected))
        self.assertIn("const noJourneys = plan.result === 'success' && plan.outputs?.shards === '[]';", check)
        self.assertIn("const noPhoneJourneys = plan.result === 'success' && plan.outputs?.phone_shards === '[]';", check)
        # The other checks skip only when CI found a recorded pass for them.
        self.assertIn("const proven = process.env.CHECKS_PROVEN === 'true';", check)
        self.assertIn("const skipped = name === 'journeys' ? noJourneys\n"
                      "    : name === 'phone-journeys' ? noPhoneJourneys : name !== 'journey-plan' && proven;",
                      check)
        self.assertIn("assert.equal(results[name].result, skipped ? 'skipped' : 'success', name);", check)
        self.assertEqual(check.count("'skipped'"), 1)
        self.assertEqual(gate["steps"][0]["env"]["CHECKS_PROVEN"], "${{ inputs.checks_proven }}")

    def test_stable_release_requires_explicit_dispatch(self):
        self.assertEqual(triggers(workflow("release.yml")), {"workflow_dispatch"})
        self.assertEqual(workflow("desktop-source.yml")["on"]["schedule"],
                         [{"cron": "0 0 * * *", "timezone": "America/New_York"}])

    def test_no_pr_only_machinery_is_left(self):
        for path in sorted(WORKFLOWS.glob("*.yml")):
            text = path.read_text(encoding="utf-8")
            with self.subTest(workflow=path.name):
                for leftover in ("ci:full", "require-full-ci.py", "android-inputs.py", "paths-filter"):
                    self.assertNotIn(leftover, text)
        self.assertFalse((ROOT / "scripts/ci/require-full-ci.py").exists())

    def test_edge_publication_waits_for_the_owner_local_pass(self):
        config = workflow("desktop-source.yml")
        self.assertEqual(set(config["on"]), {"schedule", "workflow_dispatch"})
        # A started publish is never cancelled; a newer trigger replaces only a waiting one.
        self.assertEqual(config["concurrency"]["cancel-in-progress"], "false")
        gate = config["jobs"]["gate"]
        # Only a run the gate accepts joins the shared group, so a skipped
        # trigger cannot drop a waiting publish.
        group = config["concurrency"]["group"]
        shared = f"${{{{ ({gate['if']}) && 'desktop-source' || format('desktop-source-skipped-{{0}}', github.run_id) }}}}"
        self.assertEqual(group.split(), shared.split())
        green_ci = {"status": "completed", "name": "CI", "conclusion": "success", "head_branch": "main",
                    "event": "push", "repository": {"full_name": "HobbyCoders/ai-shuffle"},
                    "head_repository": {"full_name": "HobbyCoders/ai-shuffle"}}
        main = {"repository": "HobbyCoders/ai-shuffle", "ref": "refs/heads/main", "run_id": "7"}
        owner = {"actor_id": "76577322", "actor": "owner", "triggering_actor": "owner"}
        cases = {
            "schedule": ({**main, "event_name": "schedule"}, "desktop-source"),
            "owner dispatch": ({**main, **owner, "event_name": "workflow_dispatch"}, "desktop-source"),
            # A merge's green CI run no longer starts a nightly.
            "green push CI": ({**main, "event_name": "workflow_run", "event": {"workflow_run": green_ci}},
                              "desktop-source-skipped-7"),
            "green dispatched CI": ({**main, "event_name": "workflow_run",
                                    "event": {"workflow_run": {**green_ci, "event": "workflow_dispatch"}}},
                                    "desktop-source-skipped-7"),
            "failed CI": ({**main, "event_name": "workflow_run",
                           "event": {"workflow_run": {**green_ci, "conclusion": "failure"}}}, "desktop-source-skipped-7"),
            "CI off main": ({**main, "event_name": "workflow_run",
                             "event": {"workflow_run": {**green_ci, "head_branch": "fix/x"}}}, "desktop-source-skipped-7"),
            "pull request CI": ({**main, "event_name": "workflow_run",
                                 "event": {"workflow_run": {**green_ci, "event": "pull_request"}}}, "desktop-source-skipped-7"),
            "fork CI": ({**main, "event_name": "workflow_run", "event": {"workflow_run": {
                **green_ci, "head_repository": {"full_name": "someone/ai-shuffle"}}}}, "desktop-source-skipped-7"),
            "other dispatcher": ({**main, "event_name": "workflow_dispatch", "actor_id": "1",
                                  "actor": "other", "triggering_actor": "other"}, "desktop-source-skipped-7"),
            "dispatch off main": ({**main, **owner, "event_name": "workflow_dispatch", "ref": "refs/heads/fix/x"},
                                  "desktop-source-skipped-7"),
        }
        for name, (github, expected) in cases.items():
            with self.subTest(trigger=name):
                self.assertEqual(expression(group, github), expected)
        for clause in ("github.event_name == 'schedule'", "github.ref == 'refs/heads/main'",
                       "github.actor_id == '76577322'", "github.triggering_actor == github.actor"):
            self.assertIn(clause, gate["if"])
        step = next(s for s in gate["steps"] if "edge_publication_gate.py" in s.get("run", ""))
        # Selection may choose an ancestor, but can only authorize a revision
        # through the owner's successful local attestation, never its label.
        self.assertEqual(step["run"], "python scripts/ci/edge_publication_gate.py --select")
        self.assertEqual(step["id"], "ci")
        self.assertEqual(gate["outputs"]["ready"], "${{ steps.ci.outputs.ready }}")
        self.assertEqual(gate["outputs"]["revision"], "${{ steps.ci.outputs.revision }}")
        import importlib.util
        spec = importlib.util.spec_from_file_location("cost_policy_gate", ROOT / "scripts/ci/edge_publication_gate.py")
        publication = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(publication)
        self.assertEqual(publication.CONTEXT, "local/full-suite")
        self.assertEqual(publication.OWNER_ID, "76577322")
        newer, ancestor = "a" * 40, "b" * 40
        def status(state, creator):
            return {"context": publication.CONTEXT, "state": state, "creator": {"id": creator}}
        statuses = {
            newer: [status("success", "7"), status("pending", publication.OWNER_ID)],
            ancestor: [status("success", publication.OWNER_ID)],
        }
        api = lambda endpoint: ({"workflow_runs": []} if endpoint.startswith("actions/")
                                else statuses[endpoint.split("/")[1]])
        self.assertEqual(publication.newest_attested(api, [newer, ancestor])[0], ancestor)
        statuses[ancestor] = [status("failure", publication.OWNER_ID)]
        self.assertIsNone(publication.newest_attested(api, [newer, ancestor])[0])
        statuses[newer] = [status("success", publication.OWNER_ID)]
        self.assertEqual(publication.newest_attested(api, [newer, ancestor])[0], newer)
        self.assertEqual(config["jobs"]["publish"]["needs"], ["gate", "ui"])
        self.assertEqual(config["jobs"]["ui"]["needs"], "gate")
        self.assertEqual(config["jobs"]["ui"]["permissions"], {"contents": "read"})
        condition = config["jobs"]["publish"]["if"]
        for clause in ("always()", "needs.gate.result == 'success'", "needs.gate.outputs.ready == 'true'",
                       "needs.ui.result == 'skipped'", "needs.ui.result == 'success'"):
            self.assertIn(clause, condition)
        self.assertIn("needs.gate.outputs.ui-reused != 'true'", config["jobs"]["ui"]["if"])
        self.assertNotIn("optional", config["jobs"]["ui"]["with"])

    def test_ios_macos_job_is_unsigned_and_bounded(self):
        config = workflow("ios.yml")
        self.assertEqual(triggers(config), {"workflow_dispatch"})
        self.assertEqual(config["permissions"], {"contents": "read"})
        job = config["jobs"]["simulator"]
        self.assertEqual(list(config["jobs"]), ["simulator"])
        self.assertLessEqual(int(job["timeout-minutes"]), 30)
        text = (WORKFLOWS / "ios.yml").read_text(encoding="utf-8")
        # Simulator-only CI: no signing material, no uploads, no publishing.
        for forbidden in ["secrets.", "environment:", "upload-artifact", "altool", "-exportArchive", "archive "]:
            self.assertNotIn(forbidden, text)
        self.assertIn("CODE_SIGNING_ALLOWED=NO", text)

    def test_journey_map_is_validated_by_javascript_contracts(self):
        jobs = workflow("ci-frontend.yml")["jobs"]
        job = jobs["contracts"]
        gate = jobs["javascript"]
        self.assertIn("contracts", gate["needs"])
        expected = json.loads(gate["steps"][0]["run"].split("const expected = ", 1)[1].split(";", 1)[0])
        self.assertIn("contracts", expected)
        # Skipped only when CI found a recorded pass for these files.
        self.assertEqual(job["if"], "inputs.checks_proven != true")
        self.assertNotIn("continue-on-error", job)
        self.assertNotIn("shell", job.get("defaults", {}).get("run", {}))
        step = next(step for step in job["steps"]
                    if step.get("name") == "Validate UI journey map")
        self.assertEqual(step["run"].splitlines(), [
            "node --test frontend/tests/journeys/select.test.mjs",
            "node frontend/tests/journeys/select.mjs --check",
        ])
        self.assertEqual(step.get("working-directory", job["defaults"]["run"]["working-directory"]), ".")
        self.assertNotIn("if", step)
        self.assertNotIn("continue-on-error", step)
        self.assertNotIn("shell", step)

    def test_manual_checks_use_standard_runners_and_keep_backend_parallelism(self):
        backend = workflow("ci-backend.yml")
        javascript = workflow("ci-frontend.yml")
        self.assertEqual(backend["on"]["workflow_dispatch"]["inputs"]["runner_cpus"]["default"], "2")
        self.assertEqual(javascript["on"]["workflow_dispatch"], "")
        shard = backend["jobs"]["backend-shard"]
        # Eight shards on every full run; a pull request may choose fewer (scripts/ci/backend_gate.py).
        self.assertEqual(shard["strategy"], {"fail-fast": "false",
                                             "matrix": {"shard": "${{ fromJSON(needs.backend-select.outputs.shards) }}"}})
        self.assertIn("FULL_SHARDS = 8\n", (ROOT / "scripts/ci/backend_test_map.py").read_text())
        self.assertEqual(backend["jobs"]["backend"]["name"], "Backend tests")
        self.assertEqual(backend["jobs"]["backend"]["if"], "always() && inputs.gated_by_caller != true")
        for config, key, timeout in [(backend, "backend-select", "10"), (backend, "backend-map", "10"),
                                     (backend, "backend-shard", "35"), (backend, "backend-contracts", "35"),
                                     (backend, "backend-security", "35"), (backend, "backend-postgres", "35"),
                                     (javascript, "frontend", "20")]:
            self.assertEqual(config["jobs"][key]["timeout-minutes"], timeout)
            self.assertEqual(config["jobs"][key]["runs-on"], LINUX_RUNNER)
        command = next(step["run"] for step in shard["steps"] if step.get("name") == "Run fast test subset")
        # One xdist worker per vCPU; backend_gate.py checks each receipt's count.
        self.assertIn('-n 4 ', command)
        self.assertIn("SHARD_WORKERS = 4\n", (ROOT / "scripts/ci/backend_gate.py").read_text())
        self.assertIn('-p scripts.ci.backend_shards', command)

    def test_public_app_workflows_use_standard_hosted_runners(self):
        # These workflows are moving to hobbycoders-cloud in a separate PR.
        private_cloud = {
            "deploy-hub.yml", "deploy-license.yml", "deploy-site.yml", "deploy-uptime.yml",
            "ci-license.yml", "ci-uptime.yml", "withdraw-release.yml",
        }
        allowed = {LINUX_RUNNER, "ubuntu-24.04-arm", "windows-latest", "macos-latest", "macos-14"}
        for path in sorted(WORKFLOWS.glob("*.yml")):
            if path.name in private_cloud:
                continue
            text = path.read_text(encoding="utf-8")
            with self.subTest(workflow=path.name):
                self.assertNotIn("blacksmith", text.lower())
                for job in workflow(path.name)["jobs"].values():
                    if "runs-on" not in job:  # Reusable workflow call.
                        continue
                    runner = job["runs-on"]
                    if runner == "${{ matrix.os }}":
                        matrix = job["strategy"]["matrix"]["os"]
                        if isinstance(matrix, list):
                            self.assertLessEqual(set(matrix), allowed)
                        else:
                            self.assertIn("fromJSON((github.event_name == 'pull_request' || inputs.main_suite == true)", matrix)
                    elif runner == "${{ matrix.runner }}":
                        matrix = job["strategy"]["matrix"]
                        self.assertEqual(set(matrix), {"include"},
                                         "matrix.runner support is include-only; axes create extra jobs")
                        entries = matrix["include"]
                        self.assertTrue(entries)
                        for entry in entries:
                            self.assertIn(entry["runner"], allowed)
                    else:
                        self.assertIn(runner, allowed)

    def test_linux_jobs_stay_on_the_pinned_image(self):
        # A floating label silently changes the image under every job.
        for path in sorted(WORKFLOWS.glob("*.yml")):
            with self.subTest(workflow=path.name):
                self.assertNotIn("ubuntu-latest", path.read_text(encoding="utf-8"))

    def test_runner_axis_cannot_hide_a_paid_job_behind_free_include_entries(self):
        config = workflow("runtime-overlay-acceptance.yml")
        config["jobs"]["acceptance"]["strategy"]["matrix"]["runner"] = ["macos-latest-xlarge"]
        original_workflow = workflow

        def mixed_matrix(name):
            return config if name == "runtime-overlay-acceptance.yml" else original_workflow(name)

        result = unittest.TestResult()
        guard = CostPolicyTests("test_public_app_workflows_use_standard_hosted_runners")
        with patch(f"{__name__}.workflow", side_effect=mixed_matrix):
            guard.run(result)
        self.assertEqual(result.testsRun, 1)
        self.assertFalse(result.errors)
        self.assertEqual(len(result.failures), 1, "Paid runner axis escaped the free-runner guard")

    def test_runtime_overlay_acceptance_is_path_scoped_and_non_publishing(self):
        config = workflow("runtime-overlay-acceptance.yml")
        self.assertEqual(config["on"]["pull_request"]["paths"], [
            ".github/workflows/runtime-overlay-acceptance.yml",
            "scripts/release/overlay_acceptance.py",
            "docker/update_contract.py",
        ])
        self.assertEqual(config["permissions"], {"contents": "read"})
        text = (WORKFLOWS / "runtime-overlay-acceptance.yml").read_text()
        self.assertNotIn("secrets.", text)
        self.assertNotIn("continue-on-error", text)
        job = config["jobs"]["acceptance"]
        self.assertEqual({entry["runner"] for entry in job["strategy"]["matrix"]["include"]},
                         {"ubuntu-24.04", "ubuntu-24.04-arm"})
        build = next(step for step in job["steps"]
                     if step.get("uses") == "docker/build-push-action@v6")
        self.assertEqual(build["with"]["push"], "false")

    def test_docker_jobs_use_branch_scoped_github_cache_and_verify_before_push(self):
        for name in ("build-branch.yml", "container-postgres.yml", "docker-publish.yml"):
            with self.subTest(workflow=name):
                jobs = workflow(name)["jobs"]
                job = jobs.get("build", jobs.get("container-postgres"))
                steps = job["steps"]
                setup = next(s for s in steps if s.get("uses") == "docker/setup-buildx-action@v3")
                self.assertNotIn("cache-key", setup.get("with", {}))
                build = next(s for s in steps if s.get("uses") == "docker/build-push-action@v6")
                options = build["with"]
                self.assertEqual(options["cache-from"], "type=gha,scope=Dockerfile")
                if name == "container-postgres.yml":
                    # Pull requests read main's cache; one group writes it elsewhere.
                    self.assertEqual(options["cache-to"],
                                     "${{ github.event_name != 'pull_request' && matrix.lane == 'install' "
                                     "&& 'type=gha,mode=max,scope=Dockerfile,ignore-error=true' || '' }}")
                    self.assertIn("install", job["strategy"]["matrix"]["lane"])
                else:
                    self.assertEqual(options["cache-to"], "type=gha,mode=max,scope=Dockerfile")
                self.assertEqual(options["load"], "true")
                self.assertEqual(options["push"], "false")
                self.assertEqual(options["platforms"], "linux/amd64")
                verify = next(i for i, s in enumerate(steps)
                              if "scripts/verify_container_postgres.py" in s.get("run", ""))
                self.assertGreater(verify, steps.index(build))
                if name != "container-postgres.yml":
                    command = ("python3 scripts/release/push_candidate.py" if name == "docker-publish.yml"
                               else 'docker push "$tag"')
                    push = next(i for i, s in enumerate(steps) if command in s.get("run", ""))
                    self.assertGreater(push, verify)
                    if name == "docker-publish.yml":
                        # Reuse skips build/push but still exercises the actual
                        # pulled container. Untagged candidates must verify too.
                        for step in (build, steps[push]):
                            self.assertEqual(step["if"], "inputs.image_digest == ''")
                        self.assertEqual(steps[verify]["if"],
                                         "startsWith(github.ref, 'refs/tags/') || inputs.release_tag != '' || inputs.candidate_tag != '' || inputs.image_digest != ''")
                self.assertNotIn("fstrim", (WORKFLOWS / name).read_text(encoding="utf-8"))

    def test_browser_diagnostics_are_failure_only_and_short_lived(self):
        steps = workflow("ci-browser-workspace.yml")["jobs"]["workspace"]["steps"]
        upload = next(step for step in steps if step.get("uses", "").startswith("actions/upload-artifact"))
        self.assertEqual(upload["if"], "failure()")
        self.assertEqual(upload["with"]["retention-days"], "3")

    def test_local_checks_cover_what_ci_used_to_run(self):
        import sys
        sys.path.insert(0, str(ROOT / "scripts"))
        import local_ci  # pyright: ignore[reportMissingImports]
        suites = {suite.name for suite in local_ci.SUITES}
        for name in ("backend", "fluid", "frontend", "mobile", "tools", "browser-mcp", "docs", "desktop",
                     "android-bridge", "android-play", "workflows", "update-reach"):
            self.assertIn(name, suites)
        self.assertNotIn("registry", suites, "the private registry has been retired")
        hook = (ROOT / ".githooks/pre-push").read_text(encoding="utf-8")
        self.assertIn("scripts/local_ci.py", hook)
        self.assertIn("pre-push", hook)


if __name__ == "__main__":
    unittest.main()
