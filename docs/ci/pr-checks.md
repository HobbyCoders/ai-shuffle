# Where tests run

Tests run on GitHub CI. The local push gate is the offline secret scan (plus the
update-reach check); it runs no test suites. One workflow, `ci.yml`, checks
every pull request (drafts and forks included), every push to `main`, and
everything once a day. A run checks the areas whose files changed and skips an
area whose files are unchanged since it last passed; a pull request also skips
the areas none of its files belong to
([What a run skips](#what-a-run-skips)). The backend reads the whole
repository, so it runs on every change, but a pull request's backend shards run
only the tests its change can reach
([Backend tests on a pull request](#backend-tests-on-a-pull-request)); main
runs every test after the merge. The run's one verdict is the `CI`
check: merge requires a green `CI` and review. Edge/nightly publication remains
separate: a `CI` pass on the exact main revision or the owner's local attested
full pass authorizes the read-only publication gate.

CI uses only free standard GitHub-hosted Linux and Windows runners.
The Docker runtime-overlay acceptance uses native `ubuntu-24.04` and
`ubuntu-24.04-arm` runners; the other workflows use `ubuntu-24.04` and
`windows-latest`. No larger/paid runners and no macOS PR jobs are used.
Linux jobs pin `ubuntu-24.04` rather than `ubuntu-latest`, because the newer
`ubuntu-26.04` image lacks the preinstalled PostgreSQL 16 the backend jobs use;
moving to a newer image is a deliberate change, not a silent label update.
macOS and iOS native checks remain manual. Docker uses the official Buildx and
build-push actions with branch-isolated GitHub Actions layer caching.

## Every pull request

`ci.yml` calls the workflows below. None of them has a `pull_request` trigger
of its own: each runs when `ci.yml` calls it, or on a manual dispatch, so a
push to a pull request starts one workflow run with one verdict. There are no
draft skips. Which of them a run starts depends on the files the change touches
([What a run skips](#what-a-run-skips)):

- `ci-backend.yml`: `backend-select`, then up to eight backend shards (all eight
  off pull requests), parallel real PostgreSQL/boot contracts, unconditional
  security checks and the stable fail-closed `Backend tests` gate.
- `ci-fluid.yml`: the complete fluid unit suite in its isolated environment
  (four pytest workers, one test file per worker),
  plus a real-Claude-CLI tool-output contract matrix (2.1.286, 2.1.308,
  2.1.314, 2.1.335). Each contract job fetches its versioned Linux CLI fixture from
  `downloads.claude.ai`, verifies the vendor manifest's checksum and size,
  and runs it with isolated configuration against a scripted local Messages
  API. This adds a network fixture fetch, not live provider calls or user
  credentials; it never installs or updates a production CLI. Each job also
  runs the Claude mod's hook tests (`claude_mod/tests/*.test.ts`) with that
  CLI's `claude plugin test` (skipped below 2.1.287, which never loads the mod).
- `ci-frontend.yml`: four full frontend Vitest shards, production build (including
  mobile postbuild), frontend/mobile typechecks, mobile tests, contracts/docs/audit,
  tools/WebCrypto vectors, Browser MCP, `Select UI journeys` with the
  `UI journeys (N/8)` shards it starts, the `Phone app journeys (N)` shards,
  and `Visual regression (4 viewports)`
  run in parallel. The stable `JavaScript package checks` aggregate requires
  every branch to succeed (the journeys may be skipped only when the selection
  succeeded and chose none), so the selected journeys and the visual comparison
  are required for merge (see
  [UI journeys and visual regression](#ui-journeys-and-visual-regression)).
- `desktop.yml`: desktop typecheck and unit tests; packaging stays manual.
- `desktop-source-checks.yml`: source-update protocol regressions.
- `windows-suite.yml`: four native desktop shards on PRs, with a fail-closed
  `Windows desktop` aggregate. Source-update recovery cases share an isolated
  fixture across nine duration-balanced files. Actual executed-file inventories
  must form an exact disjoint union; the aggregate reports runtime test counts
  and verifies the moved test-body snapshot. The full manual Windows matrix is
  unchanged (Internal tracking: #381). No assertions or failure behavior
  are weakened.
- `ci-instance-identity.yml`: native Windows identity contracts; macOS is manual only.
- `ci-artifact-policy.yml`: inexpensive artifact, runner and publication policy checks.
- `ci-browser-workspace.yml`: editor smoke plus independent `external`,
  `panel-demand` and `direct-page-demand` real Chromium/rendered-UI cases. Each
  retains breadcrumb and provisioned shadow-root auth-editor checks. The stable
  `Real browser workspace` aggregate requires smoke and all three cases.
- `container-postgres.yml`: candidate image lifecycle, isolation and install checks,
  without publishing or signing. This is broader than a small policy check but
  covers the production container path without requiring secrets. Three groups
  run at once, each on its own build of the image from the shared BuildKit
  cache: `Container checks (lifecycle)` (boot, UI, restart, backup and restore,
  PostgreSQL failure, identity and inherited environment), `Container checks
  (updater)` (the synthetic signed source update and its controlled restart)
  and `Container checks (install)` (Compose configuration, agent isolation and
  the buyer compose file). The gate requires all three. The updater group's
  image holds a placeholder page instead of the UI: that group's synthetic
  release builds the real UI itself, and the other two groups build it into
  their image. That group's supervisor also probes the app every 2 s instead of
  every 30 s, through a test-only setting; the same check in the release paths
  (`docker-publish.yml`, `build-branch.yml`) uses the real timing. Each group
  builds with the engine's own builder on the containerd image store, so the image needs no
  export and reload. Pull requests read main's cache and do not write it; main
  and the daily run write it, and a failed cache write does not fail the check.
  The release workflows still run both phases of `verify_container_postgres.py`
  (lifecycle and updater) in one job.
- `ci-android-minified.yml`: build the R8/resource-shrunk Play release bundle and
  test the non-debuggable `releaseSmoke` variant on API 34/36. Its fixture launcher
  and disposable signing are test-only; release keep rules are unchanged.
- `android.yml`: the broader **debug** instrumentation suite, as described below.
  Both Android workflows run only when the app shell or the phone UI changed
  since they last passed: a backend-only or web-UI-only change starts neither.
  Neither workflow publishes from `ci.yml` or needs publisher credentials.

`runtime-overlay-acceptance.yml` runs on PRs changing its workflow, the overlay
harness or the runtime contract, and supports manual dispatch. It builds
non-published amd64 and arm64 Docker images, checks signed activation, cold
restart and rollback with a throwaway key, and checks the real application
dependencies on the pinned candidate interpreter. It needs no signing secrets.

`ci-folder-confinement.yml` stays manual because it is macOS-only; Linux folder
confinement is already covered by CI Backend. Stable release authorization is unchanged.
`ci.yml` also runs four small jobs whatever changed: `policy`
(`ci-artifact-policy.yml`), `android-and-docs` (the Android download-bridge and
workflow-shell scripts and the docs-copy check; no emulator), `supply-chain`
(secret scan and dependency audits) and, on main only, `update-reach`.

In `ci.yml` the called workflows skip their own verdict jobs (`Backend tests`,
`JavaScript package checks`, `Windows desktop`, `Real browser workspace`); the
`CI` job applies the same rules, shard receipts included
(`scripts/ci/main_gate.py`). Those verdict jobs still run on a manual dispatch
of the workflow itself. `CI` is the only check the `main` ruleset requires.

A pull request's run does not stop at the first failure: every area finishes,
so one round shows every failure, and the areas that passed are recorded for
reuse on the same files. Backend and Windows reuse only records from a run
that finished on its first attempt and checked its shard receipts. On reruns,
GitHub can report an older receipt check as part of the new attempt, so those
records are not reused.

`ci.yml` groups concurrency by pull request (or ref): a newer push to a pull
request cancels its running checks. Permissions are `contents: read`, with
these exceptions: the `plan` and `javascript` jobs read Actions data; the `CI`
job may cancel its own run and, on a push to main, report journey issues; and
the `android` call is allowed `contents: write` because `android.yml` holds the
owner's publishing job, which never runs from `ci.yml`. None of the workflows
in the list above references secrets or requires private checkout access.
Fork PRs use the ordinary read-only `pull_request` context, never
`pull_request_target`, and leave no pass records.

### What a run skips

Each area of `ci.yml` lists the files its checks read (`AREAS` in
`scripts/ci/plan.py`). The area's key is a hash of exactly those files (path,
mode and content id) in the commit under test, so two commits that differ only
in other files share the key. When every job of an area finishes without a
failure, the `CI` job uploads a tiny artifact named `pass-<area>-<key>` (all
of them at once, in one step: `scripts/ci/record_passes.cjs`). The
`plan` job of a later run (the next push to the pull request, another pull
request, or main after the merge) finds the record and skips the area.

A pull request also skips an area none of whose files it changes: the `plan`
job reads the files that differ between main and the pull request's merge
commit and skips each area that reads none of them (`skipped: this pull
request changes none of its files` in its summary). Such a skip records
nothing. A push to main, the daily run and a manual run skip only on a pass
record, so a gap in an area's file list is caught on main after the merge. When
the plan cannot read the change (HEAD is not a two-parent merge, or git fails)
it skips nothing this way.

| Area | Runs when these changed since it last passed |
| --- | --- |
| `backend` | anything: its tests read sources all over the repository |
| `javascript-checks` (every `ci-frontend.yml` job but the journeys) | `frontend/`, `mobile/`, `tools/`, `browser-mcp/`, the docs content, and the backend files those tests read (transcript views, the API contract, the connector catalog, shared fixtures) |
| `fluid` | `fluid/`, the scripts its tests and workflow load (the fake provider wire, the CLI fixture fetcher, the shared scratch helper and the compaction benchmark script; not the rest of `scripts/`), and the app's scratch-folder module its test setup loads |
| `windows`, `desktop`, `desktop-source` | anything but prose, the UI's own source (`frontend/src/`, `frontend/tests/`, `mobile/src/`), `ios/` and `android/` (except `android/ci/`) |
| `browser-workspace` | `browser-mcp/`, `frontend/`, `app/`, `fluid/`, `desktop/`, `docker/`, `scripts/`, the Python pins, its one test and the helpers every test loads |
| `container` | what the image is built from and started with: not prose, the UI's own source, tests, other workflows, `android/`, `ios/` or `desktop/`. Of those it still reads the buyer's install files (`docs/install/compose/`), its UI smoke script and the setup wizard that script walks (`SETUP_UI` in `scripts/ci/plan.py`) |
| `identity` | `app/`, `fluid/`, `tests/`, `docker/`, `scripts/`, the Python pins |
| `android`, `android-minified` | `android/`, `mobile/`, and `frontend/` except the web UI's own source (`frontend/src/`, `frontend/tests/`) |

Every area also reads its own workflow file and the four files that decide and
judge a run (`ci.yml`, `scripts/ci/plan.py`, `scripts/ci/main_gate.py`,
`scripts/ci/main_suite.py`): a change to one of those four runs everything
once. `python scripts/ci/plan.py affected FILE...` prints the areas a change
touches; the `plan` job's summary says, per area, whether the run skipped it
and which earlier run proved it.

- A record's name alone proves nothing, because the run writes it and any run
  can upload an artifact. A record counts only when all of this holds: it is
  live; its run is `ci.yml` of this repository (never a fork's); the commit
  GitHub itself says that run took its workflows from, read again from GitHub,
  gives the same key for the area; and every job the area's workflow defines
  is listed for that run, finished, and none failed. That last check is the
  rule the `CI` job applied before it wrote the record (`passed` in
  `scripts/ci/main_gate.py`), applied again to the run as it is now: a job
  that waits on another is not listed until that one finishes, so a run that
  shows only an area's first, passed jobs proves nothing. Records expire after
  7 days. A failed lookup, a missing token or any error answers "not proven":
  the area runs, and the `plan` job's summary and a warning say the lookup
  failed, so a broken lookup cannot pass for "nothing recorded" run after run.
  If the `plan` job itself fails, every area runs and the run can still pass.
  Losing a record only loses the shortcut, so the record steps never fail a
  run.
- The `CI` job accepts a skipped area only when the `plan` job answered `true`
  for it. Missing, failed, cancelled or unproven skipped jobs fail closed.
- Dependency audits depend on advisory lists, which change without any file
  changing, so a record cannot stand for them: the blocking Python and npm
  audits of the backend and JavaScript checks also run in the always-running
  `supply-chain` job.
- The UI journeys keep their own record, by the whole tree and the selection
  (see [UI journeys](#ui-journeys)). `policy`, `android-and-docs`,
  `supply-chain` and `update-reach` have no record: they always run.
- The daily scheduled run and a manual run look nothing up: they run
  **everything**, emulators and every journey included, and record what passed.
- A backend pass is recorded only from a run whose shards ran every test
  (`Backend test selection: all`), never from a pull request's selected run.

### Backend tests on a pull request

The `backend-select` job of `ci-backend.yml` chooses what the shards run
(`scripts/ci/backend_test_map.py ci-select`). Contracts, security, policy and
PostgreSQL safety always run in full.

- Off pull requests the choice is `all`: eight shards, every test. Those shards
  also record which repository functions each test file runs
  (`tests/_test_map.py`), and once all eight passed the `backend-map` job merges
  the records, with each file's measured time, into a test map and saves it in
  the Actions cache. A run whose shard receipt reports a crashed xdist worker
  records no map, because that worker's records were lost with it; pull requests
  keep the previous map. So does a run where any shard's newest records come from
  another attempt than its newest receipt. A pull request reads main's newest map and never records
  or writes one, even when it runs every test. Losing a map only makes pull
  requests run every test, so nothing about saving it can fail a run:
  `backend-map` and the shards' upload of their records may fail
  (`continue-on-error`); the test receipts may not. `backend-map` does not wait
  for the gate, so before it merges it runs the gate's own file check
  (`backend_gate.py --files-only`): the shards must have run every test file of
  the commit, each once, or no map is published.
- A pull request diffs from the commit the map was recorded on to its own merge
  commit, so what main changed since the map is chosen too, and picks the test
  files that ran a changed function (the rules are in the script's docstring).
  A file that is not Python chooses the tests that name it or list a folder of
  it, and the tests of the code that reads it. Tests that list the whole
  checkout or a top-level folder (`frontend`) run with them, but alone they
  say nothing about the file, so everything runs.
  It runs those files in as many shards as their recorded time needs (about
  five test-minutes a shard, at most eight). Tests the shards never run (the
  policy suite's `tests/scripts/` and the docs tests) are left out of the
  choice; their jobs run anyway.
- A file only main changed since the map, which the pull request leaves as
  main has it, was tested by main's own full run. It still chooses tests, but
  two kinds no longer run everything: how CI Backend runs and judges its
  shards (`ci-backend.yml`, the shard and map scripts), and a file no code or
  test names. Neither can change which tests reach the pull request's files.
  Main's dependency, `conftest.py`, test-data and Python changes count as
  before. Maps are a run of main behind, so without this most pull requests
  ran every test after any merge that touched one of those files.
- Any doubt runs every test: no map, a map whose commit is not on main, a
  change to the dependencies (any package manifest or lockfile, in any folder), the pytest setup (any `conftest.py`, the root one
  too) or how the shards run and are judged, a file under `tests/` that is not
  Python (fixtures, data, snapshots, read by names built at run time), a file
  that no code or test names, nor any folder of it below the top level, a file
  name with a line break, a change the map cannot place, more than 60% of the
  test files affected, or any error. The one conftest exception is Fluid's own
  pair, `fluid/conftest.py` and `fluid/tests/conftest.py`
  (`EXEMPT_CONFTESTS`): the selectable backend shards never load them, so they
  count as files like any other. CI Fluid runs the tests that do, and the
  policy suite, which always runs in full, has one that starts pytest on a
  Fluid test. Any other conftest, a new
  one under `fluid/` too, still runs every test.
- When no shard test can reach the change, no shard runs (`none`).
- `scripts/ci/backend_gate.py` checks one receipt from each chosen shard, each
  naming the same selection and shard count; only a pull request may choose
  fewer than every test. For a selection it recomputes the chooser's `files-`
  digest over the files the receipts ran, so shards started with fewer files
  than were chosen fail the gate even when they agree with each other. Main runs every test after the merge and gates the
  nightly, so a test the map missed fails there, before anything ships.

The file lists are what makes a skip safe, and they have limits:

- A check that reads a file its area does not list could be skipped on a pass
  older than a change to that file. The lists are broad on purpose, and
  `tests/scripts/test_ci_plan.py` fails when a path is outside its area's list
  that a workflow step names, that a Python file named there imports (however
  deep, test helpers and pytest plugins included), or that such a script
  spells out itself. For `fluid`, whose workflow names a folder of tests, it
  also scans every file under `fluid/tests/` for the scripts they import or
  open by a literal path, and follows those scripts in turn (leaving out their
  `__main__` blocks, which loading a script by path never runs). It cannot see a path a program builds at run time or a
  file read by JavaScript or a shell script; the daily run checks everything
  on main within a day. When a test starts reading another part of the
  repository, add that part to its area in `scripts/ci/plan.py`.
- Android does not run for the web UI's own source, although the phone UI
  imports it (`$lib` is `frontend/src/lib`) and the APK bundles the phone UI as
  its offline demo. That source changes in most pull requests; the JavaScript
  checks build and test it with the phone UI every time, and the paired worker,
  not the APK, serves the UI people chat in. A web UI change that breaks an
  emulator test shows in the daily run. To run Android for the shared UI code
  as well, drop `WEB_UI_SOURCE` from the two Android areas.
- A record is not withdrawn when a later run on the same files fails (an
  environment failure in the daily run, say). The area runs again with the
  next change to its files.

### Android native pull requests

`android.yml` runs unsigned Gradle unit tests/lint, runs the unit tests a second
time with push turned on for the debug build (`-PpushEnabledDebug=true`, the code
path release builds take once Firebase config is present; no `google-services.json`
is needed or committed), builds the debug and test APKs,
and exercises the full native instrumentation suite on API 34 and API 36 when
the `android` area runs. Each API level runs as four emulator jobs
(`Android emulator verification (API 34, 1/4)` … `(API 36, 4/4)`): parts 1–3
each run one AndroidJUnitRunner hash shard (`numShards`/`shardIndex`) of the
suite, and part 4 runs the fresh-process cold-chat check, the suite's longest
test, the notification-permission decisions and the host-only parser checks.
Every test still runs once per API level, on pull requests and on main alike;
one job running everything took about 17 minutes, a part about 7. The area
runs after a change to `android/`, `mobile/`, the frontend's build setup and dependencies (`frontend/` except `frontend/src/` and
`frontend/tests/`), the workflow itself or the files that decide a run, and in
the daily run. The asset paths matter: the APK's offline demo is built from
`mobile/` and shared `frontend/` dependencies;
[What a run skips](#what-a-run-skips) says why the web UI's own source is left
out. Drafts and forks run too, on standard free `ubuntu-24.04` runners.
Superseded PR runs are cancelled.

Both Android emulator workflows deliberately use `google_apis` on API 36 again,
reversing the earlier AOSP-only choice after SystemUI/GMS ANRs. This image permits
co-installing the signed, absent `com.android.webview` alternate without replacing
a differently signed system APK. The initial six first-attempt boots across both
workflows reached stable launchers without ANR recovery (debug runs 41544019324,
41546528364, 41548997981; minified runs 41544019247, 41546528197, 41548997948); that is limited
boot evidence, not proof that Google services can never cause an ANR.

API 36 uses a **co-installed pinned AOSP alternate, not the phone provider**:
WebView 136.0.7103.129 is a monolithic AOSP APK, whereas real phones typically use
Google's auto-updating provider. This is not current-Google-WebView compatibility
coverage; phones still on WebView 133 and provider-specific bugs remain outside
this workaround. The proposed upstream request-lifetime fix's link to the observed
native abort is inferred, not established by a symbolized stack.

On a cache miss each API 36 leg fetches the 274,674,253-byte APK from a pinned
Google Gitiles source commit using `android/ci/ci_webview.py`. Both workflows share
an `actions/cache` key containing its exact SHA-256. A cache saved on a PR's merge
ref is visible only to that PR, not to other PRs. `android-webview-cache.yml`
therefore seeds the identical key and path on **main**: a push changing the helper
or seed workflow triggers it, and two small weekly refreshes (Monday/Thursday,
04:23 UTC) limit inactivity. Cross-PR hits are best effort: repository size pressure
can evict even a recently used seeded entry within hours, before seven-day
inactivity eviction. At review time, the repository held 9.66 GiB across 517
entries, and its oldest entry had last been used 77 minutes earlier. The seeder
uses one free standard Ubuntu runner, a 15-minute limit, no emulator or publishing
credentials, and permits manual runs only on main. GitHub's default-branch cache fallback can
then serve new PRs without their first API 36 runs independently fetching Gitiles.
Cache hits still verify size and digest, including in the seeder; `actions/cache`
only saves a miss after successful verification, and `prepare-android-ui.py`
verifies again before install. Only bounded transient/truncated network transfers
are retried, never app tests or a full-size checksum mismatch. A corrupt cache
fails closed. API 34 retains its stock AOSP image/provider; no Chromium crash
checks or APK signature checks are disabled.

**Post-merge verification is required:** PR tests validate the seed workflow's
triggers, guards, shared cache version inputs and unconditional verifier; a PR run
cannot prove a push/scheduled cache publication on main or another PR's restore.
After merge, check the first `Seed Android WebView cache` main-push job succeeds
and its log verifies the exact pinned bytes before the cache save. Confirm
`gh cache list --key aosp-webview-x86_64-8da41a8692c64870dc875a0fa656c59a678aa09902935c5095e7de6fd7c55a87 --json key,ref,lastAccessedAt`
shows the entry on `refs/heads/main`, not just `refs/pull/.../merge`. On a new PR's
first run, record each API 36 consumer's cache hit or miss. On a hit, check the
helper's `Verified cached AOSP alternate WebView` result (no Gitiles fetch); on a
miss, record the verified download fallback rather than assuming seed failure.
Then confirm a scheduled main run refreshes the cache access time. The schedule
and cross-PR hits are not claimed as observed before merge; missing/evicted
entries still use the existing verified, bounded-transfer fallback.

Only build/test and emulator jobs run on PRs. Existing owner/event/ref/input
predicates still exclude PRs from every Firebase/signing/release-staging step
and the write-permission publish job, even when evaluated with owner identity
and publication inputs enabled. `tests/scripts/test_owner_publication_policy.py`
checks those actual predicates; no release guard is relaxed. In `android.yml`,
API 36 retains its existing release-advisory status (tracking #2375); its failures
remain visible, not app passes. API 34 gates publication. The separate minified
API 34 and API 36 checks are both required whenever the `android-minified` area
runs, with no advisory bypass;
the image/provider choice and limited boot evidence above apply to them too.

The `android.yml` emulator leg retries one infrastructure failure: the emulator
process itself vanishing (issue #938; seen right after a passing instrumentation
run). `android/ci/emulator-loss.py` marks it only when no `qemu-system` process is
left, adb no longer lists the device, and no instrumentation result shows a test
failure. The workflow then rebuilds the AVD as the preflight did and runs the same
emulator step once more; `emulator_result` passes only on a first-attempt pass or
a passing retry after a marked loss. The first attempt's evidence stays in the
failure-only artifact under `first-attempt/`. App and test failures, a live but
hung or offline emulator, a boot failure and a second loss all still fail.

Cloud service checks and deploy workflows live in the private
[HobbyCoders/hobbycoders-cloud](https://github.com/HobbyCoders/hobbycoders-cloud)
repository. App checks do not need that checkout. When app docs/install files
change, refresh the committed website snapshots there using `AI_SHUFFLE_CHECKOUT`
and its README; the app still checks `docs/content` against the frontend copy.

## The run on main

`ci.yml` runs once per push to `main`, once a day on a schedule, or on an
explicit dispatch on `main`. It is the workflow a pull request runs, with the
same plan.

**A push does not repeat what already passed on the same files.** An area's
key covers only the files the area reads, so after a merge the push run finds
the records the pull request's run left, unless another merge changed that
area's files in between, and it never starts the areas the change did not
touch ([What a run skips](#what-a-run-skips)). `update-reach` runs on main
only: it compares with what main has published.

- The daily scheduled run (08:00 UTC, its own concurrency groups in `ci.yml`
  and every workflow it calls, so it never queues with or displaces a push run)
  and a dispatch (its own groups too) run **everything**. The scheduled run
  never proves a revision for the nightly: only push and dispatch runs do. Dispatch
  `ci.yml` on `main` before a stable release to prove the whole tree in one run.
- A push run that skipped areas authorizes publication like any other: the
  `CI` job passes only when every area either passed in this run or was skipped
  on a verified record of the same files.

A dispatch on another ref skips the suites and fails the verdict.

### Merging and the run on main

There is no merge queue. A pull request merges as soon as its own `CI` check
is green. Its run checks only what its changed files affect: the areas whose
files changed, and only the UI journeys a `map.json` rule names for those
files. The run on main after the merge adds the rest: every area no pull
request passed on the same files, and every journey the changes select,
including the `all` rules and UI files no rule covers
([UI journeys](#ui-journeys)). The nightly publishes only the newest main
commit whose run passed all of it. A merge does not start the nightly: it runs
once a night at 12:00 AM New York time, or when the owner dispatches "Publish
desktop source update" (`desktop-source.yml`).

A started run on main is never cancelled by a later merge. Merges that land
while it runs wait as one run: GitHub keeps one run going and the newest one
waiting, and a newer merge replaces the waiting one. That run selects from the
last commit CI passed on, so it covers every merge it folded in. Apart from
the dispatch before a stable release (above), nobody starts, dispatches or
re-runs main's CI by hand: the next merge starts the next run, and the daily
run checks everything.

**The verdict never waits for a runner.** Runners are shared with every open
pull request, so a job that starts only after the last test job finishes can
queue for many minutes to do seconds of work. The `CI` job therefore
starts with the run (it needs only `plan`) and keeps its runner:
`scripts/ci/main_gate.py` reads the run's jobs through the Actions API every 20
seconds and gives the verdict as soon as the last job finishes. Once three or
fewer jobs are left it reads every 5 seconds. Every open run shares the
repository's 1,000 requests an hour, so it does that only while GitHub's answers
say enough requests remain for five gates to read every 20 seconds until the
limit resets. It knows which
jobs to expect from `ci.yml` and the workflows it calls, so a matrix
or a call that GitHub has not created yet is waited for, never mistaken for
done; a final listing taken a few seconds later must be identical. Every
matrix member counts on its own. The UI journey shards are chosen during the
run, so the selection job names a step after its choice
(`Selected UI journey shards: [...]`) and the gate waits for exactly those
shards; a choice it cannot read never completes the run. A matrix shape the
gate cannot expand fails its tests. A re-run attempt ("Re-run failed jobs" or
one job) lists the jobs it does not run again as completed copies, so the gate
reads only the current attempt. The called
workflows (`ci-backend.yml`, `ci-frontend.yml`, `windows-suite.yml`,
`ci-browser-workspace.yml`) skip their own verdict jobs when `ci.yml` passes
`gated_by_caller: true`, and the gate applies their rules instead: every inner
job must succeed (or, for the JavaScript checks, be skipped exactly when their
pass record proved them; the journeys only when the selection chose none), and
the backend and Windows desktop shard receipts are checked in the gate job
itself. The only jobs that may fail are the four API 36 emulator parts of
`android.yml`, which that workflow already marks advisory; the gate still waits
for them to finish. Advisory jobs (`source-ui`, the
`plan` lookup) never decide.

A started run on main finishes unless a required job fails, is cancelled or
times out: the gate then names the failed jobs in the run summary and cancels
the run at once, because it can no longer publish and would only hold the lane
while the fix waits. (A pull request's run is not cancelled: its other areas
finish and are recorded.) The gate itself ends red, so such a run never reports
green; it ends "cancelled" but has jobs, and `nightly_wait.py` reports it as a
failure. If the
jobs cannot be read for ten minutes, or an expected job never appears within
five minutes of everything else finishing, the gate fails closed. GitHub keeps one more run waiting behind it; a newer merge
replaces that waiting run, which GitHub then lists as "cancelled". It never
started and nothing is lost: the newer run tests a main revision that contains
the replaced commit, and the publisher ships the newest proven revision with
everything before it.

To wait for a merged change to reach the nightly, follow the commit, never one
run (a replaced run is not a failure and needs no report):

```bash
python scripts/ci/nightly_wait.py --pr <number>   # or the commit on main
```

It reads GitHub and the public nightly pointer, prints one line per change of
state, and exits 0 once the published nightly contains the commit, 1 when
nothing in flight can publish it (the newest covering run failed, or the
publisher ran after a pass without shipping it; the reason is printed), 2 on
timeout (default 120 minutes), or 4 when main's CI has proven the commit and
it waits for the next nightly (12:00 AM New York time, or the owner's dispatch
of the publisher). `--once` reports the current state and exits (3 when not
published yet, 4 when proven and waiting for the nightly).

The root workflow calls the checked-in reusable CI workflows; their matrices,
full test selection and gates remain in force. No test job has signing
secrets; workflow-default permissions are `contents: read`, using only
standard free hosted runners. Only the `CI` job can cancel the run
(`actions: write`) and write issues, for the non-blocking journey
reporting step of a push to main (see below). Windows calls select the existing
four desktop shards, not the separate stable-release portability matrix.

| Local `full` stage | Hosted job / reusable workflow |
| --- | --- |
| backend | `backend` → CI Backend's eight shards and security (scanner + scanner tests) |
| backend-linux | `backend` → contracts (real PostgreSQL boot/schema, serial container tests) and security (real-account isolation) |
| fluid | `fluid` → complete isolated fluid unit suite |
| frontend | `javascript` → four Vitest shards, production build, typechecks and contracts |
| mobile | `javascript` → mobile tests/typecheck and frontend production postbuild |
| tools + network vectors | `javascript` → Tools tests and WebCrypto vectors |
| browser-mcp | `javascript` → Browser MCP build and full tests, then the flight recorder proof page (`frontend/tests/verify-flight-recorder.mjs`) and the journey runner's verdict self-test (`frontend/tests/journeys/lib/verdict.test.mjs`) |
| docs | `android-and-docs` → exact local docs-copy helper; JavaScript contracts also compare copies |
| desktop | `desktop` → existing typecheck and all unit tests |
| android-bridge | `android-and-docs` → existing local Node download-bridge tests |
| android-play | `android-and-docs` → all local Python/workflow-shell test scripts, including the default-branch WebView cache policy |
| workflows/policy | `policy` → artifact/cost scripts and the complete local eight-file policy set, plus parity regressions |
| update-reach | `update-reach` → regression set and strict signed-publication/merged-PR readiness (not advisory) |
| full preflight security | `supply-chain` → offline secret scan and identical report-only dependency audit, including source-publisher |
| android-app (SDK optional) | Explicitly not covered by the reference Linux attestation; remains separate `android.yml` Gradle/native checks |

Additional existing gates are required too: Windows desktop (four shards),
real browser workspace (three cases + smoke), container lifecycle/buyer install,
Windows identity, desktop-source protocol checks and, when their files changed,
the two Android emulator suites. `CI` runs unless
the run was cancelled and requires every called workflow and parity job to
succeed. Missing, failed, cancelled or unproven skipped jobs fail closed; the checked-in parity inventory
also catches new local stages without a mapping. A backend test-map cache is a
local optimization, not additional test evidence.

The reference Linux full-attest log explicitly excluded Android SDK/Gradle,
iOS/macOS native tests, Windows and container image assembly; those exclusions
are not silently claimed as hosted parity. The hosted run adds Windows and
container image coverage but does not replace owner-controlled stable release
requirements. Container PostgreSQL pressure tests remain included as already
configured by CI Backend (the local run reports these as opt-in).

No stage needs private source or owner-machine material. Update reach uses
public Git history, signed manifests and merged-PR metadata only; a signed
pointer that is not on public main refuses.

A successful main run does not start `desktop-source.yml`; the nightly runs at
12:00 AM New York time or on owner dispatch. It selects the newest revision
with a hosted pass and re-verifies canonical repository, main/push-or-dispatch
identity, root workflow path/ID, exact SHA, latest run/attempt and successful
aggregate through the API.
The latest attempt number and URL are included in publication logs. Owner-local
`local/full-suite` successes remain accepted independently. The newest terminal
owner outcome decides, ignoring pending retries: failure/error vetoes that exact
revision even if hosted CI passed; a newer commit or later owner success
unblocks it. Without a terminal owner outcome, hosted evidence can still pass. Stable staging and Linux/Windows local release
requirements are unchanged.

## Hosted browser and PostgreSQL prerequisites

The parallel JavaScript package branches retain 20-minute job limits. Each
frontend shard proves that Vitest's configured sequencer partitions the complete
unsharded file inventory without duplicates or omissions, including dynamic docs
consumers. The five-minute aggregate fails on failed, cancelled, skipped or missing
branches. Browser MCP runs independently on another standard runner with a
15-minute job budget and feeds that aggregate. Managed Chromium uses a
lockfile-keyed browser cache. Its OS dependencies come from a package cache
(below) or, on a miss, from apt. The three workspace cases and every UI journey
shard reuse the same browser and package caches; each retains its 25-minute limit and real-browser/UI opt-ins.
Windows desktop shards retain 60-minute limits, cache pip/npm downloads by
requirements/lockfiles, and build independently before Node's native sharding.
No runner shares mutable `node_modules`; mobile links the frontend install via
`npm run deps`.
OS prerequisites have at most two 300-second attempts; browser downloads retain
their single 90-second deadline. Prerequisite steps allow 13 minutes for both
attempts, termination grace and browser download; overall job and test deadlines
are unchanged. This increases only the package-install budget, not test or security
limits: sampled completed installs took 24–31 seconds, but slow mirrors exceeded
both old 90-second attempts. At the observed approximately 150 kB/s transfer rate,
25.9 MB alone needs nearly three minutes, before index refresh and configuration.
The OS timeout runs as root so it can reap apt children; browser downloads remain
runner-owned and cached. OS packages use the primary signed Ubuntu archive
instead of the hosted Azure mirror fallback. Browser MCP build/tests
have a separate eight-minute step and a 420-second test deadline with
an explicit error on failure. Ubuntu's AppArmor unprivileged-user-namespace
restriction is disabled only on the disposable runner so the sandboxed editor
fixture can launch. CDP fixtures honor `CHROMIUM_PATH` instead of preferring a
distro/snap wrapper over the managed browser. Production browser security
settings are unchanged. Fluid's
ripgrep install uses the same bounded policy. These installs, every
browser-workspace matrix case
share `scripts/ci/bounded_apt.py`. Root npm writes use a disposable temporary cache,
never the runner's `~/.npm`. Its apt config
installs only missing packages (`--no-upgrade` semantics), reusing runner-image
libraries rather than downloading newer candidates, and refreshes only signed
Ubuntu indexes without translations. apt still verifies and installs missing
packages normally; no system directories or package databases are cached.
The Chromium jobs (Browser MCP, the workspace cases and every UI journey shard)
pass `--debs ~/.cache/chromium-debs`, which `actions/cache` keys on the hosted
image (`ImageOS`, `ImageVersion`), the runner architecture, browser-mcp's
playwright-core version and the helper itself. On a miss apt runs as above, and
after it succeeds the helper copies the `.deb` files that install downloaded,
with their package names, into that directory for the cache; a run that
downloaded nothing records no cache. On a hit it installs those same signed
files with `apt-get install` given an empty source list (no index refresh, no
archive traffic) in one 25-second bounded attempt (it takes 4–12 seconds), then checks that every recorded
package is installed. apt refuses before changing anything when a file needs a
download, a downgrade or a dependency the image lacks; any failure falls back to
the normal two apt attempts, starting with `dpkg --configure -a`. The miss path
refreshes about 27 MB of indexes and fetches about 21 MB of fonts and libraries:
about 22 seconds normally, but 73–181 seconds on 3 to 6 of 16 journey shards per
main run in November 2026, and a run waits for its slowest shard.
Its elevated supervisor kills the entire attempt's process group (including root
apt children) with a ten-second termination grace and logs elapsed install times.
Lock waiting and `dpkg --configure -a` after an interrupted attempt are included
in the next attempt's 300-second budget, not added to it. Both failures still fail
the step; lock files are never deleted.

Frame visibility consumes any already-computed `IntersectionObserver` records
before its 250 ms watchdog disconnects the observer: a due timer may run before
the separate notification task on a busy page. The deadline and geometric
visibility checks are unchanged; no rendering result still fails closed and is
reported as a skipped frame, not readable text. Real-browser regressions retain
closed-shadow clipping assertions and cover delayed delivery and missing records.

Real PostgreSQL fixtures initialize mobile-tool provenance through the production
schema helper and include the audit retention primary key. Network pruning routes
shared retention batches into the fixture's disposable schema too. Container isolation
probes materialize lazy protected keys through application helpers before
checking access denial. These repairs cover #389, #390 and #391; those jobs are
required to pass, not temporary exceptions. Network migration and mobile contracts
run in the parallel backend-contracts job for backend/shared changes. Pool safety
remains unconditional in `backend-postgres`; both Python dependency audits remain
unconditional in `backend-security`.

### Unconditional backend shards and contracts

Every PR runs the full backend, including docs-only, frontend-only, desktop-only,
tools-only and workflow-only changes. Backend credential-path checks and contracts
read those trees too, and `docs/content/` is served at runtime. There is no path
classifier, skip approval, or reduced-coverage lane.

Full coverage runs eight `ubuntu-24.04` shards with four xdist workers apiece (one
per vCPU) and
`fail-fast: false`, plus serial real boot/schema, checkpoint/crash recovery, Mobile
PostgreSQL and network migration contracts on a separate runner. A shard collects
only its own test files (`scripts/ci/backend_shards.py`). Before collection, the
controller and each worker expand the step's targets into the complete list of
test files the unsharded run would collect, with its `--ignore` and whole-file
`--deselect` options applied the way pytest applies them, split that list by
recorded seconds per file and narrow pytest's arguments to their own part. Each
worker proves it collected exactly those files, every one without error (a file
with no test counts), and workers must agree on the list and the split.
Controllers also verify executed node IDs, then upload per-shard receipts (with
the shard's file list), timings and JUnit. The gate never takes the shards'
word for what the complete list is: for a full run it lists the test files
itself, from its own checkout, which must be the tested commit with `tests/`
unmodified, using the shard step's own targets, `--ignore` and `--deselect`
(`FULL_TARGETS`, `IGNORED` and `DESELECTED` in `backend_gate.py`;
`tests/scripts/test_backend_gate.py` fails if the step says otherwise), and the
receipts' files must be exactly that list, each file in exactly one shard. A
directory it cannot read, a directory symlink (pytest would follow one) or a
test file that is not a regular file fails the list instead of shortening it. Before this, every
process of every shard collected the whole suite (80-117 s before a hosted
shard's first test) and then deselected seven eighths of it; collecting only
its own files about halved a shard's time to its first test in a local
four-core measurement. The unchanged hermetic exclusions
still run with their stronger real-environment prerequisites. The legacy dispatch
input remains accepted; shard parallelism is fixed at four workers, and the
backend gate refuses a receipt from any other count.

A shard whose tests fail reruns only those tests, once, serially
(`scripts/ci/backend_shard_run.py`, the same `local_ci.run` retry with
`LOCAL_CI_RETRY_FAILED=1` as the hosted Windows parts). Tests that pass the
second time pass the shard but are listed under "Flaky tests (failed once, passed
on a rerun)" in the job summary and as `Flaky test` warnings, so they still get
fixed. A test that fails again, more than 20 failed tests, or any fault besides
failed tests fails the shard without a rerun: a collection error anywhere, an
interrupted, crashed or killed run, a worker crash xdist cannot pin to a test,
or a failed scratch cleanup
(`scripts/ci/record_failures.py` lists the failed tests only after the whole
pytest process, cleanup included, ended with just test failures, and the runner
retries only on pytest's test-failure exit code 1). The receipt of
a complete run that had failed tests lists them under `failed`. An xdist worker
that crashes while running a test fails that test: xdist names it and starts a
replacement worker, and the receipt also lists it under `crashed`, with the
number of crashed workers in `worker_crashes`. The gate refuses a crash count
that does not match the named tests, or a crashed test that is not among the
failed tests with a passing rerun. After the rerun
the runner records them under `rerun_passed` only when the rerun was a completely
clean run of exactly those tests: setup, call and teardown of each one passed and
nothing else was reported. A skip, xfail, xpass, error or deselection in any phase
of the rerun is not a pass. The gate refuses a receipt whose failed tests have no recorded passing
rerun. The first run's JUnit file and
`--durations` report keep its failures; the rerun's result is in the job log.
`backend-security`, `backend-postgres`, and `backend-contracts` keep a single attempt.

`backend-security` and `backend-postgres` each run on two runners at once
(`(checks)` and `(policy)`, `(safety)` and `(indexing)`), and both halves must
pass. Each half takes its share from one list in the step, so the halves run
every test once; `tests/scripts/test_backend_shards.py` checks that. The
PostgreSQL halves each start their own database, as these tests share one
database and watch the whole cluster's locks.

`backend-security` always runs the blocking-DB guard, required root/real-account
isolation, Python public and voice-lock audits, pinned workflow syntax/action lint,
and the full workflow/publication/security/docs policy regression suite. The policy
suite runs here once, not again in the hermetic shards.
`backend-postgres` runs the real PostgreSQL pool and transaction checks.
`backend-contracts` runs the large-fold contention tests on both databases in
parallel with that job, using a separate disposable PostgreSQL database. All
three jobs must pass for the backend verdict. Required flags,
Python permission hardening and 35-minute heavy-job timeouts are retained. Every
hosted pytest phase emits `--durations=50` and JUnit; artifacts expire in seven days.
Both Python audits use `scripts/pip_audit_retry.py`: only a final PyPI
`requests.exceptions.ReadTimeout` before response headers, with no findings/output,
is retried, at most three attempts with 2s/4s backoff. Connect timeouts and
body-read timeouts wrapped as `ConnectionError` fail closed without retry.
Each audit has a shared 180s
subprocess/backoff budget and a 30s HTTP timeout. Timed-out resolver descendants
are terminated too, with separate bounded cleanup (up to 30s on Windows).
Findings, other errors, exhausted retries and process deadlines fail the job;
both output streams are preserved.
The CI audits skip an advisory listed in `scripts/pip_audit_exceptions.json` until its
expiry date, then block on it again; every other advisory still blocks. An entry is
only for an advisory with no fixed release, and records the reason. When a fix ships,
lock it and delete the entry. The local dependency report skips nothing.

The blocking JavaScript audits (frontend, tools and browser-mcp, in their CI jobs
and again in `supply-chain`) run `scripts/npm_audit_gate.py` from the package
directory. It runs the full `npx -y npm@11 audit --audit-level=high --json`, dev
dependencies included, and fails on any high or critical advisory, like the plain
audit, except one listed in `scripts/npm_audit_exceptions.json` for the named
package while every locked copy of it is a dev dependency. An exception is only
for an advisory with no patched release: it records the reason and an expiry
date, and an expired exception blocks again.
Packages flagged only because they depend on the excepted package pass with it;
any other advisory on them still blocks. When a fix ships, lock it and delete the
entry; the gate prints a notice for an entry a package no longer reports.
Unreadable npm output, or an exit status the report does not account for, fails
closed.
The audit step (including tool installation and both audits) is capped at eight minutes.

The stable `Backend tests` gate uses `if: always()` and depends on all shards,
contracts, security and PostgreSQL. `scripts/ci/backend_gate.py` requires every
dependency to succeed and all eight successful shard receipts. Failed, cancelled, missing or
skipped jobs, missing/duplicate receipts, inconsistent collection/partition
digests, receipts whose files are not the tested commit's test files (or, for a
pull request's selection, not the chosen files), incomplete counts and failed tests without a recorded passing rerun all
fail closed. No classifier output can approve
a skipped job.

`tests/backend-durations.json` is versioned scheduling data, never execution
authority: the recorded seconds of each test file, summed from a full run's
executed node IDs (file names only; parametrized IDs can contain synthetic
credential-scanner fixtures and are not republished). Refresh validates each
shard's executed IDs against its receipt and the receipts against the gate
before summing; the file list always comes from the checkout, not the
manifest. A new or renamed file the manifest does not know is scheduled as ten
seconds and is never dropped. The current numbers came from the daily main run
51613368041 (2026-12-24); refreshes accept only successful full runs on
main (a push, the daily schedule or a manual run of `CI`, which calls CI
Backend), downloading fresh artifacts rather than trusting a PR-controlled cache.
Refresh when the shards' wall times drift apart: the seed was months old by
December 2026 and its slowest shard ran half again as long as its fastest.
Artifacts are named `backend-shard-N-aATTEMPT`; refresh and the aggregate select
the numerically latest attempt per shard before validating receipts and timings.
A partial rerun retains earlier evidence only for shards that were not rerun.

Refresh with:

```bash
python -m scripts.ci.backend_shards --refresh RUN_ID --download-dir NEW_SCRATCH_DIR
```

Review and commit the refreshed manifest. Timing changes can rebalance the actual
collection but cannot select away tests or satisfy the gate without execution.

## Before every push

```bash
python scripts/local_ci.py install   # once per clone: turns on the pre-push hook
python scripts/local_ci.py list      # what each optional local suite runs, and when
```

The pre-push hook is the local push gate and runs no test suites: every PR runs
them on GitHub CI (the workflows above). For every pushed ref, in order:

1. The offline secret scan of every outgoing commit (see
   [local security checks](#local-security-checks)), which also refuses the
   maintainer's own setup details (see [owner details](#owner-details)). It runs
   first, on every push, with no cache; a finding refuses the push. Tags and
   pr-assets refs get it like any branch; deletions need no scan.
2. For branch pushes, an offline scan of the whole working tree (tracked plus
   non-ignored untracked files), as `check` and `full` run.
3. For branch pushes, the live update-reach check: a ready PR missing an owner
   acceptance label is refused; drafts are advisory. PR CI does not run this
   check, so it stays local. Its base is refreshed first from the push remote's
   main; URL pushes and push remotes without a usable main fall back to the
   configured comparison ref.

No pass record can skip or replace any of these steps. Together they take about
20 seconds of CPU on a full checkout.

The suites the hook used to select locally run in full on every PR:

| Former push-gate suite | PR CI job |
| --- | --- |
| backend | CI Backend's eight shards (`tests/api` … `tests/scripts`, `tests/test_*.py`) |
| backend-linux | CI Backend contracts and security (real PostgreSQL, container contracts, real-account isolation) |
| fluid | `ci-fluid.yml` |
| frontend, mobile, tools, browser-mcp | `ci-frontend.yml` (Vitest shards, typechecks, mobile, tools, Browser MCP) |
| docs | `ci-frontend.yml` contracts/docs and `ci-artifact-policy.yml` (`main_suite.py android-and-docs`) |
| desktop | `desktop.yml` |
| android-play, android-bridge | `ci-artifact-policy.yml` (`main_suite.py android-and-docs`) |
| workflows | `ci-artifact-policy.yml` policy scripts, CI Backend shards and security policy step (`tests/scripts`) |
| update-reach regressions | CI Backend shards (`tests/test_update_reach.py`); the verdict itself stays in the push gate |

`android-app` (Gradle unit tests) needs an Android SDK. `android.yml` now runs
those checks and the debug native emulator suite on Android/asset-related PRs;
manual dispatch remains available for other revisions.

`fast` stays available as an optional, explicit command (affected tests plus
the offline scan). It compares against the configured public comparison ref's
merge-base and reuses the existing `SUITES` area map. Backend files use the
recorded dependency map when available, otherwise per-file test-name/import
matching. Changed test files select themselves, and helper modules under
`tests/` select their importers (including relative and bare imports) and
matching test filenames. Fluid source and non-Python files run the Fluid suite;
Fluid Python modules also select matching backend tests. An unmapped path adds
no extra local tests and prints
`No local test mapping for X; covered by the full suite on PR CI`. Unknown
top-level paths use the same note rather than running all local suites.
Requirements, `pytest.ini`, and backend `conftest.py` changes still select the
whole backend area. Other areas run their unit suites; frontend and mobile use
all area tests for dynamic source-reading coverage, without a production build.
Docs paths and Markdown/reStructuredText files run docs checks only.

`check` remains the existing changed-suite check with dependency audits, and
`full` still runs every local suite and records the backend dependency map.
Comparison overrides (`LOCAL_CI_BASE` or `git config local-ci.base`) remain
available for explicit checks. `full --attest` ignores these overrides and
requires a clean checkout at the public repository's current main revision.
Attestation format and publication authorization are unchanged.

The suites are: backend (the same function-level selection the backend test
map gives), fluid, frontend, mobile, tools, browser-mcp, docs, desktop, the
Android app and download bridge, the workflow policy tests and the in-app update
reach check. It runs at low CPU priority with at most two test workers
(`LOCAL_CI_WORKERS`), because every worker host is shared with other sessions
and with other workloads on the same machine.

Local parallel pytest controllers also reserve a machine-wide slot before
starting xdist workers. Capacity defaults to
`max(1, min(4, cpu_count // 8, total_RAM_bytes // (12 * 1024**3)))`.
CPU count is bounded by process affinity where supported. One slot per eight
usable logical CPUs and 12 GiB RAM leaves conservative headroom;
**total** RAM makes the capacity stable while other tests allocate/free memory.
If CPU or RAM detection is unavailable, capacity falls back to one. Set
`AI_SHUFFLE_PYTEST_SLOTS` to an integer >= 1 to override it consistently across
checkouts; invalid values use the machine default. For example, 22 logical CPUs
and 62 GiB RAM permit two simultaneous runs.

Each gated run is capped at **two xdist workers**, including `-n auto` and
`-n logical`: at most `2 * slots` workers (eight with the default maximum),
plus controllers and any subprocesses tests launch. The existing `-n 0`/`-n 1`
exemption is unchanged. Files `ai-shuffle-pytest-xdist.lock.0` through
`.N-1` in the system temp directory use OS locks, released automatically even
on a crash; do not delete held lock files. Waiters scan all slots, rotate their
starting slot and jitter bounded polling to avoid lockstep races. Admission is
best-effort fair, not strict FIFO. Existing progress notices, the 20-minute
fail-open timeout, and fail-open lock errors remain: the bound is not a hard
resource quota. `GITHUB_ACTIONS` and `AI_SHUFFLE_PYTEST_GATE=0` still bypass the
gate. All checkouts must use this gate version and the same slot override/temp
directory to share the budget; older unsuffixed-lock gates do not coordinate
with these slots.

### Disposable test scratch and previews

Pytest controllers allocate a unique `ai-shuffle-pytest-*` basetemp and remove
it after fixture and xdist worker teardown, including failed runs. Workers use
the controller's base rather than competing for a shared numbered directory.
Retention is explicitly `none` / `0`. An explicit `--basetemp` remains caller-owned.
Fluid's separate pytest root loads the same scratch plugin, including when tests
are invoked from `fluid/`; it does not load the app's test fixtures. A standalone
Fluid copy without the app's scripts falls back to pytest's normal temp handling.
`local_ci.py` gives each child command a unique `ai-shuffle-ci-*` TMPDIR/TEMP/TMP
and removes it after stopping failed, timed-out or interrupted children. It
preserves the original shared xdist lock directory in
`AI_SHUFFLE_PYTEST_GATE_DIR`; private scratch must not create private admission
slots. Independently owned pytest/browser scratch uses the original temporary
root (`AI_SHUFFLE_TEST_SCRATCH_ROOT`) rather than nesting beneath command scratch,
so Unix-domain socket paths stay short. `npm test` in browser-mcp similarly owns
its browser/Node scratch.

Normal exit, SIGTERM, pytest's Ctrl-C handling and local-ci command failure run
cleanup. Pytest's SIGTERM handler exits the whole session with code 143 (serial
and xdist), rather than failing one test and continuing; local-ci retains its
SystemExit-based unwind. Staged/custom stop handlers are preserved. SIGKILL and host crashes
cannot run finalizers. Approved workers periodically sweep only private (0700),
allowlisted, ownership-receipted scratch older than six hours, skipping live
owners, process cwd/open descriptors and symlinks. Repositories and worktrees
wholly inside such a folder go with it. The folder stays if deleting it would
damage something outside (a repository in it serves an existing outside worktree,
also through `core.worktree`), or if it holds a worktree of an existing outside
repository. Git itself reads each repository's config, one short `git config` call
per file. The folder also stays if that cannot be told: a separate git store that
does not say where its working folder is, a config with an include, a config that
git cannot read or not in a second, or a git file that is not a small regular
file. Borrowed objects do not count: a shared clone inside goes, and an outside
clone borrowing from a repository inside (`git clone --shared`) is not detected.

Both the normal clean-up and the sweep first rename the folder to `*.removed` and
delete the receipt last, so a folder cut off at any point is finished by a later
sweep. That name, when empty, needs no receipt. Both refuse a folder with a mount
on or below it, or when the mounts cannot be read. Directories lacking the owner's
rwx bits get them back.

In a Docker install the container's `/tmp` belongs to the worker alone, so there the
same sweep also removes every other top-level folder, file and link, whatever its
name, once nothing in it changed for 24 hours. It goes by ctime, because unpacked,
copied and hard-linked files keep old modification times. An entry stays if it, or
anything in it, belongs to another user, if a live process uses it, or if the rules
above for outside repositories and mounts keep it. Use means: cwd, open or mapped
file, bound Unix socket, or a path in the command line or environment, also a relative
one. A socket bound under a relative name keeps every entry with a socket file of that
name. Relative paths of another user's process are not resolved. When a process of our
user or root cannot be inspected, such as a second app instance, everything changed
since it started stays too. A process that keeps a path only in its memory, and
touches it less than once a day, is not detected. Put anything that must last
elsewhere. This part does not run for previews, dev instances and tests, when `TMPDIR`
names another folder, or when `/tmp` is itself a mount (it may be shared). On desktop
installs folders without a receipt are never touched.

Set `AI_SHUFFLE_SCRATCH_REAPER=0` to disable this maintenance task.

Sweeps bound processes (10,000), descriptors (100,000) and elapsed time (two seconds
per pass), not tree size: a large tree is first checked, then deleted, over passes ten
seconds apart. A round starts every 30 minutes. In a receipted folder an entry counts
as recent by the earlier of its modification and change times. A deletion that fails
or gets nowhere is logged once with its reason and retried next round. Uninspectable
unrelated non-root UIDs cannot enter these private trees. The only uninspectable root
processes exempted are known init ancestors (`tini`, `docker-init`, or PID 1
`init`/`systemd`): they predate the scratch, cannot inherit its descriptors/cwd, and
are trusted not to open it later. Normal app startup makes processes non-dumpable.
Readable status and exact Python entry-point argv identify same-user `app.main`
instances (including runners), `app.preview_process`, and the exact agent-isolation
app shim; these do not block sweeping other prefixes. Their own live-owner receipts
protect scratch, but an orphaned preview app can retain a dead launcher's preview
tree. Whenever the scan exempts an opaque `app.main` or `app.preview_process`, it
skips all `ai-shuffle-preview-*` trees for that sweep; pytest/CI and other prefixes
remain eligible. The non-dumpable `docker/container_runtime.py` supervisor (with no
action, as the image starts it, or `run`, as an update does) is also exempt only when
it is an ancestor: it starts/reaps children without opening their scratch. A
single-threaded zombie has already closed its files and cwd, so it does not count
either. Other uninspectable root or same-user processes stop the cleaning of receipted
folders, logging each distinct reason at most once a day. A process retaining scratch
cwd/fds before switching all its UIDs to another user remains a known narrow gap.
Outside a Docker install's own `/tmp` these sweeps do not clean generic `tmp*`,
`probe-`, `cdp-`, `ci-` or legacy unmarked trees.

For a disposable Linux preview, build the frontend, run
`python -m app.preview stamp`, then use
`python -m app.preview run --port 18080 --ttl-seconds 3600` under a Monitor task.
The default bind is loopback. For an agent browser on another host, use
`python -m app.preview run --port 18080 --host 0.0.0.0 --browser-host <worker-IP>
--ttl-seconds 3600` (on one line). `--browser-host` is the concrete IP reachable
by that browser, not `0.0.0.0`; it is required for wildcard binds. Open the
printed `/api/v1/auth/preview-access?token=...` link once, then stay on that port.
The named port is token-only: requests without a live preview cookie are refused,
and existing preview mutation/transport limits still apply. Owner and protected
listeners stay on separate loopback-only ports even with `--host 0.0.0.0`.
It creates its own HOME, data directory, PostgreSQL and hidden access session
without inheriting credentials, keys, sessions or data from the installed worker.
The launcher completes local setup and workspace onboarding only in its marked,
disposable preview data directory, so the access link opens the app rather than
the setup wizard. Installed apps and caller-managed preview data are unchanged;
the preview cookie still cannot mutate setup or onboarding.
The access token expires with the requested TTL; teardown removes its disposable
key and database. A preview listener bind failure refuses startup rather than
printing an unusable link. Keep the launcher alive: parent loss, task termination, Ctrl-C or
TTL expiry closes the app and cluster. The TTL is capped at four hours. Raw
`AI_SHUFFLE_PREVIEW=1 python -m app.main` remains a caller-managed instance;
this command cannot adopt or terminate somebody else's existing preview.
SIGKILL of the launcher still relies on Monitor's process-tree teardown.

A `check` or `full` pass on a clean checkout is recorded against the commit's
tree in `.git/local-ci/passes.json`; the push gate never reads it. The pre-push
hook (`.githooks/pre-push`, which `install` copies into the directory git runs
hooks from, next to AI Shuffle's managed hooks; an older `pre-push` there is kept
as `pre-push.user` and still runs afterwards; `install` also saves a Python that
has pytest and PyYAML in git config `local-ci.python`, which the hook and later
runs use) accepts any pushed commit, including one other than `HEAD` or from a
checkout with uncommitted changes, once the steps above pass. Never skip the
hook with `--no-verify`.

Agents push directly; no local test run is required before a push. The secret
scan still runs on every outgoing push.
The installed hook is shared across worktrees and delegates to each branch's
own script; older branches retain their old gate until updated. Do not reinstall
the shared hook as part of a branch change.

For `check` and `full`, the selected Python is checked **before suites or commit statuses**: all required
`requirements-dev.txt` imports (including distlib, xdist and PyYAML) must work.
An installed `claude_agent_sdk`, an external `docker` package shadowing the
checkout namespace, or inherited `PYTHONPATH` entries outside this checkout
refuse the run. Use a fresh `.venv`, install `requirements.txt` and
`requirements-dev.txt`, clear external `PYTHONPATH`, and set `LOCAL_CI_PYTHON`
to that environment's Python. Dependency directories and provisioned symlinks
(`.venv`, `venv`, `node_modules`) are ignored; force-added files still undergo
the secret scan.

### Full gates longer than one Monitor budget

On a slower machine, including Windows (about 75 minutes there), use the
supported checkpointed path. The whole sequence is one command, repeated:

```bash
python scripts/local_ci.py full --step --attest     # one Monitor job; repeat until it prints COMPLETE
```

Each invocation runs stages back to back while the next stage still fits in
`--budget` minutes (default 40, inside the Monitor tool's 45-minute budget),
judged by that stage's last recorded duration on this machine
(`full-stage-times.json` beside the backend test map; a stage never timed
counts as 10 minutes, an unseen backend batch as the slowest batch timed).
Run **one invocation per Monitor job**, inspect its completion, then repeat the
same command. On Windows that is usually three to five invocations. An
intermediate exit 0 means only that the gate made progress, not a full pass or
successful attestation. Do not wrap the commands in one long Monitor loop,
detach processes, use `serves=true`, or increase the two-worker limit. Without
publication, omit `--attest`. `--budget 0` runs exactly one stage, without a
time limit.

`--attest` accepts a completed stage set: stages run without `--attest` (for
example while main was being checked) can be attested afterwards with the same
command, or with `python scripts/local_ci.py full --attest`, as long as the
revision, tree, interpreter and machine are unchanged. That posts the status
from the completed set without rerunning anything.

Stages cover the same suites and backend tests as `full`: security, backend
batches of 20 files using the original directory collection and exclusions,
each remaining suite, then final security/release checks and test-map merge.
No tests are dropped to meet the time budget. Backend map hits accumulate across
batches. Other suites keep their original commands and platform availability.

**The budget is enforced.** When an invocation reaches `--budget`, the running
command and every process it started (pytest-xdist workers, npm's node) are
stopped, the stage gets no receipt, and the invocation exits 0 with
`Stopped at the end of the … budget` and what happens next:

- A stage that started late in the invocation, and so had only what was left
  of the budget, runs first in the next one. Only a unit that ran first, with
  the whole budget, is ever judged too long.
- A **test stage** (each backend batch, and `fluid`) that could not finish in a
  whole budget is split. Test stages run as *shards*: sorted lists of test
  files dealt round robin, stored in the state file, so a resumed run uses
  exactly the same partition. The shard that did not fit is halved; finished
  shards are kept. A stage this machine has timed above the budget starts as
  several shards, so a second run splits up front and wastes nothing; a stage
  never timed starts as one shard (up-front splits use measured durations, or
  the rate of this run's finished shards, never the 10-minute guess). A shard
  runs the suite's own command and directories, with the other files ignored
  (`scripts/ci/local_ci_batch.py`); a single shard runs the original command.
  Time spent waiting for the machine's shared pytest lock counts toward the
  shard's time, so a busy machine can make a shard look slower than it is.
- A unit that cannot be split (a non-test stage such as `frontend`, or one test
  file) and still does not fit a whole budget stops with exit 1 and `cannot be
  split further`. That is a time limit, not a test failure: no receipt and no
  failure status are recorded (a `pending` status from `--attest` stays). Run the
  same command once with a larger `--budget` that still fits the job's time
  limit (for example `--budget 44` in a 45-minute Monitor job), or with
  `--budget 0` (that stage alone, no limit) where nothing limits the run's
  time, then continue with the usual command. If it does not fit even then,
  report it.

**Interruption from outside** (the Monitor timing out, a closed terminal,
Ctrl-C, a reboot) is handled too. The running unit is written to the state
file before it starts, and `full-stages.beat` is refreshed every 30 seconds
while the invocation lives. SIGTERM, SIGHUP and Ctrl-C stop the process tree
and record how long the unit ran. After an outright kill, the last heartbeat
gives it. The next invocation reports `The previous invocation was stopped
during …` and treats a unit that ran first and used 90% of the time it had like
one stopped at the budget. A unit that had a whole budget and was killed twice
in a row is split (or stops as above, if it cannot be), whatever `--budget`
says. An invocation holds an OS file lock (`full-stages.lock`) for its whole
life, so a second invocation in the same worktree refuses to start while one
runs; the system releases the lock however the process ends, so a killed run
never blocks the next. State and receipts are written atomically and
flushed, and finished batches' map hits are kept beside them
(`full-stages-hits/`), not in the system temp directory.

Receipts live beside `passes.json` in `full-stages.json` in this worktree's Git
directory. Only a successfully completed stage or shard gets a receipt; an
interrupted or failed one is rerun. Every invocation requires a clean unchanged
checkout and runs the Python preflight. Revision/tree, interpreter path,
machine, worker count, audit mode and stage plan (including every backend
batch's and fluid's test files) must match to reuse receipts. Shards are not
part of that identity: they partition the same files. Changing any of those
starts a new run. If dependencies or external tools change in place, use
`full --step --restart` (plus `--attest` if applicable) once, then omit `--restart`
for subsequent stages. `--only` cannot attest or supply full-stage receipts.

`--attest` retains the clean current-public-main and update-reach requirements,
and checks them first, in seconds: right after the Python preflight, before
any commit status and before any suite. Partial work posts only pending/failure
statuses (one pending per invocation). Only after **all** stages pass, and the
finished shards of every test stage cover its files exactly once, does the
final stage write the full pass and post one success naming the tree (including
`local/windows-suite` on Windows). Attesting a completed set later rechecks
the same coverage. If main advances mid-run, update to it and
start over; old receipts cannot authorize the new revision.

The update-reach check needs only this clone's public history (see
[release-channels.md](release-channels.md)); no private checkout or archive
remote is used.

The last lines of each run list what this machine did not cover:

- Windows, when the run is not on a Windows worker. Edge publication does not
  wait for Windows; a stable release does (below). When DesktopWorker is off,
  Windows-only changes still merge and reach edge, and the gap shows in the
  pass record and in the ship-release preflight.
- On Windows, tests requiring POSIX executables or unavailable symlink
  privileges skip individually with their platform or capability reason.
  Desktop typechecks and unit tests run on Windows as well as Linux.
  `scripts/ci/windows_known_failures.txt` lists, grouped by cause, the tests
  that exercise Linux process, timing or file behaviour a Windows release does
  not depend on; Linux CI still runs them. A regression test requires every
  entry to name a real test. Fix a small Windows failure rather than listing it.
- Every text file checks out with LF (`.gitattributes`), except `.bat` and
  `.cmd`. On Windows, `local_ci.py check|full` refuses a checkout that still has
  CRLF from before that rule and prints the one-time command that rewrites it.
- macOS folder confinement and the iOS app: no Mac. The owner dispatches
  `ci-folder-confinement.yml` or `ios.yml` when a change needs them, usually
  before a release.
- The container image: the release workflow builds and verifies it, or run
  `python scripts/verify_container_postgres.py` where Docker is available.

An update-reach failure is acknowledged as before, with a pull request label
`update-reach:GROUP` (`local_ci.py` reads the PR's labels) or
`--allow GROUP` when running `scripts/ci/update_reach.py` directly.

A change to the installed desktop launcher's inputs (group
`windows-launcher`, which covers the packaged Windows and Linux apps) must also
raise `desktop/launcher.json` `version` in the same pull request. These inputs
include its import closure, runtime pages under `desktop/src/pages`, icon,
update trust key, `scripts/source-profile.cjs`, launcher policy fields, and the
production npm packages in `desktop/package-lock.json` (name, version and
integrity). Dev-only dependency changes do not count. The check also validates
`minimum <= version` and, when present, `start <= version` at both revisions. Otherwise the
check also fails `launcher-version`, and `update-reach:windows-launcher` does not
accept it. The only other way through is the owner's
`update-reach:no-launcher-change` label (or `--allow no-launcher-change`): the
change leaves what the launcher does unchanged, such as a move or a comment.
That label accepts both groups.

Changing the locked `node_modules/electron` version in `desktop/package-lock.json`
also fails `linux-electron`. Packaged Linux source updates keep the installed
Electron and its sandbox, so the owner must accept that a matching installer is
needed with `update-reach:linux-electron`. Unrelated lockfile changes do not
trigger this gate, and it does not by itself require a launcher version bump.


## Local security checks

Every `check` (including `--only`) and `full` first scans the whole working tree
(tracked files plus non-ignored untracked files) for leaked credentials. The
pre-push hook first scans the changed blobs in **every outgoing commit**, then
the whole working tree for branch pushes; no pass record can skip either. A token added and removed in separate commits
still blocks the push. Existing refs use the remote tip through the pushed tip.
New branches and tags exclude commits already on the local `main` tracking ref of
the remote being pushed to (`public/main` for `git push public ...`). If that ref
is unavailable, for example on a remote that was never fetched, they scan all
reachable history. The v4 hook marks its remote argument; ambient remote values
without that marker are ignored. The scanner checks the name against `git remote`;
unknown names, bare URLs and repository paths scan all reachable history rather
than using a tracking ref. A hook installed before v4 keeps using `origin/main`.
When `remote.X.pushurl` differs from its fetch URL, the boundary comes from the fetch side.
Tags are scanned; deletions need no scan.
The hook uses local Git objects only: it never downloads a scanner or contacts a
provider. Fetch the push remote's `main` before starting a branch so that baseline
is current. This boundary assumes a fresh fetch: if main was force-pushed back
and has not been fetched, the stale tracking ref can hide commits the remote no
longer has. That limitation also applied to the previous `origin/main` boundary.
The installed hook refuses a checkout missing the scanner/config or the required
security-gate version, including branches that predate these checks: update that
branch before pushing. Re-run `python scripts/local_ci.py install` to upgrade an
older installed hook. A branch push from a checkout whose hook is the one the
push remote's `main` carries also upgrades an older installed hook, so a new
requirement reaches a clone without anyone re-running install; a branch that
changes the hook does not, until it merges. The installer refuses to replace a newer shared hook unless
`install --force` is given. Installers on branches predating that version check
cannot enforce it; update those branches before running install. Each scanner
invocation has a 120-second deadline and its Git subprocesses have 15-second
deadlines; timeouts block rather than pass.

### Owner details

The repository is public, so a pushed commit publishes whatever it holds, even
on a branch that never merges. The push scan therefore also refuses the
maintainer's own setup details: machine names, private addresses and local
paths. `scripts/secret_scan.py` holds only SHA-256 digests of them
(`OWNER_DETAIL_HASHES`), so the guard does not publish what it guards.

For every outgoing commit the hook checks the changed files, their names
(submodule paths included), the commit message and the author and committer
identity (an unset Git identity falls back to the machine's host name). A pushed
annotated tag's message and tagger are checked too. A detail added in one commit and removed
in a later one still blocks the push: replace it with a generic example in the
commit that introduced it. Findings name the file, line and commit, never the
value. There is no allowlist.

`tests/test_public_release_files.py` runs the same matcher over every tracked
file in CI. That check needs about 15 seconds for the whole tree and sees only
the final tree after the push, so the hook reads the outgoing commits instead
and the working-tree scan stays a secret scan. The installed hook (v5) refuses a
checkout whose scanner predates this check: merge the current `main` into that
branch first. The hook cannot see pull request titles, descriptions or comments,
or a push made with `--no-verify`.

The vendored stdlib fallback, `scripts/secret_scan.py`, reads the deliberately
small gitleaks-compatible `.gitleaks.toml` ruleset. Gitleaks is not bundled or
available offline on all workers, so the gate needs no binary installation. It
matches AWS, GitHub, OpenAI/Anthropic/OpenRouter, Google, Cloudflare scoped-token
assignments, Telegram/Discord bot tokens, Slack bot/app tokens, Stripe live keys
and webhook signing secrets, password-bearing PostgreSQL URLs and PEM key
material. It is **not** gitleaks' full default/entropy ruleset or a proof that no
secret exists. Diagnostics show only rule, file, line and revision, never the
matching value: metadata is redacted too and control characters are escaped. Ignored local credential files are not whole-tree scan
inputs, but force-adding one makes it tracked and scanned.

For a false positive, add a `[[rules.allowlists]]` entry to the relevant rule in
`.gitleaks.toml`, with a reason, `condition = "AND"`, `regexTarget = "match"`, an
anchored `paths` regex for the specific fixture file and anchored `regexes` for
only the known fake value. Do not exclude entire test/docs directories or use a
real token as an allowlist. Spell the first character as a character class (for
example `[s]k-...`) so the config does not itself contain the matching token.
Short `sk-test`, malformed AWS placeholders and documentation preview tokens
(`v1.<uuid>.<ts>.<hex>`) do not match provider patterns. Add a regression test and
run `python scripts/secret_scan.py`; `--revision origin/main` scans the baseline.
If it is a real credential, revoke/rotate it and remove it from **all outgoing
commits**, not just the latest tree; do not print it in an issue or PR.

The dependency step is the networked part: `scripts/dependency_audit.py` installs
pinned `pip-audit==2.9.0` in checkout-local, ignored `venv/local-audit/` on first
use. It audits `requirements.txt`, any Fluid requirements files, and Fluid's
runtime dependencies from `fluid/pyproject.toml`. These are newly resolved
requirements, not an inventory of an existing worker. It also runs
`npm audit --audit-level=high --package-lock-only --ignore-scripts` for frontend,
scripts/source-publisher, browser-mcp, desktop and tools when their lockfiles exist, including
dev dependencies, without installing node_modules or changing lockfiles. Each
manifest prints one summary; PyPI advisory severity is reported as unknown
because pip-audit does not provide it. No dependency is upgraded automatically.
Python reports use the same bounded PyPI-timeout retry helper as hosted audits
(three attempts, 2s/4s backoff, 30s HTTP timeout, 180s total per manifest).
Raw registry diagnostics remain redacted from local summaries.

Findings and unavailable/timed-out audits **warn by default** until triaged.
`python scripts/local_ci.py check --strict-audit` fails on any Python advisory,
any npm high/critical finding, skipped Python packages or an unavailable audit.
Every explicit `check`/`full` refreshes the audit. Automatic pre-push checks never
run dependency audits, even without a cached test pass or when manifests changed:
they print a reminder to run `python scripts/local_ci.py check` for a fresh audit.
This prevents advisory-service/resolver stalls during an otherwise offline push;
the existing test suites may still need their own tools/dependencies. Secret
scanning is never skipped. Pass records record whether an audit was refreshed;
records from older security-gate versions are invalidated. This is local
protection, not GitHub push protection; the hook must be installed on each clone.

## Out-of-reach changes: draft first, owner acceptance before readiness

All other PRs open as real (ready for review) PRs against `main`, not drafts.

The pre-push update-reach check reads `gh pr view --json isDraft,labels`.
When the branch has no PR yet or its PR is a draft, an unreachable change is a
prominent **NOTE — OUT OF REACH**, not a push failure. The note names each group
and its required `update-reach:<group>` label. If `gh` is missing, unauthenticated
or cannot read the PR, the check says so and treats it as no PR for this local
push only. Other check failures still fail the push.

1. Push with the hook enabled and open a **draft** PR (`gh pr create --draft`).
2. Move the change into updated source/add a migration path, or ask the owner
   to accept each reported group by adding its `update-reach:<group>` label.
   An agent must not add the acceptance label on the owner's behalf.
3. Re-run `python scripts/local_ci.py check` and, only after acceptance and
   review, have the owner/release agent mark it ready. A ready PR without the
   required labels fails update-reach on subsequent checks/pushes. Cached test
   passes do not cache PR state or labels: pre-push reads them again.

If a later push to a real PR is refused because the change became out of reach,
convert it to a draft with `gh pr ready --undo <N>` and ask the owner for acceptance
as above.

**`gh pr ready` and `gh pr merge` themselves are not blocked; edge publication
is.** There is no GitHub-required PR check (PR CI remains off). The strict
backstop is `scripts/ci/edge_publication_gate.py::update_reach_readiness`, called
by `local_ci.py full --attest` before starting and again before posting success.
It verifies the signed published edge pointer, checks each first-parent main
change since that revision, and requires the matching labels on **that change's
merged main PR**, not a label on an unrelated PR. An unlabeled out-of-reach merge
cannot obtain a new `local/full-suite` success through this path; the error names
the PR and missing labels. In-reach commits need no PR API lookup. Missing,
incomplete or unavailable evidence for an out-of-reach commit refuses the
attestation. Every successful read stores the signed envelope atomically at
`~/.cache/ai-shuffle/verified-edge-manifest.json`. Both fresh and cached envelopes
use the updater's complete `verify_manifest` contract and the existing public
key; a bare cached revision is never trusted. If the feed is unavailable, the
cached envelope is reverified and used with a warning, so already-published
out-of-reach changes do not need GitHub again during an outage. Local release
tags are never publication evidence and cannot advance this baseline.

With neither live nor cached publication evidence, the check warns and examines
all first-parent changes since repository bootstrap, rather than guessing an
unpublished range. This fallback requires complete Git history: a shallow clone
refuses with `git fetch --unshallow origin` as the recovery instruction, because
its oldest visible commit is not proof of repository bootstrap. Partial clones
also need readable historical content: a failed lazy blob fetch refuses
classification, rather than treating a file as absent. Restore access to the
promisor remote or use a complete clone before retrying.
An entirely in-reach history passes without PR API calls;
out-of-reach changes still need their own acceptance labels. This cold-cache
case can conservatively recheck older history, but never skips an unpublished
out-of-reach merge. A pointer outside the candidate's first-parent history
refuses attestation.
This does not revoke an already-posted status
if labels are removed later; the existing publisher consumes the owner's status.

## Full suite on main, and nightly publication

Nightly publication waits for a full local pass on the exact revision it ships.
On a clean checkout of the current public `main` (resolved by repository URL), on any worker:

```bash
python scripts/local_ci.py full --attest
```

This runs every suite, rebuilds the backend test map that later selections
use, and posts the commit status `local/full-suite` (pending while it runs,
then success or failure) through `gh`. "Publish desktop source update"
runs at 12:00 AM New York time or on owner dispatch. It selects the newest owner-authored
successful status on protected main's **first-parent** history, strictly newer
than the verified published revision (`scripts/ci/edge_publication_gate.py`).
A merge during a full run no longer wastes the ancestor's pass: that exact tree
can ship, but later untested commits wait for their own attestation. One pass
covers every PR merged up to its revision, never subsequent changes. A newer
attested candidate takes precedence over an older run finishing late. Missing,
pending or failed evidence leaves the existing nightly unchanged.

The gate rechecks eligibility before signing and writing; the publisher also
atomically checks the database pointer and enforces increasing signed sequences.
An older revision cannot become a newer update merely by finishing later. See
[release channels](release-channels.md) for the selection rules.
`local_ci.py` warns when main has moved when it posts pending/success/failure,
and explains that only an eligible ancestor may ship at the next scheduled run.
This does not block bare `gh pr merge`, start publication, or waive update-reach.
Until an eligible pass exists the gate adds an "Edge publication refused"
warning, and DeployStatus repeats it.

Run it before a nightly update is wanted, not after every merge. A status
change does not start publication; the next schedule or owner dispatch reads it.

For a coordinated merge, use the optional read-only preflight first:

```bash
python scripts/ci/edge_publication_gate.py --merge-check && gh pr merge N --merge
```

It refuses a recent owner-created pending full-suite marker on current main,
unknown marker age, or main movement during the check. Markers over two hours
old warn instead of indefinitely blocking merges after a crashed run. Foreign
statuses are ignored. This is not a GitHub merge lock: direct merges and a
merge immediately after the check remain possible, which is why publication
also independently supports safe ancestors and rechecks its own pointer.

## Before a stable release

- Main CI must have passed on the release commit: the push run of `ci.yml`
  (the full suite, on GitHub) on that exact commit, with its `CI` job green.
  `release.yml` checks this in its preflight and again before each staged
  activation (`release_preflight.verify_suite`). An owner `local/full-suite`
  success counts too, and an owner `local/full-suite` failure vetoes the
  commit. No local Linux or Windows pass is required; `windows-suite.yml`
  and `local_ci.py full` remain optional diagnostics.
- Main stays open during a release. A cancelled main run (a newer merge
  replaced it) does not count, so tag a commit whose run finished green:
  `ship_release_status.py` names the newest one, and
  `ship_release_status.py --candidate <sha>` checks every gate (main CI, live
  smoke) on that revision instead of main's tip. Later merges ship in the next
  release and never reset the gates, so no session has to hold its merges.
- Mac-only checks, when the release changes them: `ios.yml` and
  `ci-folder-confinement.yml`.
- The Linux `backend-linux` local suite runs both container runtime and image
  contracts serially. `check` runs their plain cases for container/startup changes;
  `full` runs the plain cases and, when local PostgreSQL binaries are available,
  the real-PostgreSQL functional cases by default. Checkpoint and FAST-shutdown
  timing measurements require
  `LOCAL_CI_CONTAINER_PRESSURE=1 python scripts/local_ci.py full`.
  These create disposable clusters, not connections to a configured database.
  A full run with a requested PG/pressure opt-in but no binaries fails clearly
  (`LOCAL_CI_CONTAINER_PG=1` remains a way to require binaries). Missing coverage
  gets an explicit note; disabled measurements name #350 and their opt-in.
  Staged full receipts include both opt-ins in their identity, so changing them
  reruns the gate. Checkpoint observations use a dedicated 60-second lab command
  budget, not the product's generic 10-second SQL budget. Independently selected
  FAST-shutdown measurements dirty the database and call the production
  60-second shutdown path while pressure writers are still active, recording only
  checkpoint timing lines from PostgreSQL. #533 measured a clean shutdown at
  30.865 seconds with 22.377 seconds spent syncing; the former 30-second deadline
  could kill a progressing checkpoint. The bounded 60-second wait retains the
  forced-stop/error fence. Compose and docker-run examples allow 120 seconds for
  app cleanup (30+5), Chromium (5+5), PostgreSQL (60+5), and overhead. No manual
  pre-shutdown CHECKPOINT is needed; FAST already requests an immediate one.
  Failure to acquire
  an idle interval produces an explicit lab-precondition skip, not a product failure;
  observation deadlines and real FAST-shutdown failures remain failures with
  distinct diagnostics.
  The manual hosted backend job still covers other network-database and agent
  isolation contracts when a local run cannot answer the release question;
  do not dispatch it to discover failures.
- The release workflow itself builds and verifies the container image, the
  buyer install and the Windows installer on a clean Windows runner (see
  [release-channels.md](release-channels.md)).

## Manual workflows

Every workflow other than the release and edge publication is
`workflow_dispatch` (or called by a release). They exist for the cases above
and for platform checks a local machine cannot run, for example
`android.yml` for emulator verification, `desktop.yml` for the packaged
Windows preview (or, with `verify_stable_installer`, the stable installer's
Stable/Nightly choice in silent installs), `ci-browser-workspace.yml` and `container-postgres.yml`.
Dispatch one only when a local run cannot answer the question, never to find
out whether tests pass.

## UI journeys and visual regression

Both run in `ci-frontend.yml` on free standard runners and feed the required
`CI` verdict. The journeys have no path filter. The
visual comparison runs on every pull request; the journeys a pull request runs
are selected from its changed files, a push to main runs the journeys for what
changed since main last passed, and the daily and dispatched runs run all of them.

### UI journeys

The `JavaScript contracts, docs and frontend audit` job runs
`node frontend/tests/journeys/select.mjs --check` from the repository root on
every PR. It fails if a journey lacks its own rule in `map.json`, a rule names
an unknown journey, or a glob matches no tracked file. The default shallow
checkout is sufficient: validation uses `git ls-files`, not commit history.
Before checking the checkout's map, the same required job runs
`node --test frontend/tests/journeys/select.test.mjs`: temporary maps exercise
the exported validator and real CLI, requiring exit 0 for a valid map and exit 2
for an unmatched glob, a rule-less or unknown journey, and a rule missing its
`why`. The policy test rejects job- or step-level conditions, `continue-on-error`
and shell overrides on this check, and keeps `contracts` in both the aggregate's
`needs` and its expected-results list.
This validates the selection metadata the pull request selection below relies on.

`Select UI journeys` (`python3 -m scripts.devloop.ci matrix --shards 8`) decides
what a run needs and prints three outputs: `only` (`*` for every journey, else
the journey names), `shards` (the shard numbers that got a file) and `key`
(`all`, or a hash of the selected names, which names the selection in a pass
record).

- A scheduled run, a dispatch and any other caller run **every** journey.
- A pull request runs the journeys `select.mjs --ci --named-only` names for
  its changed files: the union of every matching `map.json` rule. The files
  are the merge commit's own changes (`git diff HEAD^1 HEAD` on GitHub's merge
  of the branch into its base, hence `fetch-depth: 2`; a rename lists both
  paths). The `all` rules and the unmapped fallback below are left to the run
  on main, so a pull request's selection is always a subset of main's.
- A push to main runs the journeys `select.mjs --ci` names for the files
  changed since the nearest earlier commit that `ci.yml` passed on (hence the
  full history, `fetch-depth: 0`), with that commit's `map.json` as the base
  copy. Besides the rules, a file matching an `all` rule (the harness,
  `select.mjs`, this workflow, `scripts/devloop/**`, the core chat surface and
  the session event stream) selects everything. Every journey held at that
  commit: it ran there, or that run narrowed the same way from an older green
  commit. When no such commit is found among the last 30 green runs on main,
  every journey runs.
- A push then starts **no** shard when a pull request left a `journeys` record
  for the same tree with the same `key` (or with `all`): the same journeys
  already passed on these exact files. A pull request leaves that record when
  its selection and all its journey shards succeed, so it stands for the push
  only when main's selection is the pull request's.
- On a push to main, a changed non-test file under `unmapped_runs_all` (`frontend/src/**`,
  `frontend/static/**`) that **no** rule covers also selects everything: the
  map says what a file needs, it does not prove an unlisted UI file needs
  nothing. Files outside those globs that no rule covers (docs, most backend
  code) select nothing. Only main's selection widens like this; a pull request
  and a local `select.mjs` keep naming what the rules name.
- An edit to `map.json` is judged against the base's copy
  (`git show HEAD^1:frontend/tests/journeys/map.json`): the other changed files
  select what **either** copy names, so an edit can add journeys to the run but
  cannot drop one the base map requires. If the base copy cannot be read, the
  edit selects everything.
- If the merge diff or the selection cannot be read, or the answer is not
  usable, every journey runs. Nothing fails open to "none".

Only the shards with a file start (`matrix.shard` is the `shards` output), and
each repeats the same split with `--only`. With an empty selection the
`UI journeys` job is skipped; the aggregate accepts that only when
`Select UI journeys` succeeded with `shards` equal to `[]`, and requires
success in every other case. A regression in a journey the pull request did
not select is caught by the run on main before the nightly is published.

`UI journeys (N/8)`: each shard installs the Python and JavaScript
dependencies (pip/npm caches) and Chromium (browser-mcp's pinned
playwright-core build and its OS packages, both cached), builds and stamps the
desktop UI, then runs
`python -m scripts.devloop.ci journeys --shard N/8 --only <selection> --retry-failures`. That starts a fresh dev
instance (`python -m scripts.devloop up --ci`: real app, its own throwaway
PostgreSQL 16 from the runner's `/usr/lib/postgresql/16/bin`, seed data, the
scripted fake AI, loopback only), waits for its ready line and `status`, runs
the shard's `frontend/tests/journeys/*.journey.mjs` files in Chromium, then
`down`. The plan step splits the selected journey files across the eight shards by
measured hosted runtime, longest first, each file exactly once
(`python -m scripts.devloop.ci plan --shards 8 --only <selection>`). On a pull
request only, the plan job also splits a heavy file into parts of about 2.5
minutes (`name.journey.mjs#k/n`, every n-th case from k) while that shortens the
longest shard and no shard holds two parts of one file. It lists each split
file's cases once and passes every part its exact case ids (the `parts` output,
`--parts` on the shards, run with `--case`), so each case runs exactly once. A
failed part retries only its own cases, budgeted by its share of the file's
runtime. Main's runs, selected or full, never split a file. The checked-in medians are
in `scripts/devloop/journey_weights.json`, when the current unfiltered `--list`
case count matches the recorded inventory. New files and changed case counts
use the current count times the measured median seconds per case. For stale measurements the estimate is also at least the
old runtime, scaled by the old per-case cost when the case count grows. Thus a
grown slow file cannot silently keep its old short runtime or become cheaper
because of the global median. Only that file switches to the fallback; matching
inventories keep their hosted medians. The fallback is reported on stderr, and
historical timing/count rows stay unchanged: estimates are not measurements.
Feature PRs may add/remove cases without hand-measuring or waiting for a green
post-merge run; refresh matched green evidence afterward. The normal headroom
bound still applies to the resulting estimates. Planned loads in estimated minutes appear in the
job log and step summary (excluding instance setup/teardown); stdout remains
the JSON partition consumed by the workflow. A shard with no file stops after
the plan, and a plan with no journey file at all fails.

Eight free standard-runner shards run the whole suite: 75 journey files
(most cases run once, on desktop at full speed; a case adds a phone or
throttled run only when the bug it guards needs one). The
planner keeps its bounds: 30 seconds of setup, the full 180-second retry phase
and 180 seconds of teardown inside the unchanged 1500-second step, plus the
120-second prediction error allowed by the hosted calibration. The Dec 5 cut
removed 42 journey files and 454 cases that repeated a unit test, measured
layout geometry or frame timing, or ran one flow at every viewport and
throttle. The suite had been 111 files and 1,659 case runs over nineteen shards
of about 20 minutes each. The weights were refreshed from main's run
49982794359 (Dec 17, every journey on four shards of 339–417 seconds): about
1,480 seconds of journeys in total, about 185 seconds on each of the eight
shards, and the longest file (`watch-confirm`) 163 seconds. A shard also pays
about two minutes of setup (dependencies, Chromium, the desktop UI build, the
dev instance), so a run of every journey takes about five minutes per shard.
Main's runs never split a file; a regression test still refuses any file
estimated above 600 seconds.

The `Phone app journeys (N)` shards run the phone- and fold-width cases in the
built phone app. The plan cuts those cases into shards of about 90 estimated
seconds (each file's measured desktop seconds per case; phone cases run about
a third slower than that), at most eight: every phone-width case, about 230
estimated and 300 hosted seconds, makes three shards. Each phone shard builds
both UIs (about two minutes) before its cases run.

Refresh after journey runtime changes, using one or more recent green
`ci.yml` run IDs of pushes to main with authenticated `gh`, in a checkout of the runs'
revision (for example a detached checkout of the newest run's commit):
`python -m scripts.devloop.ci refresh-weights RUN_ID [RUN_ID ...] [--out PATH]`
(`--out` writes elsewhere and leaves the checked-in file alone). A matching
case count does not show that a timing still describes the code: a journey, or
the runtime under it, can get slower with the same cases. So each run's
revision is compared with the checkout (committed, uncommitted and untracked
changes) over the journey workload: `app`, `fluid`, `frontend`, `browser-mcp`,
`tools`, `requirements*.txt`, `scripts/devloop` (including `ci.py`) and
`.github/workflows/ci-frontend.yml`, without documentation, unit tests, the
weights file and the journey selection metadata. The workflow and `ci.py` count
because they set how journeys run (for example `JOURNEY_SHEETS`), so editing
either drops every earlier sample. A changed
journey file, or a module it reaches by relative import (for example
`runner.mjs`, `lib/*.mjs` or its `.cases.mjs`), drops that run's samples for
the journeys that import it. Any other workload change, or a revision this
checkout cannot compare, drops every sample from that run before its logs are
downloaded. This reads
timestamped whole-job logs from the runs' logs archives, measures each
`[ci] running <file>` through its own completed case-count footer (including
the last journey, excluding instance teardown), and stores median seconds per
journey. A footer may include the runner's `, N known bug` clause only when
passed plus known-bug cases equals the positive total. The fallback is the
median of each sample's seconds divided by its total case count, including
known-bug cases. Each run must be a completed green push to `main` from
`ci.yml` on **attempt 1**: re-runs (`attempt != 1`) are refused because
GitHub's logs archive contains only the latest attempt's jobs. Pull request and
other runs are refused because their headSha does not name the checkout.
Within a run, a shard job with a retry marker anywhere in its log (including
after unterminated output), or with an unfinished or failed journey, adds no
samples at all; a duplicate measurement refuses the run. A sample counts only
when its case count matches the file's current unfiltered `--list` count;
both planning and refresh refuse unreadable case lists rather than fabricating
a one-case inventory. Runs may each lack files (a push to main runs only the
journeys its change selects), so samples are combined per file across runs. A
file with no usable sample keeps its existing entry and the case count it was
measured at, so planning still treats it as stale, and a file without one
keeps the case-count fallback. Files no longer in the checkout are dropped;
stderr names every skipped sample and kept file. Nothing is written when no run
supplies a usable sample. Estimates are not first-attempt time limits: keep
measurements current and check headroom against the unchanged 25-minute journey
step on the five standard hosted runners. A shard's first pass must finish
within 19 minutes to keep the full retry budget.

After the shard finishes, CI retries only failed cases, once, on the same
instance. It passes exact `--case=<id>` selectors (including viewport and
throttle), never substring `--only`. A journey without a usable per-case
summary is a whole-file retry target. Exact-case groups run before whole-file
groups, regardless of shard order. Known-bug verdicts keep their existing
meaning and are not retry targets. More than **3 failed cases/crashed files
across the shard** skips retry and fails immediately. Three ordinary retries
take far less time than re-running a shard (the current per-case median is
`seconds_per_case` in the weights file). Crashed files count as one target, but all
retries share a hard **180-second phase budget**, further limited by the
remaining 25-minute step budget with **180 seconds reserved for teardown**.
A whole-file retry is skipped when its measured estimate in
`journey_weights.json` exceeds the time left (also capped by the journey
timeout), or when it has no usable measured estimate. There is no case-count
fallback for a crashed file: skipping leaves it **crashed and the job red**,
records the reason in the summary, and leaves time for other retry targets.
No step/job timeout was increased. A retry that crashes, times out, omits a
selected case or runs extra cases cannot turn the job green.

Every case's text timeline (marks, state changes, anomalies) is printed in
the job log; each failed attempt also goes to the job summary. Cases that
pass only on retry emit a GitHub warning and appear under **Passed on retry
(flaky journeys)**: investigate these signals just as before (issue #975 was
a real bootstrap race, not an excuse to ignore a retry). A second failure
fails the job with both attempts' errors. On failure **or any retry**, even
when green, the shard uploads `ui-journeys-<N>` (3 days): separate
`attempt-1/` and `attempt-2/` directories contain
`journeys/<journey>/<case>.txt`, keyframe contact sheets (`.jpg`), error
screenshots and `logs/<journey>.log`; root `summary.json` records both
verdicts, and `devloop.log` is the instance's whole log. A clean first pass
does not upload an artifact. The retry flag is opt-in: local `run-all.mjs`
and the CI driver without the flag still run once.

**Main retries too:** on main `ci.yml` calls `ci-frontend.yml` with the same
retry behavior. A main run that passes only on retry can authorize nightly
publication. On **push-to-main runs only**, the last step of the `CI`
job (after the verdict, so it adds no queued job) reads the root `summary.json` receipts from the existing `ui-journeys-<N>`
artifacts and records each recovered journey + full case ID (including
viewport/throttle). A crashed file without per-case evidence retains the
receipt's `(whole journey)` identity. A first-pass success, an unrecovered
failure, or a skipped retry is not recorded. The runner's accepted
`known-bug` verdict on retry remains accepted and is reported as such.

**One retry does not open an issue.** Every recovered case is written as a
comment to one closed bot issue, the ledger (`UI journey retries on main
(occurrence ledger)`, found by its hidden `ui-journey-flake-ledger:v1` marker
and created closed on first use). A case gets its own issue only when it has
recovered in 3 distinct main runs within 14 days, this run included
(`THRESHOLD` and `WINDOW_DAYS` in `scripts/devloop/journey_issues.py`). A case
whose issue is already open gets a comment on every run. A closed issue
reopens only after 3 runs since it was closed, so closing one as not planned
holds until the case keeps flaking. Only the bot's own ledger comments count.
A rerun of a workflow run is never recorded again (the ledger is read back to
when that run was created, if that is before the 14 days), and it counts only while
its original entry does: inside the 14 days and after the close. If the
ledger cannot be read or written, the step warns and opens nothing new.

Open **and closed** issues authored by `github-actions[bot]` match when
the body contains that case's complete stable hidden marker, **or** when the
exact generated title matches and the body has no complete
`ui-journey-flake:v1:` case marker. Partial or damaged markers do not block title
recovery. A renamed title cannot override another case's complete marker.
Markers in anyone else's issues/comments are ignored. If more
than one bot issue matches, reporting warns and uses the lowest-numbered open
issue, or the lowest-numbered closed issue if none is open. Each new workflow
run adds a comment with the latest run link and commit to an open issue; a
closed issue that reaches the threshold again is reopened with a note that it
came back. Before choosing a target, per-case run
markers (`<!-- ui-journey-flake-run:<run-id>:<case-hash> -->`) in the bot's own
bodies/comments across **all matching issues** deduplicate each case's reruns,
even if cases share an issue or a duplicate was closed between attempts. The
existing `bug` label is used if present; no label is created or required.
Public issue text contains only journey/case IDs, both attempt
outcomes, the run link and commit, **never raw logs, errors or evidence paths**.
The full evidence still expires after 3 days.

The reporting step uses `always()`, so a recovered case is still reported when
another shard/job is red. On a cancelled run the step before it waits (non-blocking) for the cancelled
jobs to stop, because a cancelled shard still uploads its receipts. GitHub
force-stops a cancelled job five minutes after the cancel, the gate job
included, so the wait gives up after 90 seconds (two-minute step limit) and
the two-minute reporting step still fits: a shard that has not finished
uploading by then is not collected, which only costs this advisory report. It is non-blocking (`continue-on-error`): an
API/reporting failure emits a warning and cannot change the verdict or prevent
nightly publication. Only the `CI` job has `issues: write` (beside
`actions: write` for the verdict); workflow defaults and all PR jobs remain
read-only. Reporting has a two-minute step deadline, no dependency
installation, and does not run any tests again. An unexpectedly ineligible non-dry-run
execution warns rather than silently disabling reporting.

Read-only end-to-end reporting probe against a real main run (no issues or
comments are written):

```sh
python -m scripts.devloop.journey_issues --repository HobbyCoders/ai-shuffle --run-id <run-id> --dry-run
```

This reads real run metadata, artifacts, the ledger and matching issues, and
prints `record` for a case still under the threshold. For an already
downloaded artifact directory, add `--receipts <directory>` with `--dry-run`;
its immediate `ui-journeys-<N>/summary.json` files are read, not nested
per-attempt summaries. A malformed row is warned about and skipped without
losing valid rows in the same receipt. Corrupt, oversized or expired artifacts
also warn. An artifact without a root retry receipt is a plain-log no-op, as
is a clean run without any journey artifacts.

Run locally with
`python -m scripts.devloop.ci journeys --build` (see
[the dev loop](../internal/dev-loop.md#ci-mode-and-the-journey-driver)), or
one journey against your own instance as its README says.

### Visual regression screenshots

`Visual regression (4 viewports)` runs `node tests/visual-regression.mjs
--strict`: the standalone fixtures (Git panel, turn navigator, side panel,
composer, usage rows) at desktop (1440×900), phone (412×915) and the Galaxy
Z Fold 6 inner (884×1104) and cover (360×882) screens, with the panel or
popover under test opened, the page clock frozen, animations off and web
fonts settled, each compared with `frontend/tests/visual-baselines/`.
`--strict` also fails a render with no baseline.

A pixel counts as changed when a colour channel moves by more than 8. A
render fails when more than 0.2% of its pixels changed, or when one connected
area of changed pixels reaches 8 pixels (`frontend/tests/visual-diff.mjs`,
unit-tested by `visual-diff.test.mjs` in the same job). The area limit
catches a small real change the share misses: ten moved 1px rail ticks were
under 0.08% and left the `turn-navigator` baselines stale for five days
(#1644). In the pinned container a render of an unchanged fixture matches its
baseline exactly or differs only below the channel threshold (99 CI renders,
2026-11-13 to 2026-11-15), so the limit does not flake. A render under both
limits that still differs is reported as `ok, N px differ (largest area M px)`
in the job summary, so a drifting baseline is visible before it fails.

Renders must be identical run to run, so the job runs in the official
Playwright container `mcr.microsoft.com/playwright:v<version>-noble`, where
`<version>` is browser-mcp's locked playwright-core: that pins the Chromium
build, the OS and its fonts. The committed baselines are that container's
renders; a render on your own machine differs slightly (fonts, GPU), so
local runs are for before/after comparisons of your own, not for producing
baselines. A guard test fails when the image tag and playwright-core drift
apart; bumping playwright-core means updating the tag and refreshing the
baselines in the same PR.

On failure the job uploads `visual-regression-<sha>` (3 days; on a pull
request `<sha>` is the run's merge commit, not the PR head, so download by
pattern as below): `renders/`
(this run's image of every fixture and viewport), `diffs/` (changed pixels in
red over the dimmed baseline) and `report.txt`. To accept an intended change
(or a new fixture), copy the renders into the baselines and commit them in
the same PR; they are test fixtures, not PR evidence, so the no-screenshots
rule in docs/internal/CONTRIBUTING.md does not apply to them:

```bash
gh run download <run-id> -p 'visual-regression-*' -D /tmp/visual
cp /tmp/visual/visual-regression-*/renders/*.png frontend/tests/visual-baselines/
```

Look at the renders and diffs before committing: accept only what the change
meant to change. Locally, `cd frontend && npm run test:visual` (or
`node tests/visual-regression.mjs <fixture>`) compares against the baselines
and `--update` overwrites them with your machine's renders (do not commit
those).
