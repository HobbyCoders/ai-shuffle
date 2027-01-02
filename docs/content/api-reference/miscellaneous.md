<!--
title: Miscellaneous
description: Tags, analytics, git, GitHub, files, settings, and other endpoints
order: 18
-->

# Miscellaneous API

Additional API endpoints for tags, analytics, git operations, settings, and more.

## Owner identities and spending limits

These shared services use the owner-only `/api/v1/owner` prefix:

- `GET /api/v1/owner/limits` reads the daily spending cap, job time limit and today's spend.
  These two limits are the only money and run-time limits for background work: the
  agent, its duties and tasks, watches and the chats they start have none of their own.
- `PATCH` or `PUT /api/v1/owner/limits` changes only supplied limit fields. Disabling
  the daily cap requires `confirm_spend_limit_off: true`; it is not a model-facing tool.
- `GET /api/v1/owner/agents` lists the names of ordinary agents.
- `PATCH /api/v1/owner/agents/{id}/identity` changes only an ordinary agent's name, preserving
  the agent's prompts, tools, model and other configuration.
- `GET /api/v1/owner/agent` returns the owner's always-on agent (name, conversation
  session, quiet hours, models, `status`, `waiting_count` and `needs_reply`), or `null`
  when none has been created. `waiting_count` is the number of actions waiting for the
  owner. `needs_reply` is true while the agent waits for the owner to write back in the
  conversation: after its own `NotifyDevices` request, or after a post that asks for an
  answer. A duty or task run marks its result that way (`DutyOutcome`, with outcome `post`)
  only when it cannot continue without one. An older worker's copy has no `needs_reply`;
  read that as false. On a worker other than the agent's own it returns the
  published copy with `remote: true`. If two workers that each created an agent are
  paired, every worker treats the one created first as the agent. The other is set
  aside for good: it is kept, but its chat becomes an ordinary chat and it posts
  nothing; its duties stop with a reason that says another worker's agent is kept,
  and its posts not yet delivered are dropped. If the agent's worker later leaves
  the account, there is no agent until one is created again.
- `POST /api/v1/owner/agent` creates that agent on an always-on worker (optional
  `worker_id`), with its conversation as a no-project chat pinned there, or returns the
  existing one, wherever it lives. Before creating, it asks every worker on the account
  whether it already holds the agent. A deleted conversation is replaced, and the
  conversation can't be moved, unpinned, deleted, settled, snoozed or archived
  (`DELETE /api/v1/sessions/{id}` and `PATCH /api/v1/sessions/{id}/active` answer `409`;
  `POST /api/v1/sessions/batch-delete` skips it and deletes the rest). Renaming the
  agent renames its conversation too. Nothing else creates the agent. `409` when
  no always-on worker is available, when a worker on the account is offline (creation
  can't confirm no agent exists), or when the chosen worker needs an update.
  In the app, while no agent exists, a new chat's **Runs on** menu ends with
  **Start your agent on** the worker it shows; once created, the agent is a row pinned
  above the sidebar's lanes on every worker, and its posts arrive in its conversation.
  During its quiet hours (22:00 to 07:00 unless changed by asking the agent) posts are
  held. A post with an action card is the exception: the card is shown in the
  conversation at once, and only its phone and Telegram alert waits for quiet hours to
  end. Asking the agent for a morning brief ("give me a morning brief at 7") creates
  one duty, confirmed on the usual duty card; nothing creates it otherwise, and asking
  again changes it. It runs at the end of quiet hours by default, on the agent's
  drafting model when one is set. When quiet hours end the brief arrives first, headed
  "Morning brief" and the date, with the held posts beneath it in the order they were
  made, and a linked phone is told once. Without a brief, or with it paused, the held
  posts arrive when quiet hours end. A brief that fails or has nothing to say does not
  keep them waiting: they arrive when its run ends, or 15 minutes after quiet hours
  end at the latest. The phone is told once for the morning even when the agent's
  chat already waits on you; a brief that arrives after that is a post like any other.
  A task the agent keeps working on may hand work only to the projects named on the card
  you confirmed for it. The task's background run asks first: a card shows the project,
  the whole prompt and the model, and the chat starts, in Ask mode, only after you approve
  it. The one exception is asking the agent yourself, in a message you type in its
  conversation, to start that chat for the task: your message is the approval. A coding
  chat started for a task is the task's chat for good. What it spends is shown on the
  task's card, and it counts toward your daily spending limit like any background job:
  when that limit, or the per-job time limit, is on and reached, the chat's unattended
  turns stop and new ones are refused, while turns you type there are never counted or
  refused. A task has no budget of its own. Ending a task (cancelled or done) does not
  stop its chat: it can finish what it is doing and be used afterwards.
  The chat cannot be moved to another worker.
- `PATCH /api/v1/owner/agent` with `{"name": "..."}` renames that agent, from any worker
  (others pass it to the agent's own worker). The name is trimmed and is one line of 1 to
  80 characters; anything else is `422`. The sidebar row on every worker, the
  conversation's title, notifications and the name the agent knows itself by all follow,
  and clearing the conversation or restarting keeps it. Answers the agent as `GET` does.
  `409`, with nothing renamed, when there is no agent or when its worker is offline or
  needs an update. If its worker received the request but its answer was lost, the `409`
  says to check the name before trying again. In the app, the agent conversation's title
  menu offers **Rename…**; asking the agent works too, for names of up to 40 letters,
  digits and spaces.
- `DELETE /api/v1/owner/agent` retires the agent, from any worker (others pass it to the
  agent's own worker). The agent is set aside for good: its duties stop with the reason
  "The agent was retired" (alert watches made in the chat keep running), posts not yet
  delivered are dropped, the row leaves every worker, and its conversation becomes an
  ordinary chat that can be renamed, settled or deleted. Answers `{"retired": true}`, or
  `{"retired": false}` when there was no agent. `409` when the agent's worker is offline
  or needs an update. A new agent can be started afterwards; it gets a new conversation.
  In the app, the agent conversation's title menu offers **Retire agent…**, which asks
  first.

Both reads and writes require owner authentication (API keys are refused), and writes
require same-origin CSRF validation. Installed clients and older workers can still use
`/api/v1/assistant/limits` and `/api/v1/assistant/agents` (including the identity suffix)
as thin aliases with identical authorization. Those aliases can be removed in a later
release after clients upgrade. They do not restore a hidden home, research API or a
special live agent. Historical spending tables, peer accounting names and stored
conversational-approval event subtypes remain unchanged.

## Saved memories

The installation owner can manage long-term saved facts from Remember/Recall
(not project `AGENTS.md` files). Ordinary API users and mobile keys cannot access
these routes. A valid agent preview cookie may read them, but cannot edit or
forget memories, even when it also has owner credentials.

### GET /api/v1/memories

Returns `{"items": [...], "limits": {"text_chars": 2000, "when_chars": 140}}`.
The read does not count as a recall or change storage. An absent store returns
an empty list. Active and archived facts visible on this worker are included,
newest `updated_at` first; internal coexistence-answer rows and facts restricted
to another worker are excluded.

Each item contains:

- `id`, `revision`, `metadata_version`, `text`, and `when` (null if no written
  applicability line). `metadata_version` is an opaque token for what
  `revision` does not count: the when-line, apply-to-every-chat flag, and
  replica conflict and replacement state.
- `status`: `active` or `archived`; `tier`: `user` (owner-saved, no expiry),
  `agent` (durable), or `learned`.
- `source`: `user`, `tool`, `session`, or `manual`.
- `scope`: `global` or the stored project key; `scope_label` is `All projects`,
  the resolved project name, or `Other project` (never a path or opaque key).
- `always`, `this_worker_only`, and integer `uses`.
- `created_at`, `updated_at`, `last_recalled_at`, `expires_at`: epoch seconds,
  with missing/zero times normalized to null. Owner-saved facts have no expiry.

History, internal keys, replication clocks and deletion records are not exposed.

### PUT /api/v1/memories/{memory_id}

Send `{"text": "The corrected fact.", "when": "When this fact applies", "expected_revision": 1, "expected_metadata_version": "<from the list>"}`.
All four fields are required; `when: null` keeps the existing line. The response
is the updated item in the list shape. An owner edit makes the fact owner-saved,
shared across workers and active (including an archived fact). Scope and the
apply-to-every-chat flag are preserved, not editable through this route.

A text/tier correction increments `revision`. A when-only edit of an already
owner-saved fact uses the store's separate metadata stamp, so its `revision` and
`updated_at` remain unchanged and its `metadata_version` moves. A copy opened
before either change is refused with `409`. Existing owner-saved facts can still be corrected
when the owner-saved tier is full; promoting another fact requires a free slot.

### DELETE /api/v1/memories/{memory_id}?expected_revision=1&expected_metadata_version=TOKEN

Returns `204` with no body. This is explicit Forget: it removes the live/archived
fact and retained history, purges older memory journal evidence, and records a
replicated deletion barrier to stop stale workers or later saves resurrecting
it. It does not erase source conversations or provider logs. Deleted facts
cannot be restored through these routes.

All error responses have a plain-English `detail` string: `404` for unknown or
hidden facts; `409` for a stale revision, deletion barrier or owner-saved capacity
conflict; `422` for invalid text/applicability lines (including secrets), missing
fields or invalid revisions; and `503` when storage is unavailable. Writes need
owner authentication and same-origin validation, just like other owner settings.

## Tags

Organize sessions with custom tags. **Auth:** Required for every tag endpoint.

### GET /api/v1/tags

List all tags.

```bash
curl http://localhost:8000/api/v1/tags \
  -H "Authorization: Bearer aih_your_key"
```

### POST /api/v1/tags

Create a tag.

```bash
curl -X POST http://localhost:8000/api/v1/tags \
  -H "Authorization: Bearer aih_your_key" \
  -H "Content-Type: application/json" \
  -d '{"name": "bugfix", "color": "#ef4444"}'
```

`name` is 1 to 50 characters. `color` is a `#rrggbb` hex color (default `#6366f1`). Returns `201` with `id`, `name`, `color`, `created_at` and `updated_at`.

### GET /api/v1/tags/{tag_id}

Get one tag. Returns `404` for an unknown tag.

### PATCH /api/v1/tags/{tag_id}

Rename or recolor a tag. Send `name`, `color` or both; fields you leave out keep their value.

```bash
curl -X PATCH http://localhost:8000/api/v1/tags/tag-1a2b3c4d \
  -H "Authorization: Bearer aih_your_key" \
  -H "Content-Type: application/json" \
  -d '{"color": "#22c55e"}'
```

### DELETE /api/v1/tags/{tag_id}

Delete a tag. Returns `204`, or `404` for an unknown tag.

### POST /api/v1/tags/session/{session_id}/{tag_id}

Add a tag to a session.

### DELETE /api/v1/tags/session/{session_id}/{tag_id}

Remove a tag from a session.

## Search

Session search lives under Sessions: `GET /api/v1/sessions/search/query?q=...` (see [Sessions](/docs/api-reference/sessions#search-sessions)). There is no `/api/v1/search` endpoint.

```bash
curl "http://localhost:8000/api/v1/sessions/search/query?q=authentication&limit=10" \
  -H "Authorization: Bearer aih_your_key"
```

## Analytics

### GET /api/v1/analytics/summary

Get a usage summary (session counts, message counts, etc.).

**Auth:** Required. API users see only their own usage.

### GET /api/v1/analytics/costs

Get a cost breakdown. `group_by` is `profile` (by agent, the default), `user` or `date`; `start_date` and `end_date` (`YYYY-MM-DD`) narrow the range.

**Auth:** Required. API users see only their own usage.

### GET /api/v1/analytics/trends

Get usage trends over time.

### GET /api/v1/analytics/top-sessions

List the highest-usage sessions.

### GET /api/v1/analytics/providers

Get turns, tokens and estimated cost per provider (Claude, ChatGPT/Codex, OpenAI, xAI/Grok, OpenRouter, custom endpoints) for `start_date`..`end_date`. Each item has a `billing` (`subscription`, `api`, `mixed` or `unknown`; a subscription's cost is what the same usage would cost at API prices) and a `cost_status` (`estimated`, `partial`, or `unknown` when the model has no known price, in which case the cost is missing rather than zero). `inferred_query_count` counts turns recorded before per-provider tracking, which are attributed to their session's current provider.

**Auth:** Required. API users see only their own usage.

### GET /api/v1/analytics/export

Download the per-provider usage for `start_date`..`end_date` as CSV: one `day` row per provider per day, then one `range_total` row per provider. `estimated_cost_usd` is blank when the cost is unknown.

**Auth:** Required. API users see only their own usage.

## Usage Limits

### GET /api/v1/usage/limits

Get the latest usage readings: the Claude windows the Claude CLI reported while it ran (in its own stream, and after each turn through AI Shuffle's Claude Code mod), and the last saved reading for each other provider that has one. A plain read never waits on a provider; rows that are due are refreshed in the background. Read again while `provider_refreshing` is `true` to get the new rows as they arrive.

Which providers get a row:

- **ChatGPT (Codex) sign-in:** the subscription windows, read from the provider's own replies. Nothing extra is requested.
- **OpenRouter:** the model key's spend and limit. With an [OpenRouter usage key](/docs/api-reference/model-providers#openrouter-usage-key), a second row (`<provider name> account`) shows the account credit balance.
- **SuperGrok sign-in:** the subscription allowance.
- **OpenAI API:** no credit or spend row is shown. ChatGPT/Codex subscription usage is separate and unchanged.
- **xAI API:** real prepaid remaining, cycle usage and spending limit with a separate management key (official); the inference key resolves the team.
- **fal.ai:** the account credit balance, read with the [fal.ai API key](#post-apiv1settingsintegrationsfal-ai) the media tools use. No extra billing key is needed.
- **Kimi API keys and MiniMax M Plan keys:** the account balance and the plan's remaining quota.

Kimi Code, MiniMax API, OpenCode Go and OpenCode Console keys get no row: the vendors document no usage or balance API, so they are never polled. Each enabled one is listed in `usage_links` instead, with a one-line note and the vendor's dashboard page.

Without balance access, xAI API keys get no row. Other OpenAI-compatible hosts and the Anthropic API key report only per-minute rate limits and get no row. Rows of a deleted provider are dropped.

**Auth:** Required. Every reading is the owner's subscription and provider billing, so an API key gets an empty reading (`"available": false`, no `windows`, `"providers": []`, `"usage_links": []`) and its request never starts a refresh. The agent tool `GetUsage` likewise returns nothing in an API key's session.

**Query parameters:**

| Parameter | Type | Description |
|-----------|------|-------------|
| `refresh` | boolean | Ask for a refresh now (the usage popover sends this when it opens). Default `false` |

```bash
curl "http://localhost:8000/api/v1/usage/limits?refresh=true" \
  -H "Authorization: Bearer aih_your_key"
```

`refresh=true` is limited:

- Each server worker starts at most one refresh every 30 seconds. Inside that window the endpoint returns the cached rows.
- A refresh skips a provider whose row was refreshed or attempted in the last 30 seconds, including by another worker that shares the database.
- Each credential still makes at most one request per provider interval (300 seconds, or 900 seconds for OpenAI Admin).
- Synchronized billing keys schedule a first refresh after commit. Successful normalized readings are shared across workers using the same credential; `observed_at` and `source_worker` identify the original observation, not the time it was received.
- For a configured API balance with no reading, `status` is `pending` until a first attempt, `deferred` when the shared budget delays it, or `unavailable` on failure. `last_deferred_reason` is a fixed category; no retry deadline is advertised. Existing readings remain `fresh`/`stale` at their original age.
- On the Claude side nothing is requested: the stored windows are saved and sent to connected clients again, at most once every 30 seconds.

**Response fields** (among others):

| Field | Description |
|-------|-------------|
| `windows[].observed_at` | Epoch ms when the Claude CLI last reported this window. Each window has its own, so an old window still shows its age after a newer event updates another one. A repeated identical reading moves it too; the shared copy other devices read is updated at most once a minute per window. A window the CLI reports as rejected counts as fully used even when the report has no utilization. The same field appears in `snapshots[].windows[]` |
| `windows[].source` | Which route last reported this window: `cli_stream` (the rate-limit events in the CLI's stream, sent only when a window moves a whole point or its status changes) or `claude_mod` (AI Shuffle's Claude Code mod, after each turn and at most once a minute while a window holds still). The newer reading wins whichever route sent it. `null` on windows saved before this field existed. The same field appears in `snapshots[].windows[]` |
| `providers` | The provider rows described above. `null` when the cached rows could not be read; keep the rows you already show instead of clearing them |
| `providers[].status` | `fresh` (read within the provider's interval), `stale` (older, or the last attempt failed), `unavailable` (failed with no reading yet) or `never_fetched` |
| `providers[].last_error_kind` | Why the last attempt failed: `billing_access_denied`, `missing_credentials`, `timeout`, `unavailable` or `unsupported`; `null` after a success. After `billing_access_denied` or `unsupported` the provider is not asked again until its key changes |
| `providers[].last_success_at` | Epoch ms of the last successful reading (same as `fetched_at`) |
| `providers[].last_attempt_at` | Epoch ms of the last attempt. A failed attempt moves only this field |
| `providers[].cooldown_until` | Epoch ms before which a refresh, forced or not, serves this cached row instead of asking the provider again. `null` when a refresh may ask now, and while a refused capability is paused (see `last_error_kind`) |
| `provider_refreshing` | `true` while a refresh is running |
| `usage_links` | Enabled keys that have no meter, each with `provider_id`, `provider_name`, `provider_type`, `kind` (`kimi_code`, `minimax_api`, `opencode_go` or `opencode_console`), `note` (the line the usage popover shows), `dashboard_url` (the vendor's usage page) and `subscription`. A key on a custom endpoint is not listed. `null` when the provider list could not be read; keep the links you already show. Older servers omit the field |

When a Codex or SuperGrok banked reset is used (`POST /api/v1/model-providers/{provider_id}/codex/rate-limit-reset-credits/consume`, or `.../grok/...`) and the outcome is `reset`, the windows the reset refilled are served refilled: `utilization` 0 and `resets_at` `null` until the provider reports the new window. They are picked from the row's windows (for SuperGrok only the weekly one; never a retired 5-hour window whose reset has passed): 100% used first, then shown as 100% (99.5 or more), then the rest (within each, a live reading before one whose reset has passed), taking a whole group only while it fits in the reset's `windows_reset` count (without a count, every window shown as 100%). When the count cannot tell windows apart, as with two live windows at 100% and a count of 1, none is refilled. For 15 minutes a later reading that still shows one of those windows full does not bring it back. The other windows keep their last reading until the provider next reports usage.

## Claude subscription resets

A Claude subscription can have two kinds of reset: banked resets, held as grants that each have a number of resets and a use-by date, and the 5-hour reset, which clears the current 5-hour window a set number of times a week. These endpoints read and use them for the Claude Code CLI signed in on this worker.

A banked grant has a `kind`: `weekly` (clears the weekly limits), `session` (clears the 5-hour window), `full` (both) or `fable`. A Fable reset refills the Fable allowance and gives back what Fable used on the weekly limit; it does not reset the whole week.

Each call reads the CLI's current sign-in for that one request and sends it only to Anthropic. AI Shuffle never refreshes, stores or returns it. When the sign-in has expired, the endpoint answers `409` and asks you to run a Claude turn, which lets the CLI refresh it. On macOS the CLI keeps its sign-in in the Keychain, which AI Shuffle does not read, so these endpoints answer `409` there.

**Auth:** Owner only for every endpoint in this section.

| Method | Path | Body | Notes |
|--------|------|------|-------|
| `GET` | `/api/v1/usage/claude/resets` | | Both kinds of reset, and `used_percent` per limit |
| `POST` | `/api/v1/usage/claude/resets/weekly` | `grant_id`, `idempotency_key`, optional `account_key` | Spend one banked reset, whatever its `kind` |
| `POST` | `/api/v1/usage/claude/resets/session` | `{}` or `account_key` | Use the 5-hour reset |

The status response. `weekly` holds the banked grants; `weekly` or `session` is `null` when the account has no such reset. The three `account_` fields describe the account the resets belong to (the sign-in they were read with): `account_key` is an opaque value that stands for its organization and email together, and `account_email` and `account_org` are for display. Each is `null` when the CLI did not report it:

```json
{
  "weekly": {
    "eligible": true,
    "ineligible_reason": null,
    "at_limit": true,
    "exhausted": ["seven_day"],
    "grants": [
      { "id": "launch", "label": "Launch bonus", "resets_total": 3, "resets_left": 2, "starts_at": null, "ends_at": "2026-10-30T12:00:00Z", "clears": ["seven_day"], "kind": "weekly", "gives_back_weekly": false, "paused": false, "usable_now": true, "use_requires_limit": true, "blocking": [] }
    ],
    "next_grant_id": "launch",
    "weekly_resets_at": null,
    "cooldown_until": null
  },
  "session": {
    "eligible": true,
    "ineligible_reason": null,
    "available": true,
    "next_available_at": null,
    "weekly_resets_at": null,
    "resets_per_week": 1
  },
  "account_key": "5f1c0a9be27d4c38a1b6e09d7c2f4a13",
  "account_email": "owner@example.com",
  "account_org": "Example Team"
}
```

A grant is usable when `usable_now` is true. A grant with `use_requires_limit` opens only while a limit it clears is hit (`at_limit`); one without it can be used early. The 5-hour reset's `ineligible_reason` is `not_at_wall` until the 5-hour limit is hit.

The banked-reset body is JSON with two required strings: `grant_id` (lowercase letters, digits, `-` or `_`, at most 40) and `idempotency_key` (letters, digits, `-` or `_`, at most 64). Any other field is `422`, except the optional `account_key`. Reuse the same `idempotency_key` when retrying, so a retry cannot spend a second reset.

Send the status response's `account_key` back as `account_key` on either claim. Two accounts can hold a grant with the same id and a spent reset cannot be returned, so when Claude Code is signed in to a different account by then, or to a different organization under the same email, the claim answers `409` and spends nothing. Without the field the claim is made for whichever account the CLI is signed in to.

```bash
curl -X POST http://localhost:8000/api/v1/usage/claude/resets/weekly \
  -H "Authorization: Bearer $OWNER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"grant_id": "launch", "idempotency_key": "b7e1c9d2-reset-1"}'
```

**Banked-reset response:** `{"result": "reset", "reason": null, "resets_left": 1, "cleared": ["seven_day"], "weekly_resets_at": null, "cooldown_until": null}`. `result` is `reset`, `already_used`, `not_limited`, `cooldown`, `ineligible` or `unavailable`.

**5-hour response:** `{"result": "reset", "next_available_at": null}`. `result` is `reset`, `already_used`, `not_limited` or `ineligible`.

After a `reset`, the cleared windows in [usage limits](#get-apiv1usagelimits) show as unused until the CLI next reports them.

**Errors:** `409` the CLI is not signed in, its sign-in has expired, it cannot be read on this machine, it lacks the profile scope, or it is signed in to a different account or organization than the claim's `account_key`. `429` too many reset requests. `502` Claude's reset service is unavailable. On a claim, `502` means that Claude did not confirm the reset (no answer, or one that does not say whether a reset was used): it may or may not have been used, so read the status again and retry a banked reset only with the same `idempotency_key`.

## Resets used by an agent

An agent can use one of your resets with its `UseUsageReset` tool when you tell it to. The reset is for the account in use. For example, say "use a Claude reset" or "if usage is below 10%, use a ChatGPT reset". AI Shuffle checks two things itself before anything is used:

- **Less than 10% left.** A limit the reset clears must have less than 10% left. AI Shuffle asks the provider at that moment, with the sign-in the reset will be used on. Otherwise the reset is refused, even if you asked for it.
- **You asked.** Your newest message in that chat (or in the chat whose task it is) must be a plain request, written as an ordinary sentence, that names the provider, such as "use a Claude reset", "reset my Codex usage" or "if usage is below 10% use a ChatGPT reset, then keep going". It must be typed here by the owner of this install and be under 24 hours old. One message allows one reset per provider. Anything else, such as a longer message, a file name or list that spells the same words, a request that names no provider or two of them, or a newer message after it, gets you an approval prompt instead, in every permission mode. No saved rule answers that prompt, and only the owner can approve it, on its card in the app: not a preview link, an API key, someone else's device, a voice call or a chat reply.

Sessions that run on an API key cannot use resets. If the provider does not confirm whether a reset was used, your message counts as spent and the agent is told not to try again: check **Settings > Usage**. Another reset then needs a new message or your approval.

## Git Integration

A git route that takes a `worktree_id` query parameter accepts only a worktree of the project in the path; a worktree of another project returns `404`, the same answer as an unknown id.

A git or GitHub route given a subagent's `session_id` (a Task or Swarm child's chat) returns `403`, on this worker and when forwarded to the worker that runs it. So do moving or handing off that session, `Continue here` (adopt) and turning on auto-merge for it.

### GET /api/v1/projects/{project_id}/git/status

Get git status for a project. A missing project or session checkout returns `409` (previously `503`), with a detail explaining how to restore or select a checkout. A failed Git probe or unreadable repository metadata still returns `503`, with a cause-specific detail.

For an unbound project subfolder inside an enclosing repository, status returns `200` with `is_git_repo: true`, `enclosing_repository_root` naming that root, and `mutations_blocked: true`. Its file lists are empty: parent-wide changes are not exposed through the subfolder. Open the named repository root as a project to use Git controls. Other checkout-scoped Git actions on that subfolder return `409`. A project with its own nested repository behaves like any repository root (`enclosing_repository_root: null`). Plain folders return `is_git_repo: false`; unavailable checkouts still return an error.

```bash
curl http://localhost:8000/api/v1/projects/proj_abc123/git/status \
  -H "Authorization: Bearer aih_your_key"
```

**Response:**
```json
{
  "is_git_repo": true,
  "current_branch": "main",
  "is_detached": false,
  "is_clean": false,
  "staged": [{"file": "src/app.py", "status": "M"}],
  "modified": ["README.md"],
  "untracked": ["new-file.txt"],
  "ahead": 0,
  "behind": 0
}
```

A staged file's `status` is the git index code: `A` (added), `M` (modified), `D` (deleted), `R` (renamed, listed under the new path), `C` (copied) or `T` (type changed, for example a file replaced by a symlink). `untracked` lists a directory that holds only new files once, as `dir/`; `/git/changed-files` lists each file in it. The response also carries `head_commit`, `remote_url` and `differs_from_base`. If git does not answer in time, the last status read in the previous five minutes is returned; with none, the request fails with `503`.

### POST /api/v1/projects/{project_id}/git/commit

Commit changes.

```bash
curl -X POST http://localhost:8000/api/v1/projects/proj_abc123/git/commit \
  -H "Authorization: Bearer aih_your_key" \
  -H "Content-Type: application/json" \
  -d '{"message": "Fix bug", "include_unstaged": true}'
```

### GET /api/v1/projects/{project_id}/git/graph

Get the commit graph (history).

### GET /api/v1/projects/{project_id}/git/branches

List branches.

### POST /api/v1/projects/{project_id}/git/branches

Create a new branch.

```bash
curl -X POST http://localhost:8000/api/v1/projects/proj_abc123/git/branches \
  -H "Authorization: Bearer aih_your_key" \
  -H "Content-Type: application/json" \
  -d '{"name": "feature-x"}'
```

`start_point` (optional) is the branch or commit to start from.

### DELETE /api/v1/projects/{project_id}/git/branches/{branch_name}

Delete a branch. Add `?force=true` to delete a branch that is not fully merged. The checked-out branch cannot be deleted.

### Other git operations

**Auth:** Required. Unless noted, these also accept optional `worktree_id` or `session_id` query parameters to act on a worktree or a session's checkout instead of the project folder. The write operations return `{"success": true, "message": "..."}`. Fetch, pull, push, stage, unstage and discard add `status` (the fresh git status), and pull, stage, unstage and discard add `diff_stats`.

| Method | Path | Body or query | Notes |
|--------|------|---------------|-------|
| `POST` | `/git/checkout` | Body: `{"ref": "main", "auto_stash": false}` | Switch branch or commit in the project folder. Returns `409` for uncommitted changes unless `auto_stash` is `true`, and also with it if stashing could delete files in another checkout. Not allowed with `worktree_id` |
| `POST` | `/git/fetch` | Query: `remote` (default `origin`) | `409` for a missing checkout or active worktree/branch; `503` for a failed checkout probe, unknown activity, or unreachable worker (the detail identifies the cause); `502` if the Git remote cannot be reached. Background fetch skips checkouts whose status reports `mutations_blocked` |
| `POST` | `/git/pull` | Body: `{"remote": null, "strategy": "merge", "auto_stash": false}` | Omit `remote` (or pass `null`) to fetch and integrate the tracked upstream; without an upstream, falls back to `origin/<branch>`. An explicit remote uses `<remote>/<branch>` and must not start with `-` (otherwise `422`). An unresolvable configured upstream is refused, not replaced with `origin`. `strategy` is `merge` or `rebase`. Returns the actual `target` ref. If shallow history hides the merge base, the error asks for `git fetch --unshallow` or `--deepen`. Unrelated histories return `success: false` and a `share no history` message without changing HEAD or the working tree. Conflicts are auto-aborted: `success: false`, `has_conflicts: true`, `conflicts` lists the affected files, and `message` names the target and says nothing changed. If abort or stash restoration fails, the message reports that failure instead. `auto_stash` is refused after the fetch, with your branch and files unchanged, if stashing could delete files in another checkout. An abort failure after auto-stashing identifies the stash as the location of saved changes. If integration succeeds but restoring the stash fails, `success: true` and `warning: true` tell clients to show a warning rather than a success notification |
| `POST` | `/git/push` | Body: `{"remote": "origin", "branch": null, "set_upstream": false, "force": false}` | `branch` defaults to the current branch and must be a plain branch name: a refspec (`:main`, `+main`, `a:b`) or a name starting with `-` returns `400`. `remote` is letters, digits, `.`, `_` and `-`, and must not start with `-` |
| `POST` | `/git/stage` | Body: `{"files": ["src/app.py"]}` | |
| `POST` | `/git/unstage` | Body: `{"files": ["src/app.py"]}` | Keeps the changes in the working tree |
| `POST` | `/git/discard` | Body: `{"files": ["src/app.py"]}` | Reverts the files; untracked files are deleted. Of an untracked folder, only the files Git lists as new are deleted: ignored files stay. Another Git checkout (a chat's worktree, a clone) is never touched, whether it is the entry itself or inside it; `success` is then `false` and `message` names it, and the other files are still discarded. Optional `file_statuses` maps a file to `modified`, `staged` or `untracked`; otherwise it is read from git status |
| `GET` | `/git/diff-stats` | Query: `include_unstaged` (default `true`) | Returns `additions`, `deletions`, `files_changed` |
| `GET` | `/git/changed-files` | Query: `scope=working` (default) or `scope=base` | Returns `files` (each with `file`, `status`, `category`, `additions`, `deletions`, `is_binary`), `total_additions`, `total_deletions` |
| `POST` | `/git/file-diff` | Body: `{"file_path": "src/app.py", "staged": false, "scope": "working"}` | Returns `file`, `diff` (unified diff), `is_binary`, `truncated` |

Paths in the table are relative to `/api/v1/projects/{project_id}`.

For task review, use `scope=base` on changed-files and `"scope": "base"` in the file-diff body, with `session_id` in the query for both. This scope reads only that session's checkout on its owning worker; it never substitutes the project folder or a caller-supplied legacy worktree. An unreachable owner returns `503`, a missing checkout returns `409`, and an omitted session returns `400`.

Base scope compares the current checkout with the merge base of HEAD and the default branch, using the same default-branch discovery as Git status. It prefers `origin/<default>` over the local default branch. Both responses include `base_ref` and the full `merge_base` SHA used for that request. Refs are resolved on each request, so a later fetch or base-branch move is reflected without waiting for the status cache. No fetch is performed by these reads. Detached HEAD, no configured remote, missing default-branch refs and unrelated history return `409` with an explanation.

The file list includes committed changes since the merge base, staged and unstaged changes, and untracked files. Each row has `category: "base"`, `change_origin: "committed"`, `"uncommitted"` or `"both"`, and `original_file` for a rename (otherwise omitted). These are review rows, not staging categories. File diffs show the combined merge-base-to-working-tree change; `staged` is ignored in base scope. A file touched in both layers remains listed even if its net diff is empty. If a committed deletion is recreated as an untracked file, the diff includes the deletion followed by the new-file patch. Binary files are marked instead of rendered, and text diffs retain the 50,000-character truncation limit. Outside base scope, the new metadata fields are omitted and existing response shapes and staging behavior are unchanged.

```bash
curl -X POST http://localhost:8000/api/v1/projects/proj_abc123/git/pull \
  -H "Authorization: Bearer aih_your_key" \
  -H "Content-Type: application/json" \
  -d '{"strategy": "rebase"}'
```

### POST /api/v1/projects/{project_id}/git/init

Turn the project folder into a git repository. Optionally commit its files and create a GitHub repository as `origin`.

**Auth:** Required. Optional query `session_id` acts on that session's checkout.

```bash
curl -X POST http://localhost:8000/api/v1/projects/proj_abc123/git/init \
  -H "Authorization: Bearer aih_your_key" \
  -H "Content-Type: application/json" \
  -d '{"create_initial_commit": true, "create_github_repo": true, "github_repo_name": "my-app"}'
```

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `create_initial_commit` | boolean | `true` | Commit every file as "Initial commit"; also creates a commit for an empty folder |
| `create_github_repo` | boolean | `false` | Create a GitHub repository (needs `github_repo_name` and a signed-in GitHub CLI) and push the initial commit to it |
| `github_repo_name` | string | | Up to 100 characters |
| `github_private` | boolean | `true` | Make the GitHub repository private |
| `default_branch` | string | `main` | Name of the first branch. Letters, digits, `.`, `_`, `/` and `-`, starting with a letter, digit or `_` (`422` otherwise) |

Returns `success`, `message`, `repository_id`, `github_repo_url` and `github_repo_name`. Returns `400` if the folder already contains Git metadata or GitHub is not signed in.

Missing Git identity fields use commit-scoped defaults: the owner's saved profile name (or `AI Shuffle`) and `noreply@ai-shuffle.invalid`. Configured fields are kept; no local or global Git identity is written. If initialization fails before a GitHub repository is created, only this request's `.git` metadata is rolled back, leaving project files intact so the action can be retried. This is filesystem cleanup, not a database transaction; a registration record may remain and is reused on retry. Commit failures include Git's diagnostic text. GitHub authentication is checked before any local initialization. Once a GitHub repository is created, the local repository is kept too: a failed push names the created repository and tells the user to push again from the Git panel, with `origin` already configured. Neither repository is deleted. On cancellation, cleanup waits briefly for the running operation; if it has not finished, metadata is kept rather than deleted underneath Git.

### POST /api/v1/projects/{project_id}/git/clone

Clone a remote repository into the project folder. The folder must not already be a repository.

**Auth:** Required. Optional query `session_id` acts on that session's checkout.

```bash
curl -X POST http://localhost:8000/api/v1/projects/proj_abc123/git/clone \
  -H "Authorization: Bearer aih_your_key" \
  -H "Content-Type: application/json" \
  -d '{"clone_url": "https://github.com/acme/my-app.git"}'
```

`clone_url` (required, up to 500 characters) is an HTTPS or SSH URL. Returns `success`, `message` and `repository_id`; `400` if the folder is already a repository, `500` if the clone fails.

Which sources a caller may clone (`400` otherwise, before anything is cloned):

- **API keys** may clone only HTTP(S) or SSH remotes (`ssh://...` or `git@host:path`). A local path or `file://` URL answers `400` with `API keys can clone only HTTPS or SSH remotes`.
- **The owner** may also clone a local path or a `file:///absolute/path` URL, but only when it resolves inside the workspace or a project folder (`400`: `A local clone source must be inside the workspace or a project folder`). A relative path is read from the clone's target folder.
- **Everyone** is refused a `git://` URL or any other scheme (`Unsupported clone URL: use an HTTPS or SSH URL`), any `<transport>::` remote helper such as `ext::` or `fd::` (`Refusing unsafe clone URL scheme ...`), a value starting with `-`, and a `file://` URL with a host or `%`-encoding.

Credentials in an HTTPS URL (`https://user:token@host/...`) are redacted from the message, from error text and from the logs. No `remote_url` the server stores or returns includes them, neither the repository record nor `git/status`. Only the clone's own git remote in `.git/config` keeps them, so fetch and push go on working. The user in an SSH URL (`git@host:...` or `ssh://git@host/...`) is kept.

### POST /api/v1/projects/{project_id}/git/generate-commit-message

Write a commit message for the current changes with AI.

**Auth:** Required. Optional query `worktree_id` or `session_id`.

Body: `{"include_unstaged": true}` (default `true`; `false` uses only staged changes). Optional `model` selects a native alias or `prov:<providerId>:<modelId>` for this request; omitted uses the Settings text-generation binding. Returns `{"message": "..."}`.

### POST /api/v1/projects/{project_id}/git/generate-pr-description

Write a pull-request title and description from the branch's commits with AI.

**Auth:** Required. Optional query `worktree_id` or `session_id`.

Body: `{"base_branch": "main"}` (default `main`). Optional `model` selects a native alias or `prov:<providerId>:<modelId>` for this request; omitted uses the Settings text-generation binding. Returns `{"title": "...", "body": "..."}`.

### POST /api/v1/projects/{project_id}/git/generate-branch-name

Suggest a branch name for a task.

**Auth:** Required

```json
{ "message": "The login page times out after 5 seconds", "prefix": "fix" }
```

`message` (required) is 1 to 2000 characters. `prefix` is optional (for example `feat`, `fix`, `chore`): a letter or digit followed by up to 31 letters, digits, `_` or `-`. Without it, or when it is not in that form, one is chosen from the message. Returns `{"branch_name": "fix/login-page-timeout", "display_name": "Login Page Timeout"}`. If AI is unavailable, the name is made from the plain words the message starts with: letters and underscores, joined by hyphens, or by an apostrophe between two ASCII letters (as in `don't`), where one trailing mark such as `.`, `,` or `:` is allowed. It stops at the first word that holds a digit, dot, colon, slash, `@`, quote mark or other symbol. This keeps most paths, addresses, keys and quoted names out of the name, but it is a heuristic: plain words typed before them still appear. The web and phone composers name a new chat's branch this way on the device and do not call this endpoint.

### POST /api/v1/projects/{project_id}/git/ship

Ship It: commit all changes, push, open a pull request (or reuse the open one), merge it, and optionally clean up. It runs in the background; the response is the first snapshot of the operation.

**Auth:** Required

```bash
curl -X POST http://localhost:8000/api/v1/projects/proj_abc123/git/ship \
  -H "Authorization: Bearer aih_your_key" \
  -H "Content-Type: application/json" \
  -d '{"merge_method": "squash", "cleanup": true}'
```

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `include_unstaged` | boolean | `true` | Stage all changes before committing |
| `generation_model` | string | Settings default | Native alias or `prov:<providerId>:<modelId>` used for both commit and PR generation |
| `merge_method` | string | `squash` | `merge`, `squash` or `rebase` |
| `base_branch` | string | repository default | Base of the pull request |
| `draft` | boolean | `false` | Open the pull request as a draft |
| `cleanup` | boolean | `false` | Remove the worktree, or delete the local branch, after the merge. Sessions still running in a worktree are stopped first. A worktree with another checkout inside it is kept. In the project folder, cleanup is skipped while another session is busy |
| `worktree_id` | string | | Act on this worktree instead of the project folder |
| `session_id` | string | | Act on this session's checkout |

```json
{
  "operation_id": "3f9c2a...",
  "status": "running",
  "steps": [
    { "id": "commit", "label": "Commit changes", "status": "running" },
    { "id": "push", "label": "Push commits", "status": "pending" },
    { "id": "create_pr", "label": "Create pull request", "status": "pending" },
    { "id": "merge", "label": "Merge pull request", "status": "pending" },
    { "id": "cleanup", "label": "Clean up branch", "status": "pending" }
  ],
  "result": null
}
```

Returns `400` when the project has no GitHub remote or the current branch is the base branch, `409` while another Ship It or Finish runs for the project, and `502` when GitHub cannot be reached.

### POST /api/v1/projects/{project_id}/git/finish

Finish: push and merge the open pull request for the current branch as it is, then optionally clean up. The working tree must be clean and the branch must have an open pull request (otherwise `400`). Steps: `guard`, `push`, `merge`, `cleanup`.

**Auth:** Required

Body fields: `merge_method` (default `squash`), `cleanup` (default `false`), `worktree_id`, `session_id`, as for Ship It. Same response and errors as Ship It.

### GET /api/v1/projects/{project_id}/git/operations/{operation_id}

Poll a Ship It or Finish operation until `status` is `done` or `error`.

**Auth:** Required. Optional query `session_id`.

Returns the snapshot shown above. Each step's `status` is `pending`, `running`, `done`, `error`, `warning` or `skipped`, with optional `error` and `detail`. When done, `result` can hold `pr_number`, `pr_url` and `worktree_deleted`. Finished operations are kept for 10 minutes, then return `404`.

### GET /api/v1/projects/{project_id}/git/pr-state

The pull request for the current branch.

**Auth:** Required. Optional query `worktree_id` or `session_id`.

```json
{
  "current_branch": "fix/login-timeout",
  "has_github": true,
  "open_pr": { "number": 42, "title": "Fix login timeout", "url": "https://github.com/acme/my-app/pull/42", "draft": false, "state": "OPEN", "mergeable": true },
  "merged_head_sha": null,
  "pr_lookup_failed": false,
  "stale": false
}
```

`has_github` is `false` without a GitHub remote or a signed-in GitHub CLI. `mergeable` is `null` while GitHub is still computing it. With no open pull request, `merged_head_sha` is the last merged pull request's head, so already-merged work can be recognized. When GitHub cannot be reached, `pr_lookup_failed` is `true`; `open_pr` is then the last known answer with `stale: true`, or `null` when none is known, which means unknown rather than "no pull request".

Answers are kept for 45 seconds. An older answer, up to five minutes old, is returned at once while one background lookup per branch replaces it, so the next request sees the new state. Committing, pushing, creating, merging or closing a pull request through the app (including Merge when green), signing in or out of GitHub, and switching the project's repository clear the kept answers, so the request after it looks GitHub up again.

### Worktrees

Worktrees give a session its own branch and folder. Create one with [`POST /api/v1/sessions/with-worktree`](/docs/api-reference/sessions#worktree-sessions).

Safe local checkout reclaim keeps uncommitted or unpushed work, protected or busy
branches, processes inside the checkout, and recently active checkouts. Apply must
match the previewed `{path, head_sha}` pairs and rechecks safety before removal.
A branch counts as integrated when it is contained in the default branch, when
merging it changes nothing there (a squash merge), when every one of its commits'
changes is already there (`git cherry`, only for branches with no merge commits),
or when GitHub shows a pull request merged into the default branch at that commit
or containing it. Ignored files also keep a checkout, except for the
already-handled dependency folders (`node_modules`, `venv`, `.venv`), known tool
caches (`.pytest_cache`, `__pycache__`, `.svelte-kit`, `.ruff_cache`, `.mypy_cache`,
`.hypothesis`, `.turbo`, `.parcel-cache`, `.eslintcache`, `*.pyc`, `*.tsbuildinfo`)
and a `build` or `dist` folder directly beside a `package.json`. Other ignored
content (`uploads`, `mockups`, `.env*`, a `dist` folder with no `package.json`)
keeps the checkout, and the reason names it, for example `holds ignored files:
uploads/ (4 files)`. Unignored files still count as uncommitted work.

The automatic pass (on by default; `WORKTREE_AUTO_RECLAIM_ENABLED=false` turns it
off) runs every 2 hours over every local project, at most 50 checkouts and 2
minutes per project, and applies a decision only after it has held for 24 hours.
Besides integrated checkouts it also removes:

- a worker checkout (`chore/task-*`) that a reviewer moved to another commit
  (detached, or `gh pr checkout`), when its own branch has no commits, the tree is
  clean, the commit it shows is pushed, integrated or part of a pull request,
  every other commit it visited is pushed, and its starting commit is still held by
  another branch or the default branch;
- local branches with no worktree that the app or `gh pr checkout` named
  (`chore/task-*`, `task/<session id>`, `chore/chat-*`, `pr702`, `pr702b`, `pr-702`) and that
  are proven integrated, or whose tip is pushed and is the exact head of a merged
  or closed pull request, and that no active session or open pull request uses.
  Branches you name yourself are never touched;
- a worker checkout that still holds unintegrated work after the worker and its
  parent session have been idle for 7 days, with no open pull request. Its work,
  uncommitted files included, is first committed to a snapshot kept at
  `refs/fluid-archive/<branch>`; resuming that worker restores it, and
  `git branch <branch> refs/fluid-archive/<branch>` restores it by hand. Chat
  checkouts, named branches and checkouts holding a nested Git repository are never
  archived, and once removal of an archived checkout has started its snapshot ref
  is never deleted. If that removal stops part-way, the checkout is kept and its
  reason (and a resumed worker) gives the snapshot ref and the restore command.

Every branch delete is a compare-and-delete against the tip that was checked.

**Auth:** Required for every worktree endpoint.

| Method | Path | Query | Notes |
|--------|------|-------|-------|
| `GET` | `/git/worktrees` | `include_status` (default `true`), `focus_worktree_id` | Returns `worktrees` and `total`. With `include_status`, each existing worktree has `git_status` (`is_clean`, `current_branch`, `modified_count`, `staged_count`, `untracked_count`), `status_checked_at` and `status_error`. Statuses come from a server-side cache: only worktrees with recent session activity, the one named in `focus_worktree_id`, and any whose checkout changed (an agent turn ended in it or a Git action ran there) are re-read, so an idle worktree's status can be older than the response. Rows with status `completed`, `archived` or `deleted` are never read. `status_error` is set when the last read failed; that worktree is retried on a back-off of up to 30 minutes |
| `GET` | `/git/worktrees/{worktree_id}` | | One worktree |
| `DELETE` | `/git/worktrees/{worktree_id}` | `keep_branch` (default `true`) | Remove the worktree folder; `keep_branch=false` also deletes its branch. Returns `success` and `message` |
| `POST` | `/git/worktrees/{worktree_id}/reopen` | | Recreate a removed worktree on the same branch. After a folder change, automatic recreation requires the original app-managed path, original Git checkout and branch tip kept at cleanup. Removed external worktrees must be reopened manually. `400` if it cannot be recreated |
| `GET` | `/git/worktrees/{worktree_id}/files` | `path` (default root), `show_hidden` (default `false`) | List a folder in the worktree. Returns `files` (each with `name`, `type`, `size`, `path`, `modifiedAt`), `path`, `worktreeId`, `worktreePath` |

Paths in the table are relative to `/api/v1/projects/{project_id}`. A worktree has `id`, `branch_name`, `worktree_path`, `base_branch`, `status`, `created_at`, `exists` (whether the folder is on disk), `sessions`, `session_count` and `active_session`.

```bash
curl -X DELETE "http://localhost:8000/api/v1/projects/proj_abc123/git/worktrees/wt_123?keep_branch=false" \
  -H "Authorization: Bearer aih_your_key"
```

## GitHub Integration

GitHub endpoints are scoped to a project's connected repository.

**Auth:** Required. Apart from `status`, these also need the server's GitHub CLI to be signed in (see [GitHub Integration](/docs/api-reference/authentication#github-integration)); otherwise they return `401` "GitHub CLI is not authenticated".

### GET /api/v1/projects/{project_id}/github/status

Get the GitHub connection status for a project (linked repository, auth state).

### GET /api/v1/projects/{project_id}/github/pulls

List pull requests for the project's repository.

### POST /api/v1/projects/{project_id}/github/pulls

Create a pull request.

### GET /api/v1/projects/{project_id}/github/pulls/{number}

Get one pull request. Returns `number`, `title`, `body`, `state`, `head_branch`, `base_branch`, `author`, `url`, `created_at`, `updated_at` and `mergeable`.

### POST /api/v1/projects/{project_id}/github/pulls/{number}/merge

Merge a pull request. The body is optional; `method` is `merge` (default), `squash` or `rebase`.

```bash
curl -X POST http://localhost:8000/api/v1/projects/proj_abc123/github/pulls/42/merge \
  -H "Authorization: Bearer aih_your_key" \
  -H "Content-Type: application/json" \
  -d '{"method": "squash"}'
```

Returns `{"status": "ok", "message": "Pull request #42 merged successfully"}`, or `400` with GitHub's reason.

### DELETE /api/v1/projects/{project_id}/github/pulls/{number}

Close a pull request without merging. Returns `{"status": "ok", "message": "Pull request #42 closed"}`.

### GET /api/v1/projects/{project_id}/github/actions

List GitHub Actions workflow runs for the project's repository. `?limit=` sets how many (default 10, max 50).

### GET /api/v1/projects/{project_id}/github/actions/{run_id}

Get one workflow run: `id`, `name`, `status`, `conclusion`, `branch`, `event`, `url`, `created_at`.

### POST /api/v1/projects/{project_id}/github/actions/{run_id}/rerun

Run a workflow again. Returns `{"status": "ok", "message": "Workflow #123 re-run triggered"}`.

## Settings & Integrations

### GET /api/v1/settings/integrations

Get integration settings (API key status for various services). Keys are never returned: `fal_api_key_set` and `anthropic_api_key_set` say whether each is stored, and `fal_api_key_masked` and `anthropic_api_key_masked` show the key's first 7 and last 4 characters (`""` for a key under 22 characters). The response also carries `claude_auth_mode`, the media tool models and the media tool defaults.

**Auth:** Required

### POST /api/v1/settings/integrations/fal-ai

Save the fal.ai API key (used for all AI media tools: image, video, 3D, TTS, STT, and to read the fal.ai credit balance in [usage limits](#usage-limits)). Saving the key (or deleting it) also clears the saved fal.ai balance; the next usage refresh reads it again with the new key.

**Auth:** Owner only

```bash
curl -X POST http://localhost:8000/api/v1/settings/integrations/fal-ai \
  -H "Authorization: Bearer $OWNER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"api_key": "your_fal_key"}'
```

The key is checked with fal.ai before it is saved. A key fal.ai rejects returns `400` and is not saved. Otherwise the key is saved and the response reports the check:

```json
{"success": true, "masked_key": "fal-012...cdef", "valid": true, "reason": null}
```

`valid` is `true` when fal.ai accepted the key and `null` when fal.ai could not be asked (timeout, network error, rate limit or a fal.ai error); `reason` then says why. `masked_key` is the key's first 7 and last 4 characters, or `""` for a key under 22 characters. When credential storage is locked the key is not saved and the response is `409` with recovery guidance. The same `409` applies to `POST /api/v1/settings/integrations/anthropic`.

### Speech and transcription

`POST /api/v1/settings/tts/stream` (JSON `text`, optional `model`, `voice`, `speed`, `output_format`, `params`) returns synthesized audio, and `POST /api/v1/settings/transcribe` (multipart `file`, up to 25 MB) returns `{"text": "...", "duration_seconds": null}`. Speech uses the request's `model`, else the text-to-speech model (`tts_model`). Transcription uses the voice input model (`voice_input_model` in [voice settings](/docs/api-reference/voice#get-apiv1settingsvoice)), not the transcription tool's `stt_model`.

`GET /api/v1/settings/integrations/audio/models` lists the speech and transcription models (`tts_models`, `stt_models`, each with `id`, `name`, `description`, `price_display`, `provider`, `available` and `is_current`) plus `current_tts`, `current_stt`, `fal_configured` and `openai_configured`. For an API key, `available` and `fal_configured` reflect the fal.ai key that key may use under the policy below.

**Auth:** Required

For fal.ai models, the owner's requests use the owner's fal.ai key. A request made with an API key follows that key's fal.ai credential policy, the same one its agent sessions use:

| Policy | Key used |
|--------|----------|
| `user_provided` (default) | The API user's own stored key. Without one the request returns `403`. |
| `optional` | The API user's own key, else the owner's. |
| `admin_provided` | The owner's key. |

Models served by OpenAI use the owner's OpenAI provider key.

Errors from both routes: `400` for invalid input (empty text or text over 4096 characters; an empty, unreadable or over-25 MB file), a missing key or a key the provider rejects; `403` when the credential policy above leaves the API key without one; `429` when the provider rate-limits; `502` when fal.ai or OpenAI returns an error or cannot be reached; `504` when it does not answer in time.

### DELETE /api/v1/settings/integrations/fal-ai

Remove the fal.ai API key.

**Auth:** Owner only

### POST /api/v1/settings/integrations/anthropic

Save an Anthropic API key. The active key is the **Claude API** provider (`prov:claude-api:<model>` in `GET /api/v1/models`), which runs on AI Shuffle's own Anthropic client beside the Claude subscription; Claude Code never receives the key. Body: `api_key`. Saving a key never changes the Claude mode (see [claude-auth](#get-apiv1settingsclaude-auth)); `use_for_claude_code` from older clients is accepted and ignored.

The key is checked with a one-token request to Anthropic first. A key Anthropic rejects returns `400` and is not saved; a rate-limited check returns `429`. If Anthropic cannot be reached, the key is saved anyway. Returns `{"success": true, "masked_key": "sk-ant-...wxyz"}`.

**Auth:** Owner only

### DELETE /api/v1/settings/integrations/anthropic

Deactivate the Anthropic API key, retaining saved entries. To forget a saved key, use `DELETE /api/v1/settings/claude-auth/accounts/api_key/{id}`.

**Auth:** Owner only

### GET /api/v1/settings/text-generation

The default model and effort for internal one-shot AI calls: session titles, commit messages, PR descriptions, branch names, and generated agents. Generation runs outside any session. Agent/sub-agent builders and Git commit, PR and Ship It options offer a **Generation model** picker to override this binding for one request without changing Settings. An explicit selection uses the chosen model and provider with their default effort; automatic background helpers continue to use this Settings default.

**Response:**

```json
{
  "text_generation_model": "prov:prov-or:openai/gpt-5.6",
  "text_generation_effort": "low"
}
```

`text_generation_model` is the raw picker value: a bare id or alias (`sonnet`), or a `prov:<providerId>:<modelId>` composite for a gateway model. Empty means unset, which resolves to the default model at call time. `text_generation_effort` is `low` | `medium` | `high` | `xhigh` | `max`, or empty for the provider's own default.

### PUT /api/v1/settings/text-generation

Partial update — only the keys present in the body are written; an empty string clears one back to its default. A composite model is validated against the provider row, so a model that provider does not serve is refused here rather than failing every generation afterwards.

**Auth:** Owner only

```bash
curl -X PUT http://localhost:8000/api/v1/settings/text-generation \
  -H "Authorization: Bearer $OWNER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"text_generation_model": "haiku", "text_generation_effort": "low"}'
```

### GET /api/v1/settings/commit-attribution

Read the owner's commit and PR attribution policy. **Auth:** Required.

```json
{"enabled": true}
```

Attribution defaults to **on**. When enabled, agent commits end with exactly
`Co-Authored-By: AI Shuffle <noreply@hobbycoders.com>` and PR descriptions end with
`🤖 Generated with [AI Shuffle](https://hobbycoders.com)`. Provider and model
co-authors are never added by AI Shuffle. When disabled, AI Shuffle instructs
native agents not to add attribution trailers, generated-by lines or branding
manually, and suppresses delegated Claude's default commit and PR attribution.
The repository's configured Git author and committer, hooks and attribution
workflow are left intact, including existing or automatically generated trailers.

### PUT /api/v1/settings/commit-attribution

Replace the policy. **Auth:** Owner only. Send a required JSON boolean `enabled`;
missing, null, string and numeric values return `422`. The response is the same
shape as GET.

```bash
curl -X PUT http://localhost:8000/api/v1/settings/commit-attribution \
  -H "Authorization: Bearer $OWNER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"enabled": false}'
```

Stored as the shared `system_settings` key `commit_attribution`, replicated by
the existing network settings sync. Each executing worker reads its local copy
when connecting a session, including Task and subagent children. Changes apply
on the next connection, not to an already-connected session's cached prefix;
a peer must receive settings sync before starting a child with the new value.
A remote peer worker only honours this setting if its build includes the
attribution feature; older peers keep their previous attribution behaviour.

Native providers receive one stable system-prompt instruction. Delegated Claude
receives `attribution.commit` and `attribution.pr` through CLI `--settings`
(empty strings when off); `attribution.sessionUrl` is always false to prevent a
provider session link. No duplicate attribution instruction is appended to the
CLI prompt. Delegated settings must be a JSON object: file-path and non-object
settings are rejected before spawn rather than passed through, since they could
silently restore provider attribution. Existing app spawns use JSON objects.

### GET /api/v1/settings/claude-compaction

Read whether Claude sessions compact through AI Shuffle. **Auth:** Required.

```json
{"enabled": true}
```

On by default. When enabled, a Claude Code chat's compaction keeps the recent
work as it is, trims older tool results and digests older turns, with the
originals still readable through `HistoryExpand`, instead of Claude Code
replacing the conversation with a short summary. More of the conversation stays
in context afterwards, so later turns send more tokens. A compaction you ask
for never uses Claude Code's summary; only an automatic one at the context
limit falls back to it, when AI Shuffle cannot free enough space. It needs
Claude Code 2.1.287 or newer; an older CLI compacts on its own, as when this is
off.

### PUT /api/v1/settings/claude-compaction

Replace the setting. **Auth:** Owner only. Send a required JSON boolean
`enabled`; missing, null, string and numeric values return `422`. The response
is the same shape as GET.

```bash
curl -X PUT http://localhost:8000/api/v1/settings/claude-compaction \
  -H "Authorization: Bearer $OWNER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"enabled": false}'
```

Stored as the shared `system_settings` key `claude_compaction`, replicated by
the network settings sync. Each executing worker reads it when a Claude session
starts, so a change applies to Claude sessions started afterwards, not to one
whose Claude Code process is already running.

### GET /api/v1/settings/subagent-default

The model every agent runs on when another agent starts it as a subagent and the agent has no model of its own.

**Auth:** Required

**Response:**

```json
{
  "model": "sonnet"
}
```

| Field | Type | Description |
|-------|------|-------------|
| `model` | string or null | The subagent default: a Claude alias (`sonnet`) or a `prov:<providerId>:<modelId>` composite. `null` means none is set |

A subagent's model is chosen in this order:

1. A model named in the Task or Swarm call's `model` for this task. Any model this install can run is accepted: a Claude alias, or a model on an enabled provider's curated list, on any provider. A model other than the one steps 2 and 3 would give is used only when the user asked for it: they named it in their messages in the calling chat (or, for a subagent or a chat another chat started, in the chat where they typed), or the owner approved the switch at a prompt. Otherwise the start is refused. See [Models the user asks for](/docs/features/subagents#models-the-user-asks-for).
2. The agent's pinned model (`config.provider_models` on the [agent](/docs/api-reference/agents#agent-config-fields)): the one for the calling session's provider, else its one model for every provider (`__any__`).
3. `model`. When it names another provider than the calling session's, the subagent runs on that provider, the same way a pin that names another provider does.
4. Ask the owner. The owner's chat shows a question card, "Which model should subagents use?", with a picker of every model this install can run. The model they pick is saved here and the start goes ahead on it; several starts at once share one card. If they choose "Not now", do not answer within 15 minutes, or the chat has no owner present to answer (an automation run, an API key's chat, a hidden chat, voice, or Away mode), the start is refused and the lead agent is told to ask the owner to set a default; with no owner present the owner also gets one notification. After "Not now" the card comes back at a later start. A subagent never falls back to the session's model.

A voice call that hands work to agents uses the same choice. It has no calling provider, so an agent's own models are tried in this order and the first that can run is used (its provider is on, still lists the model and has a working sign-in or key):

1. The pin for Claude callers (`__native__`), else the one model for every provider (`__any__`).
2. The pins for other providers, in the order the agent's **Models** tab lists them.
3. `model`, only when the agent has no model of its own.

An agent with no usable model is not offered in the call, and neither is one the call's own agent may not call. When the call's own agent may not use the Task tool, or its settings cannot be read, the call offers no agents. A call started with an API key offers only that key's assigned agents, and passes over an agent's models that run on the owner's subscriptions. It offers none once the key is deleted, deactivated or no longer has access to the conversation. A `__voice__` entry in `config.provider_models` replaces all of this: a model there is used in calls only, and `prov:off` keeps the agent out of calls.

Agents defined in files or plugins have no pin; they run on `model` when it is on the calling session's provider, and on the session's model otherwise.

### PUT /api/v1/settings/subagent-default

Replace the setting. Send `model`, or `null` to clear it.

**Auth:** Owner only

```bash
curl -X PUT http://localhost:8000/api/v1/settings/subagent-default   -H "Authorization: Bearer $OWNER_TOKEN"   -H "Content-Type: application/json"   -d '{"model": "sonnet"}'
```

The id must be a model this install can run: a Claude alias from `GET /api/v1/models` (a full Claude id such as `claude-opus-4-6` is saved as its alias), or a model in the curated list of an enabled provider. Any other value returns `400` and nothing is saved. An `allowed` list, which older pages send, is accepted and ignored. The response has the same shape as the `GET`. The setting is shared with the owner's other workers.

### Native generation (per provider account)

Native generation is separate from the AI Shuffle direct tools and does not
change the existing ChatGPT subscription text-to-image choice. The proposed
settings UI is cancelled and superseded by #379 ("say what you want" generation).
These backend endpoints do not implement a settings UI. The
[unified generation tools](/docs/api-reference/generation-tools) honour each
account's stored groups below: a disabled (`null`) group is never offered or run.

- Authenticated `GET /api/v1/settings/native-generation` returns
  `{"accounts": [{"provider_id": "...", "name": "...", "provider_kind": "grok", "settings": {"image": {...}, "video": {...}}, "capabilities": {...}}]}`.
- `GET /api/v1/settings/native-generation/{provider_id}` returns one account.
- Each account includes `stale: false`. Stale settings return `stale: true` and
  a sanitized `reason`. When JSON parses, each group is validated independently:
  explicit `null` stays disabled and valid peer groups are unchanged. An invalid
  Image group uses the verified image default (or `null` if unavailable); an
  invalid Video group becomes `null`. Unparseable JSON uses the verified Image
  default (or `null` if unavailable) and disables Video because the owner's
  choice is unknown. Accounts with no stored settings keep provider defaults,
  including Video on SuperGrok. Reads/tools never rewrite the stored row, and
  one stale account does not fail the list.
- Owner-only `PUT` to that account path replaces both groups. Each group may be
  `null` (disabled); unsupported options, extra fields or unknown accounts return
  `422`. Image fields are `model`, `size`, `quality` (nullable) and `format`.
  Video fields are `model`, `duration` (integer seconds), `resolution`,
  `aspect_ratio` and `generate_audio` (boolean).

Each capability group (`image`, `video`) contains `available`,
`verified_combination` and `fields`. Field options are objects such as
`{"value": "2k", "verified": false, "selectable": false, "reason": "not yet verified"}`.
Only verified options may be selected. SuperGrok image quality has
`quality_visible: false`, an empty options list and a `null` setting until tested.
ChatGPT has no video controls. Unprobed OpenAI/xAI API-key accounts are listed
with unavailable groups and locked options, not inferred subscription support.

| Account / media | Verified selectable combination |
|---|---|
| ChatGPT image | `default` model, `auto` size, `auto` quality, `png` |
| SuperGrok image | `grok-imagine-image`, square `1k`, `jpeg`; quality hidden |
| SuperGrok video | `grok-imagine-video-1.5-lite`, 1 s, `480p`, `16:9`, `generate_audio: false` |

`GenerateNativeImage` and `GenerateNativeVideo` are guarded compatibility
aliases for the [unified generation tools](/docs/api-reference/generation-tools)
`generateImage` and `generateVideo`, never direct submissions with the session's
bound account. `GenerateNativeImage` is registered only when the session's
account has an available Image capability, and `GenerateNativeVideo` only for
SuperGrok subscription sessions. OpenAI/xAI API-key and
no-account/environment-fallback sessions do not receive them until verified.
A call goes through the same admission as the unified tools: the remembered or
automation-job choice, an explicit `source`/`model`/`worker`/`options` pick, the
displayed price, confirmation above the threshold and the daily-cap reservation.
With nothing chosen, an interactive call returns `status: "choose"` and the chat
shows the same choice card; an unattended call is skipped. The aliases never
offer or run fal.ai. They also accept the native `image_model`, `size`,
`format` and `quality` fields (mapped to `model` and `options`; a conflicting
value is refused). Retry an alias with the `source`, `model`, `worker`,
`options` and, after an approved confirmation, the `confirmation_token` the
result returned.

After admission, the native transports below run the admitted choice. The image
transport reads the account's Image group, falling back to verified defaults for
stale stored settings. ChatGPT's default request is unchanged. SuperGrok sends
one images-endpoint request (`n=1`), without OpenAI-only fields, and detects
JPEG/PNG from returned bytes. Its `2.0` model, `2k`, and PNG request format are
locked, not claimed as supported.

The video transport submits once, polls asynchronously for at most 180 seconds,
and saves a session-owned MP4. Its `/api/v1/artifacts/{hash}/video.mp4?session_id=...` URL
is recognizable as video, uses inline Content-Disposition, and supports browser
byte-range requests with the existing artifact/session authorization. Reported
cost remains in the structured tool result. Timeout/cancellation never resubmits
a possibly billed job; do not call again without the user's go-ahead. Images and
video share one auth-refresh budget per operation: a definite 401 may refresh
once and retry only the rejected request (including a poll), never an accepted job.
Only text-to-video is offered; image-to-video and editing are unprobed.
Documented 2–15 s durations, 720p/1080p, other aspect ratios and audio are locked
**not yet verified**. The tool surfaces `cost_in_usd_ticks` and
`reported_cost_usd` when supplied by xAI (ticks divided by 10,000,000,000).
The verified probe reported **$0.02**, not free or unlimited usage; this does not
establish an invoice charge or subscription quota debit. Native media charges
are not inferred from the chat model's token price.

Subscription credentials and signed download URLs remain server-side. Errors
are sanitized; no route falls back to fal.ai or paid API keys. Direct tools may
still explicitly select `chatgpt-subscription` or the distinct
`supergrok-subscription` image choice using the endpoint below. The latter is
not fal.ai Grok Imagine Image, and refuses unverified editing/defaults.

Settings persist as JSON under `native_generation:{provider_id}` in the existing
settings store. Reads accept the earlier family-level `native_images_chatgpt` /
`native_images_grok` defaults without writing; account-specific writes do not
affect another account. No database schema migration is required.

### Media tool models

Choose the fal.ai model each media tool uses. Any model id is accepted; it is not checked against a catalog. Surrounding whitespace is trimmed, and an empty `model` returns `400`.

**Auth:** Owner only

| Method | Path | Body | Notes |
|--------|------|------|-------|
| `PATCH` | `/api/v1/settings/integrations/image/model` | `model` (string, required) | Text to image. Options key `image_model`. |
| `PATCH` | `/api/v1/settings/integrations/image/edit-model` | `model` (string, required) | Image editing. Options key `image_edit_model`. |
| `PATCH` | `/api/v1/settings/integrations/video/model` | `model` (string, required) | Text to video. Options key `video_model`. |
| `PATCH` | `/api/v1/settings/integrations/video/i2v-model` | `model` (string, required) | Image to video. Options key `i2v_model`. |
| `PATCH` | `/api/v1/settings/integrations/3d/model` | `model` (string, required) | Text to 3D. Options key `model3d_model`. |
| `PATCH` | `/api/v1/settings/integrations/3d/i2-3d-model` | `model` (string, required) | Image to 3D. Options key `image_to_3d_model`. |
| `PATCH` | `/api/v1/settings/integrations/audio/tts` | `model` (string, required) | Text to speech. Options key `tts_model`. |
| `PATCH` | `/api/v1/settings/integrations/audio/stt` | `model` (string, required) | Speech to text for the transcription tool. Microphone voice input keeps its own model and is not changed. |
| `PATCH` | `/api/v1/settings/integrations/audio/generation-model` | `model` (string, required) | Text to audio (music and sound effects). Options key `audio_model`. |
| `PATCH` | `/api/v1/settings/integrations/audio/audio-to-audio-model` | `model` (string, required) | Audio to audio (remix, style transfer, restoration). Options key `audio_to_audio_model`. |

```bash
curl -X PATCH http://localhost:8000/api/v1/settings/integrations/image/model \
  -H "Authorization: Bearer $OWNER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"model": "fal-ai/flux-pro/v1.1-ultra"}'
```

Returns `{"success": true, "model": "fal-ai/flux-pro/v1.1-ultra"}`. [Model options](#get-apiv1settingsintegrationsmodel-params) saved under the tool's options key are kept when the model changes; the app clears them (`"params": {}`) after every model change so the new model starts from its own defaults.

### Media tool defaults

Default generation settings for tools that have them. All fields are optional and only the fields you send are saved. Values are not checked against the selected model.

**Auth:** Owner only

| Method | Path | Body | Notes |
|--------|------|------|-------|
| `PATCH` | `/api/v1/settings/integrations/image/settings` | `aspect_ratio` (string), `resolution` (string) | Text to image. An empty string clears a value. |
| `PATCH` | `/api/v1/settings/integrations/video/settings` | `aspect_ratio` (string), `duration` (integer), `resolution` (string) | Text to video. An empty string clears `aspect_ratio` or `resolution`. |
| `PATCH` | `/api/v1/settings/integrations/tts` | `model` (string), `voice` (string), `speed` (number), `output_format` (string) | Text to speech. `speed` must be 0.1 to 5.0 (`400` otherwise; `model` and `voice` in the same request are still saved). `output_format` is `wav`, `mp3`, `ogg` or `flac`; other values are ignored. Empty `model` or `voice` is ignored. |

```bash
curl -X PATCH http://localhost:8000/api/v1/settings/integrations/tts \
  -H "Authorization: Bearer $OWNER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"voice": "af_heart", "speed": 1.1, "output_format": "mp3"}'
```

Each returns `{"success": true}`.

### GET /api/v1/settings/integrations/model-params

Extra options saved for one media tool's model, taken from that model's own input schema. They are added to every request the tool sends to fal.ai.

**Auth:** Owner only

**Query:** `key` (required): the tool's options key from [Media tool models](#media-tool-models), for example `image_model`. An unknown key returns empty `params`.

```bash
curl "http://localhost:8000/api/v1/settings/integrations/model-params?key=image_model" \
  -H "Authorization: Bearer $OWNER_TOKEN"
```

```json
{"key": "image_model", "params": {"guidance_scale": 3.5}}
```

`params` is `{}` when nothing is saved.

### PATCH /api/v1/settings/integrations/model-params

Replace the saved options for one key.

**Auth:** Owner only

**Body (JSON):** `key` (string, required; blank returns `400`), `params` (object, default `{}`). Entries whose value is `null` or an empty string are dropped so the model's own default applies. Send `"params": {}` to clear everything.

```bash
curl -X PATCH http://localhost:8000/api/v1/settings/integrations/model-params \
  -H "Authorization: Bearer $OWNER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"key": "image_model", "params": {"guidance_scale": 3.5, "seed": ""}}'
```

Returns `{"success": true, "params": {"guidance_scale": 3.5}}` with the options as saved.

### GET /api/v1/settings/chat-instructions

The chat instructions: the text added to the system prompt of every chat. The built-in default tells agents what the chat renders, when to show a chart or other page with `ShowPage`, and how to link files so they open. Settings shows it under **Agent instructions > Chat instructions**.

These routes were named `security-instructions` before; `/api/v1/settings/security-instructions` still answers `GET`, `PUT` and `DELETE` the same way.

**Auth:** Owner only

```json
{
  "current": "…",
  "default": "…",
  "is_customized": false
}
```

`current` is the text in use: your custom text, or the built-in default when none is saved. `default` is always the built-in text of the running version, so you can compare or start from it. A saved custom text is never replaced by a newer default; revert to pick up the new default.

### PUT /api/v1/settings/chat-instructions

Replace the instructions with your own text.

**Auth:** Owner only

**Body (JSON):** `instructions` (string, required). Surrounding whitespace is trimmed; empty text returns `400` (use `DELETE` to go back to the default).

```bash
curl -X PUT http://localhost:8000/api/v1/settings/chat-instructions   -H "Authorization: Bearer $OWNER_TOKEN"   -H "Content-Type: application/json"   -d '{"instructions": "Never run destructive commands without asking first."}'
```

Returns `{"success": true, "message": "Chat instructions updated successfully"}`.

### DELETE /api/v1/settings/chat-instructions

Remove your custom text and go back to the built-in default.

**Auth:** Owner only

Returns `{"success": true, "message": "Chat instructions reverted to default"}`.

### GET /api/v1/settings/application-updates

The update policy for your account and the updater status of this worker.

**Auth:** Required

```json
{
  "allow_updates": true,
  "update_all_workers": false,
  "supported": true,
  "phase": "available",
  "version": "…",
  "running_version": "…",
  "error": null
}
```

`allow_updates` is `true` until you turn it off. `update_all_workers` sends update actions to every worker on the account instead of only this one. `supported` is `false` when this install has no updater; `phase` is then `idle`. Otherwise `phase` is the updater's state, such as `checking`, `available`, `downloading`, `ready` (downloaded, waiting to install) or `error`. `version` is the update on offer and `running_version` the build now running. When present, `message`, `release` and `notes` describe the release. `request_pending` is `true` while a queued action has not been taken by the updater yet; a desktop takes one on its next report, within about 30 seconds.

### PUT /api/v1/settings/application-updates

Change the update policy.

**Auth:** Owner only. Refused with `403` when the request comes from an agent's in-app browser preview.

**Body (JSON):** `allow_updates` (boolean), `update_all_workers` (boolean). Send at least one. Values must be real JSON booleans, and unknown fields are rejected; any of these returns `422`.

```bash
curl -X PUT http://localhost:8000/api/v1/settings/application-updates \
  -H "Authorization: Bearer $OWNER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"update_all_workers": true}'
```

Returns the same body as `GET`. Turning `allow_updates` off also cancels an update request that has not started yet.

### POST /api/v1/settings/application-updates

Ask the updater to check for, download or install an update.

**Auth:** Owner only. Refused with `403` when the request comes from an agent's in-app browser preview.

**Body (JSON):** `action` (required): `check`, `download`, `install`, `cancel` or `update-providers` (only the Claude Code and Antigravity updates). `mode` (optional, `install` only): `when_idle` or `stop`. `scope` (optional): `current` acts on this worker only, even when "Update all workers" is on; omitted follows that setting. `targets` (optional): `{"app": [], "providers": []}`, the device IDs of the workers whose AI Shuffle may be downloaded or restarted and of those whose Claude Code and Antigravity may be updated. Nothing else is acted on. `check` and `cancel` go to every worker in scope and refuse `targets` with `409`. The app sends the workers it showed you.

```bash
curl -X POST http://localhost:8000/api/v1/settings/application-updates \
  -H "Authorization: Bearer $OWNER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"action": "download"}'
```

```json
{
  "scope": "current",
  "results": [
    {"device_id": "…", "device_name": "Current worker", "accepted": true, "reason": "Request queued", "phase": "available", "version": "…"}
  ]
}
```

With `update_all_workers` on, `scope` is `all` and the action also goes to the other workers on the account that need it; this worker is always queued last. `download` goes only to workers that are behind, or to every online worker when none is known to be, and also starts their Claude Code and Antigravity updates; a worker asked only for those has `providers_only: true` in its result. `install` goes only to workers with a downloaded update. A `download` sent to a worker that has not found the update yet (phase `idle`) is still queued: that worker checks first and downloads only if the check finds an update, and its `reason` says so. Each worker decides for itself and says why in `reason` when it declines: updates disabled, an update already in progress, an update already downloaded, a newer runtime required, nothing downloaded to install, or sessions still running. A `check` reports offline workers as not queued; the other actions leave them out, and `accepted` is `null` for a worker that could not be reached.

With `targets`, an `install` that would now also restart another worker, or has to prepare another one first, is not sent to any worker. A `download` or `update-providers` still goes to the named workers and leaves the others out. When no worker has anything left to install and no named one has a provider update, or none of those named has anything left to download, nothing is sent either. In these cases the answer has `changed: true`, a `reason` and an empty `results`. An `install` that stays on this worker is answered by the worker itself: with nothing to install, its result is `accepted: false` with the reason. While a worker that takes part cannot be read, no `install` is sent and the reason names that worker. Without `targets`, the action goes to every worker it concerns.

An `install` on a worker with running chats or background tasks is refused, and that worker's result carries `busy`: a list of `{"session_id", "title", "tasks"}` naming the work. Send `mode: "when_idle"` to restart that worker once its work ends (its result has `deferred: true`, and its status row in `/workers` shows `deferred: true`), or `mode: "stop"` to stop the work the way each chat's Stop button does and then restart. `cancel` drops a waiting `when_idle` restart. `operation` stays `null` while a restart waits, and tracks it from the moment the worker restarts. A waiting restart lives in the worker's memory: it expires after 12 hours and a worker restart drops it. Returns `409` when updates are turned off or a previous install is still waiting for workers to finish starting.

### GET /api/v1/settings/application-updates/workers

Update status of this worker and, when `update_all_workers` is on or an install is being tracked, every other worker on the account. Another worker's status can be up to 30 seconds old; add `?fresh=true` to ask every worker now.

**Auth:** Owner only

```json
{
  "allow_updates": true,
  "update_all_workers": true,
  "operation": null,
  "workers": [
    {"device_id": "…", "device_name": "Current worker", "is_self": true, "online": true, "supported": true, "allow_updates": true, "phase": "ready", "version": "…", "running_version": "…", "percent": null, "message": null, "error": null, "reason": null, "request_pending": false, "providers": [{"provider": "claude", "name": "Claude Code", "state": "available", "installed_version": "2.1.3", "latest_version": "2.1.9", "message": null}]}
  ]
}
```

`providers` lists the Claude Code and Antigravity updates on that worker, and is empty when there are none. `state` is `available`, `updating`, `updated` (for ten minutes) or `failed`. `providers_checking` is `true` while a worker still waits for Anthropic or Google to answer. Both are `null` for a worker on an older version or one whose status could not be read.

`operation` tracks the latest restart into an update of each worker (`null` when there is none). A worker that refused, or that waits for its work to end, is not in it until its restart begins. Its `phase` is `waiting`, `complete` or `error`, and each entry in its `workers` has a `status` and `message`. A new `install` clears the restarts that have ended. A `check` or `download` does so only when one of them failed or was refused. None of them clears a restart that is still starting.

### GET /api/v1/settings/claude-auth

Which credential Claude Code agents run on: your Claude subscription (the signed-in CLI) or a cloud provider or gateway you set up. A saved Anthropic API key is not a mode: it is the separate Claude API provider, used beside the subscription the way an OpenAI API key sits beside a ChatGPT sign-in.

Claude Code never receives the key. Only a model bound to the Claude API provider (`prov:claude-api:<model>`) runs on it; a Claude model chosen without a provider always runs on the subscription through the CLI, and fails with a message naming the "Claude · API" models when the CLI is not signed in. The key is never a default: not for new chats, tasks or automations, not when the subscription is signed out, and not because Claude API models were used in other chats. A worker that stored the removed `api_key` mode reads it as `subscription` and keeps its selected key. An agent cannot start a chat or subagent on a Claude API model, or save one on an automation or agent, unless the owner approves it at a prompt or chose it there. The Claude API provider is listed whenever a key is active, in every mode: `off` turns only Claude Code (the subscription or cloud) off, so the key keeps running as Claude · API models. Turn the key off with `DELETE /api/v1/settings/integrations/anthropic`, which keeps every saved key.

**Auth:** Required. Add `?refresh=true` to ask the CLI again instead of using its last answer.

```json
{
  "mode": "subscription",
  "mode_label": "Claude subscription",
  "explicit": true,
  "modes": [{"value": "subscription", "label": "Claude subscription"}, {"value": "cloud", "label": "Cloud provider or gateway"}, {"value": "off", "label": "Off"}],
  "cli": {"installed": true, "signed_in": true, "email": "me@example.com", "org_name": null, "plan": "max", "auth_method_label": "Claude account", "error": null},
  "api_key": {"set": false, "last4": null},
  "gate": {"ready": true, "reason": null, "mode": "subscription", "claude_credential_ready": true, "license_allows_runs": true, "startup_state": "ready"}
}
```

`gate.ready` says whether new agent runs can start; `gate.reason` says why not. The CLI account fields are filled only when signed in.

### Saved Claude accounts: /api/v1/settings/claude-auth/accounts

**Auth:** Owner only. `GET` returns the following envelope; the existing
`GET /settings/claude-auth` also includes the same `accounts` object:

```json
{
  "accounts": {
    "api_key": [{"id": "uuid", "label": "Work", "active": true, "masked_key": "sk-ant-...1234", "last4": "1234"}],
    "subscription": [
      {"id": "3f9c0a1b2c3d4e5f", "label": "Personal", "kind": "default", "active": false, "email": "me@example.com", "plan": "max", "org_name": null, "signed_in": true, "checked_at": 1793491200.0, "needs_sign_in": false},
      {"id": "8a7b6c5d4e3f2a1b", "label": "work@example.com", "kind": "saved", "active": true, "email": "work@example.com", "plan": "pro", "org_name": null, "signed_in": true, "checked_at": 1793491260.0, "needs_sign_in": false}
    ],
    "subscription_support": {"supported": true, "reason": null},
    "default_in_use": false,
    "storage_locked": false,
    "error": null,
    "login_pending": false,
    "login": null,
    "recovery_required": false
  }
}
```

| Method and suffix (below `/claude-auth/accounts`) | Body | Effect |
| --- | --- | --- |
| `GET` | none | List saved accounts; never returns a credential. |
| `POST /api-keys` | `{"api_key":"…","label":"Work","activate":true}` | Validate and save a key. Label is optional; `activate` defaults to `true`. Re-saving the same key updates its entry. |
| `PATCH /api_key/{id}` | `{"label":"New label"}` | Rename; at most 120 characters. |
| `POST /api_key/{id}/activate` | none | Activate this entry and deactivate its sibling. |
| `DELETE /api_key/{id}` | none | Delete the entry; deleting the active entry leaves no key active. |
| `POST /subscription/save-current` | `{"label":"Personal"}` | Save the sign-in in Claude Code's own folder as a `default` entry (one at most; saving again relabels it). Needs that folder signed in: `409 not_signed_in` otherwise. Returns `account_id`. |
| `POST /subscription/add-another` | none | Start `claude auth login` into a fresh folder. Returns `login` (below). The sign-in is saved but not selected once the CLI reports it. |
| `POST /subscription/cancel-login` | none | Stop a pending add-another sign-in and delete its unfinished folder. If the CLI had already finished signing in there, the sign-in is kept without selecting it, and its id comes back as `account_id`. |
| `PATCH /subscription/{id}` | `{"label":"Work"}` | Rename; at most 120 characters. |
| `POST /subscription/{id}/activate` | none | Make this sign-in the one Claude Code uses; the other subscription turns off. |
| `POST /subscription/use-default` | none | Verify and select the default CLI sign-in on this worker, including on macOS. |
| `POST /subscription/{id}/sign-in` | none | Repair a `saved` entry without selecting it. Returns folder-scoped commands in `login`, or `terminal_run` with `?terminal=true` on an in-app terminal worker. |
| `DELETE /subscription/{id}` | none | Forget the entry. A `saved` entry is signed out with `claude auth logout` in its folder and its folder is deleted; a `default` entry is only forgotten (Claude Code's own folder and sign-in stay). |

Mutations return `{"accounts":{…}}`; add-key and save-current also return
`account_id`. These operations do not change the Claude Code mode
(`subscription`, `cloud`, `off`). Cloud stays single. One API key
and one subscription can be active at the same time. Existing chats use the
current active key or sign-in on their next turn. An in-flight CLI turn retains
its original environment; normal credential-fingerprint reconnect logic applies
the change at the next turn, and idle Claude sessions still on the previous
sign-in are closed when a subscription switch happens.

Both key settings sync encrypted under the existing system-settings policy.
Worker-local legacy choices can still use the `anthropic_api_key` scalar. An
explicit synced choice pins the exact saved key ID in the same row as its mode.
If that ID is absent from a worker's encrypted `claude_saved_api_keys` list,
the Claude API provider has no key there and its models cannot run. The scalar
cannot substitute for a missing key.
Concurrent decisions use the existing settings sync conflict rules.

#### Saved subscription sign-ins

Each saved subscription is a Claude Code CLI sign-in on **this worker**. The
list in `claude_cli_logins:<instance id>` and the sign-in folders never sync.
The selection syncs to the owner's other workers as an account fingerprint,
not a credential or folder id. Each worker matches that fingerprint against
its own `claude auth status` results (account email and organization ID).
AI Shuffle never reads, copies or stores CLI credentials. Account listings
refresh that result at most every 30 seconds, and an in-app login completion or
account switch invalidates the cached result. If deletion cannot remove a saved
folder, its app-owned id stays in a worker-local cleanup queue and startup retries
it without touching listed accounts, a pending login, or shared link targets.

- `kind: "default"` is Claude Code's own folder (the worker's
  `CLAUDE_CONFIG_DIR`, else `~/.claude`), the sign-in from `claude auth login`.
- `kind: "saved"` is an extra sign-in in its own folder under the app data
  directory (`claude-logins/<id>`). Every `claude` the worker starts (chats,
  `auth status`, sign-in, sign-out, the installer) runs with
  `CLAUDE_CONFIG_DIR` set to the active entry's folder. Transcripts
  (`projects/`), `settings.json`, agents, commands, skills, plugins and the
  other shared Claude Code folders are linked back to the default folder, so
  existing chats continue on the newly active sign-in and settings are shared.
  On Windows, folders are linked with directory junctions; files are linked
  only where Windows allows a symbolic link (Developer Mode or administrator),
  otherwise that sign-in keeps its own copy of the file.

`active` is true for the local entry that matches the selection. `default_in_use`
is true when the default folder is selected. If the selected account cannot be
verified here, `recovery_required` is true and Claude subscription turns are
refused. Deleting a local sign-in does not change the selection or bill a
fallback account. Sign in to the same account and organization on this worker,
or explicitly select a different account.
`signed_in`, `email`, `plan` and `org_name` are from the last `claude auth
status` of that entry (`checked_at`, Unix seconds). `needs_sign_in` is true
when that check found no sign-in or the entry's folder is missing;
`recovery_required` is true when this applies to the active saved entry. The
folder is rebuilt with its shared links, and signing in again
(`POST /api/v1/auth/claude/cli-login/start`, which signs in to the active
folder) repairs it.

`login` describes a pending add-another sign-in (`null` when none):

```json
{
  "id": "8a7b6c5d4e3f2a1b",
  "status": "running",
  "error": null,
  "terminal": true,
  "command": "claude auth login",
  "env": {"CLAUDE_CONFIG_DIR": "/data/claude-logins/8a7b6c5d4e3f2a1b"},
  "commands": null,
  "terminal_state": {"running": true, "url": "https://claude.com/…", "output": "…", "offset": 412, "succeeded": null}
}
```

`status` is `running` (the in-app terminal is running it), `waiting` (waiting
for the sign-in) or `failed` (the CLI exited, or its in-app run is gone, without
signing in; start again or cancel). With `terminal: true` (Docker and Linux), drive it like the regular
sign-in: read `GET /api/v1/auth/claude/cli-login`, send the code with
`POST /api/v1/auth/claude/cli-login/input`. Without the in-app terminal
(desktop app, Windows) `terminal_state` is absent and `commands` holds the
command to run in a terminal on that worker (`powershell`, `cmd`, `posix`;
the folder path is quoted for each shell, and `cmd` is `null` when the path
holds a character Command Prompt cannot quote: `"`, `%` or `!`).
Either way, keep polling `GET /claude-auth/accounts` (every few seconds): it
checks the new folder with `claude auth status` (at most every 3 seconds) and,
once signed in, saves it as the active entry and clears `login`.

`subscription_support.supported` is `false` on macOS, where Claude Code keeps
its sign-in in the Keychain: the list stays empty, `reason` says so and every
subscription route returns `501 unsupported`. The single CLI sign-in works
there as before.

Service errors use `detail: {"code":"…","message":"…"}`: `400` invalid key or
label, `404 not_found`, `409 not_signed_in` (save-current),
`409 login_busy` (another Claude sign-in is running), `409 cli_missing`,
`409 folder_unavailable` (a sign-in folder could not be prepared),
`409 selection_changed` (another request changed the shared Claude choice),
`501 unsupported` (macOS), and `503 storage_locked`,
`storage_unreadable` or `storage_unavailable`.
A rejected subscription activation leaves both choices untouched by the
request. For `selection_changed`, review the latest choice and retry.
Key validation keeps the legacy error strings: `400` authentication/API error,
`429` rate limit; a transient network error still saves the key. Invalid request
shapes return `422`.

The legacy `POST /settings/integrations/anthropic` saves and activates a key in
the same list and never changes the mode. Its `DELETE`
deactivates the key without deleting saved entries; use account `DELETE` to
forget a saved key permanently.

### PUT /api/v1/settings/claude-auth

The subscription choice and the selected API key sync to the owner's workers and take effect
on new turns as each worker receives the choice. Missing credentials never
select another account or mode. Cloud and Off are worker-local overrides.
Update all workers before relying on an owner-wide switch: older workers may
still use their previous account.

**Auth:** Owner only

```bash
curl -X PUT http://localhost:8000/api/v1/settings/claude-auth \
  -H "Authorization: Bearer $OWNER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"mode": "subscription"}'
```

`mode` is `subscription`, `cloud` or `off`; `off` turns Claude Code off on this worker and leaves the Claude API provider running (other values return `400`; the removed `api_key` returns `400` with a message pointing to the "Claude · API" models). Store a key for the Claude API provider with `POST /api/v1/settings/integrations/anthropic`. `cloud` also needs `"acknowledge_warning": true` and a method saved with `PUT /api/v1/settings/claude-auth/cloud`. Returns the same body as `GET`, which in every mode includes `cloud`: `{"method", "method_label", "configured", "ready", "missing", "storage_locked"}`, with no values.

### GET /api/v1/settings/claude-auth/cloud

The saved cloud provider or gateway method (see [Claude through a cloud provider or gateway](/docs/getting-started/modes-and-costs#claude-through-a-cloud-provider-or-gateway)). Secrets are never returned, only whether each is stored.

**Auth:** Owner only

```json
{
  "method": "gateway",
  "values": {"base_url": "https://gateway.example.com"},
  "secrets": {"auth_token": {"set": true}},
  "status": {"method": "gateway", "method_label": "LLM gateway", "configured": true, "ready": true, "missing": [], "storage_locked": false},
  "methods": [{"id": "gateway", "label": "LLM gateway", "allowlist": ["ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN"], "fields": [], "choices": [], "docs": "https://code.claude.com/docs/en/llm-gateway-connect"}],
  "warning": "Agents on this worker can run shell commands and can read these credentials. ...",
  "gateway_warning": "All Claude traffic from this worker goes to the address you enter."
}
```

### PUT /api/v1/settings/claude-auth/cloud

Save one method and its values. Body: `method` (`bedrock`, `vertex`, `foundry` or `gateway`), `values`, `"acknowledge_warning": true`, and optional `activate` (default `false`; `true` also switches Claude to `cloud` mode). Value names per method: `bedrock`: `region`, then `access_key_id`, `secret_access_key` and optional `session_token`, or `bearer_token`. `vertex`: `region`, `project_id`, `credentials_json`. `foundry`: `resource` or `base_url`, and `api_key`. `gateway`: `base_url`, `auth_token`. A secret left out keeps the stored one when the method is the same; saving a different method replaces everything. Invalid values return `400` without repeating them. A malformed body (a missing `method`, a value of the wrong type) returns `422` naming the field and the problem, never the values sent. `409` when the credential store is locked. Returns the `GET` body plus `auth` (the claude-auth summary).

**Auth:** Owner only

### DELETE /api/v1/settings/claude-auth/cloud

Delete the saved method and its secrets. The mode is not changed. Returns `{"success": true, "auth": {...}}`.

**Auth:** Owner only

### GET /api/v1/settings/loop-guard

The loop guard limits how many unattended turns (automations, scheduled wake-ups, connectors, and the background workers they start) run on a Claude subscription each hour. Past the budget, the next unattended turn is held until you confirm or dismiss it. It applies only in `subscription` mode, never to turns a person starts or to the workers those turns start.

**Auth:** Required

```json
{
  "enabled": true,
  "session_turns_per_hour": 12,
  "install_turns_per_hour": 60,
  "worker_max_minutes": 60,
  "defaults": {"enabled": true, "session_turns_per_hour": 12, "install_turns_per_hour": 60, "worker_max_minutes": 60},
  "applies": true,
  "unattended_sources": ["automation", "wakeup", "provider_agent", "connector"],
  "usage": {"install_last_hour": 3},
  "held": [{"id": "b41c...", "session_id": "...", "source": "automation", "prompt": "...", "reason": "...", "held_at": 1758790000.0}]
}
```

`worker_max_minutes` is the default time limit for a worker that unattended work started and that has none of its own. A change reaches running workers within about a minute. `provider_agent` in `unattended_sources` counts only workers whose work an unattended source started. `applies` is `true` when the guard is enabled and the subscription mode is in use. Counts reset when the worker restarts.

### PUT /api/v1/settings/loop-guard

Change any of `enabled`, `session_turns_per_hour` (1 to 1000), `install_turns_per_hour` (1 to 10000) and `worker_max_minutes` (0 to 1440). Fields you leave out keep their value. Out-of-range values return `400`. Returns the same body as `GET`.

**Auth:** Owner only

```bash
curl -X PUT http://localhost:8000/api/v1/settings/loop-guard \
  -H "Authorization: Bearer $OWNER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"session_turns_per_hour": 20}'
```

### POST /api/v1/settings/loop-guard/held/{held_id}/confirm

Run a held turn now, past the budget. Returns `{"success": true, "turn_id": "..."}`, or `404` when the held turn is gone.

**Auth:** Owner only

### POST /api/v1/settings/loop-guard/held/{held_id}/dismiss

Drop a held turn without running it. Returns `{"success": true}`, or `404`.

**Auth:** Owner only

### GET /api/v1/settings/limit-resume

The **Resume when the limit resets** and **Compact before resuming** switches (Settings > Usage > Usage limits). One pair applies to every provider. With the first on, a chat or background Task worker that a provider's usage limit stopped is resumed once, shortly after the limit resets. With the second on, the chat is compacted first, so the resumed turn reads a smaller context.

**Auth:** Required

```json
{
  "resume_on_reset": false,
  "compact_before_resume": true,
  "defaults": {"resume_on_reset": false, "compact_before_resume": true}
}
```

A usage limit is never retried, whatever these are set to. When a provider says a session, 5-hour, weekly or plan allowance is spent, the turn stops and the chat shows the limit. Wake-ups, peer messages, automations and other turns nobody typed stay queued until the reset; a message you send runs at once. A short rate limit (HTTP 429 asking for a wait of seconds) is still retried a few times.

The reset time comes from the provider's usage readings when they show the window that stopped the turn, and otherwise from the error text, for example `resets 11:10pm (America/New_York)`. Without a reset time nothing is scheduled, and the chat says so. The resume runs a minute or two after the reset, a little later for each other chat due at the same time. Just before it runs, the stored usage readings are checked again, and a limit still in force moves it to the next reset, at most three times. A chat is resumed once per limit, and a resumed turn that hits a limit again is not resumed a second time. A chat the owner stopped or settled is not resumed, and a message from the owner cancels the scheduled resume. A chat moved to another worker takes the scheduled resume with it; a worker on an older release cannot keep it, and the chat says so. The schedule is stored, so it survives a restart.

Before this pair existed each provider had its own switches. On the first read after an upgrade they are folded in: a switch starts on when it was on for any provider, and the per-provider values are then removed.

### PUT /api/v1/settings/limit-resume

Change the switches. Send `resume_on_reset`, `compact_before_resume` or both, as `true` or `false`. A field you leave out keeps its value. Returns the same body as `GET`. The older per-provider path, `PUT /api/v1/settings/limit-resume/{provider_key}`, still works and changes the same switches; the provider in it is ignored.

**Auth:** Owner only

```bash
curl -X PUT http://localhost:8000/api/v1/settings/limit-resume \
  -H "Authorization: Bearer $OWNER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"resume_on_reset": true}'
```

**Errors:** `400` when the body changes nothing, `422` for a value that is not `true` or `false`.

### Import Claude and Codex settings

Copy instructions, skills, agents, hooks, enabled Claude Code plugins, MCP server definitions and configured projects from a Claude Code or Codex home folder into AI Shuffle. This is **Import from Claude Code and Codex** in **Settings → System → Your data**. The source folder is only read, and credentials and session history are never read. An existing destination file is never overwritten (it shows as a conflict instead), except that imported hooks are merged into an existing hooks file. Secret-looking MCP values are replaced by `${VAR}` placeholders. Anything that cannot be imported, such as a plugin name that is not a plain `name@marketplace`, is listed with a diagnostic and skipped. In the **Settings and plugins** category, hooks, enabled Claude Code plugins and Codex's model and approval settings are copied; the other settings it lists are shown for reference only.

**Auth:** Owner only

| Method | Path | Body |
|--------|------|------|
| `POST` | `/api/settings/import/preview` | `source_home` (optional), `providers` (`claude`, `codex`; default both) |
| `POST` | `/api/settings/import/apply` | `token` from the preview, `selected_item_ids`, and the same `source_home` and `providers` |

These paths are outside `/api/v1`. The preview returns a `token`, the source and destination folders, `categories` of items (each with `id`, `label`, `status` and `selectable`), `conflicts` and `diagnostics`. Only items with `status` `ready` can be imported. Apply returns `imported`, `skipped`, `conflicts`, `errors` and `imported_projects`; a selected project folder is registered as an AI Shuffle project.

Without `source_home` the server's own home folder is read. In Docker, `source_home` must be that folder (`/home/appuser`) or `/imports/provider-settings`; to import from another machine's home, bind-mount it read-only at `/imports/provider-settings`.

**Errors:** `400` for a missing source folder, a source Docker does not allow, an unknown provider, or a selection with items that were not `ready` in the preview. `409` when the source or destination changed after the preview; preview again.

## Media Model Catalog

The image, video, audio and 3D models available through your fal.ai key (see `POST /api/v1/settings/integrations/fal-ai`). The list is kept in a file on this worker and answers at once; an hour-old list is refreshed behind the reply.

**Auth:** Required

### GET /api/v1/catalog/models

| Query | Description |
|-------|-------------|
| `q` | Search name, description, model id or tags |
| `category` | fal.ai category, such as `text-to-image` |
| `tool_type` | Tool type, such as `image_generation` |
| `output_type` | `image`, `video`, `3d`, `audio` or `text` |

```bash
curl "http://localhost:8000/api/v1/catalog/models?output_type=video&q=kling" \
  -H "Authorization: Bearer aih_your_key"
```

Returns `models`, `total` (matches) and `catalog_size`. Each model has `endpoint_id`, `display_name`, `category`, `description`, `status`, `thumbnail_url`, `tags`, `group_key`, `group_label`, `updated_at`, `tool_type`, `output_type` and `unavailable` (why the model cannot be run, or `null`). With the fal.ai key the prices were read with still in place, the owner also gets `price`, the price of a run with default options, or `null` until it was read.

`tool_type` is the media tool the model can be chosen for: `image_generation`, `image_editing`, `video_generation`, `image_to_video`, `text_to_3d`, `image_to_3d`, `tts`, `stt`, `audio_generation` or `audio_to_audio`. A model whose fal.ai category maps to none of them has `tool_type` `generic`; no media tool setting uses it, so the model browser in settings shows it greyed out with "No tool uses this model". `output_type` is `null` when the category does not say what the model produces.

### POST /api/v1/catalog/prices

The stored prices of the models on screen, at most 500. Body: `{"endpoint_ids": ["fal-ai/flux/dev"]}`. Returns `models` (each ID's `price` and `unavailable`), `reading` (whether prices are still being read from fal.ai) and `missing` (how many models of the whole catalog have no price yet). Those without a price are read before all others, behind this answer, so ask again while `reading` is true. Only the owner gets prices; other API users get an empty `models`.

### GET /api/v1/catalog/categories

Returns `categories` (each `category`, `count`, `tool_type`, which can be `generic`) and `total_models`.

### GET /api/v1/catalog/schema

The input parameters of one model. Query: `endpoint_id` (required) and `refresh` (default `false`, bypasses the cache). Returns `{"found": true, "schema": {"endpoint_id", "primary_text_field", "fields": [...]}}`, where each field has `name`, `type`, `title`, `description`, `required`, `default`, `enum`, `minimum`, `maximum`, `format`, `is_file` and `is_primary_text`. Returns `{"found": false, "endpoint_id": "..."}` when the model publishes no schema.

### POST /api/v1/catalog/refresh

Reload the catalog from fal.ai now. Returns `success`, `models_fetched`, `changes` (how many models are `new`, `changed` and `removed`) and `categories`. Details and prices of new and changed models are then read in the background. If fal.ai cannot be read, the cached catalog is kept and the response is `502` with `success: false`, `error`, `cached_models` (the number of cached models still served), `categories` and a `detail` message.

## Computer Use

Lets agents see and control this computer's screen. Available only where AI Shuffle runs natively on a desktop: Windows, macOS, or Linux in an X11 session. Not in Docker, on a headless server, or in a Linux Wayland session.

### GET /api/v1/computer-use/status

**Auth:** Required

```json
{
  "available": true,
  "reason": "ok",
  "enabled": true,
  "active": false,
  "display": null,
  "display_label": null,
  "input_mode": "shared_desktop"
}
```

`available` and `reason` say whether this host supports it. When it does not, `reason` is one of `docker`, `env-disabled`, `no-display` (no desktop: `DISPLAY` is unset on Linux), `wayland`, `missing-deps` (Python packages), `missing-system-packages` (Linux screen-capture libraries), `x11-unreachable`, `x11-no-xtest`, `no-monitors` or `screenshot-probe-failed`; `detail` then says what to do and `missing` lists the packages to install. Both are `null` and `[]` when it is available. `active` is `true` while an agent is controlling the screen; `display_label` then names the display. The response also has live details (`action`, `busy`, `cursor`, `geometry`, `seconds_since`, `stop_reason`, `escape_available`, `overlay_available`). `input_mode` is `shared_desktop` or `dedicated_desktop`; see the input mode endpoints below.

On Windows, `mode` shows whether the agent is `working`, `waiting` for an idle moment, `borrowing` real input or using `foreground` control. `app` names the target. `route` identifies the last input method (`uia`, `message` or `borrowed`). `waiting_reason` is `user_active` while the agent waits. These fields can be `null`.

`escape_available` means pressing Esc on the host can stop this task at the time of the snapshot. It requires a working keyboard hook. Foreground tasks keep Esc throughout control. In Windows background mode it applies only during a real mouse or keyboard borrow, never between borrows, while waiting or while paused. The Stop controls work regardless of this field.

Add `session_id` to read the desktop status for a chat on the worker running it. The viewer must be signed in and able to read that chat. API keys and agent previews get the same inactive status for every chat. Requests for images (`panel=true`) or controls return `403` for these viewers. `mode` can also be `paused`. An active chat returns a `control_id` unless a call has control.

Without `session_id`, the host reports local activity. It includes `host_session_id` and `chat_title` only for viewers who can read that chat. Other signed-in viewers still see a safety indicator and can stop local input.

While the panel is open, pass `panel=true` for up to five recent actions and the last window view. `image` is a base64 PNG, not a video feed. `frame_age` is the age of the view in seconds. Pass `known=<frame_id>` to omit unchanged pixels. `region` gives the image’s left, top, width and height in desktop pixels. `possibly_stale` warns that a covered window may have stopped updating. Discard the image when `frame_id` disappears or the panel closes.

### POST /api/v1/computer-use/control

Send `session_id` and a `command`. A successful request returns `{"ok": true}`.

- `pause` and `stop` need no `control_id`. Repeating either is safe. When a call or approved Live task has control, only `stop` is available.
- `front` brings the granted window forward between actions or while paused. Check `can_front` and send the current `control_id`.
- `resume` hands control back. `borrow` skips the idle delay once, now or on the next wait within three seconds. Both require `can_authorize` (owner access) and the current `control_id`. If control changed or ended, refresh status rather than replaying the command.

### GET /api/v1/computer-use/enabled

Returns `{"enabled": false}`, the global switch.

**Auth:** Required

### PUT /api/v1/computer-use/enabled

Turn computer use on or off for all agents. Turning it off also stops any agent that is controlling the screen.

**Auth:** Owner only

```bash
curl -X PUT http://localhost:8000/api/v1/computer-use/enabled \
  -H "Authorization: Bearer $OWNER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"enabled": true}'
```

### GET /api/v1/computer-use/input-mode

Returns `{"input_mode": "shared_desktop"}`, the default. `dedicated_desktop` means only agents use this computer.

**Auth:** Required

### PUT /api/v1/computer-use/input-mode

Say whether a person shares this computer with the agents. With `shared_desktop`, the first screen-control request in every session asks a person, even in Bypass. With `dedicated_desktop`, that first request follows the session's permission mode, so a Bypass session or automation can take the screen with nobody there. Any other value returns `422`.

**Auth:** Owner only

```bash
curl -X PUT http://localhost:8000/api/v1/computer-use/input-mode \
  -H "Authorization: Bearer $OWNER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"input_mode": "dedicated_desktop"}'
```

### POST /api/v1/computer-use/stop

Take the screen back from the agent now. It does not turn computer use off. Returns `{"stopped": 1}`, the number of sessions stopped.

**Auth:** Required

## AI Shuffle Cloud

Cloud account, paid lease and remote-worker capacity for Settings. The historical `/license` routes remain compatible. See [AI Shuffle Cloud](/docs/getting-started/cloud).

### GET /api/v1/license

**Auth:** Required

```json
{
  "mode": "cloud",
  "source": "account",
  "state": "paid",
  "linked": true,
  "plan": "paid",
  "tier": "pro",
  "seats": 10,
  "seats_used": 1,
  "remote_worker_limit": 10,
  "renews_at": 1795132800000,
  "expires_at": "2026-11-20T00:00:00+00:00",
  "message": "Pro plan: 10 remote workers.",
  "allowed": true,
  "reason": null,
  "banner": null,
  "key_hint": null,
  "install_id": null,
  "lease_state": "none",
  "server_configured": false
}
```

There is no license key: the plan comes from the Cloud account this worker is signed in with (`source` is always `account`), so every worker signed in with the same account gets the same plan. `state` is `not_linked`, `free` or `paid`, and `plan` is `free`, `paid` or `null`. `tier` names the account's plan when the account reports it: `free`, `pro`, `ultimate` or `custom` (a license issued without billing). It is `null` without an account, when the account does not report a plan name or reports one this version does not know, and when it disagrees with `plan` (for example a lapsed Pro plan, which reads as `free`). `tier` only names the plan; `remote_worker_limit` is always the account's own count. `remote_worker_limit` is 0 without an account, 3 for a free account, and on a paid plan the account's count (Pro includes 10 and Ultimate 30), or 10 when the account does not report one. `seats` is the plan's seat count, up to 100: 0 without an account, 3 on a free account, and on a paid plan the account's count, or `null` when the account does not report one. `seats_used` is the number of remote workers in use, or `null` when the account does not report it. `renews_at` is the paid plan's renewal time in epoch milliseconds when the account reports it, and `expires_at` is the same time in ISO 8601; both are `null` otherwise. `message` describes the state, such as `Free account: 3 remote workers.`, `Pro plan: 10 remote workers.`, `Ultimate plan: 30 remote workers.` or, when `tier` is `custom` or `null`, `Paid plan: 100 remote workers.` The hub enforces actual capacity. `message` is quiet Settings information, not a global banner. For older clients, `allowed` is always `true`, `reason` and `banner` are always `null`, `key_hint` and `install_id` are always `null`, `lease_state` is always `none` and `server_configured` is always `false`. No Cloud state blocks local runs or updates.

## Notifications

The notification history behind the bell. Each caller (the owner, or each API key) has its own.

**Auth:** Required

The bell is the channel that reaches you: notifications arrive live in the open web, desktop and mobile app. Phone push notifications are not delivered; no current app version receives them. An agent's `NotifyDevices` tool sends push only to devices whose app declared it can receive push, so it normally reports `"delivered": false` with a `reason` (`no device can receive push notifications`, push in mock mode without Firebase credentials, or every device rejecting the message) and a note to tell you in chat instead. `delivered` is `true` only when such a device acknowledged the message.

### GET /api/v1/notifications

Query: `include_dismissed` (default `false`) and `limit` (default 100, at most 200). Returns `notifications` (newest first) and `unread` (count). Each has `id`, `severity`, `surface`, `category`, `source` (`server` or `client`), `title`, `message`, `session_id`, `read`, `dismissed`, `created_at` (milliseconds since the epoch) and `action` (`kind` and `payload`, or `null`).

### POST /api/v1/notifications

Add a notification to the history.

```bash
curl -X POST http://localhost:8000/api/v1/notifications \
  -H "Authorization: Bearer aih_your_key" \
  -H "Content-Type: application/json" \
  -d '{"severity": "info", "title": "Export ready", "message": "The report is in your workspace."}'
```

All fields are optional: `id` (sending the same `id` again does not duplicate it), `severity` (default `info`), `surface` (`notification`, `banner`, `toast` or `inline`; default `notification`), `category`, `title`, `message`, `session_id` and `action` (`{"kind": "...", "payload": {...}}`). Returns the stored notification.

### POST /api/v1/notifications/{notification_id}/read

Mark one read. Returns `{"ok": true}`, or `false` when it was not found.

### POST /api/v1/notifications/read-all

Mark all read. Returns `{"updated": 3}`.

### POST /api/v1/notifications/{notification_id}/dismiss

Hide one from the default list. Returns `{"ok": true}`.

### DELETE /api/v1/notifications

Clear the whole history. Returns `{"deleted": 12}`.

## Preferences

User preferences are stored and accessed per key. The owner and each API user have their own preferences.

### GET /api/v1/preferences/all

Get all preferences for the current user.

### GET /api/v1/preferences/{key}

Get a single preference value.

### PUT /api/v1/preferences/{key}

Set a preference value. `POST /api/v1/preferences/{key}` does the same, for `navigator.sendBeacon()` saves on page unload.

```bash
curl -X PUT http://localhost:8000/api/v1/preferences/theme \
  -H "Authorization: Bearer aih_your_key" \
  -H "Content-Type: application/json" \
  -d '{"key": "theme", "value": "dark"}'
```

The body must include `key` as well as `value`. Send `expected_version` (the `version` from a previous read) to get `409` instead of overwriting a newer value. An optional `write_id` (a UUID you choose for this edit) becomes the new `version`. Send the same `write_id` when you retry the edit: if that write already went through, the retry returns the saved value instead of `409`. Add `?only_if_missing=true` to write only when no value is set.

### DELETE /api/v1/preferences/{key}

Delete a preference.

## Generated Media

The listing and by-name routes read the shared workspace and return 403 for a project-scoped API key. Scoped keys use the `by-path` routes with a path inside their own project, worktree or checkout directories.

### GET /api/generated-images/

List AI-generated images.

### GET /api/generated-videos/

List AI-generated videos.

### GET /api/generated-audio/

List AI-generated audio. The list endpoints return `images`, `videos` or `audio`: each item has `filename`, `url`, `size_bytes` and `created_at`.

### GET /api/generated-images/by-path?path=...

Retrieve a generated image by absolute path. Also available for audio and videos.

## Files

Serve files referenced by sessions (read-only).

### GET /api/files/

List served files. Unscoped keys only.

### GET /api/files/{filename}

Retrieve a served file by name. Unscoped keys only.

### GET /api/files/by-path?path=...

Retrieve a served file by absolute path. This is the route the agent's chat download links use, and the only file route a project-scoped key can read.

### POST /api/v1/workspace/upload

Upload a file into the workspace folder, for example to attach it to a chat message.

**Auth:** Required. A project-scoped API key can only upload into its project's folders.

Multipart form fields: `file` (required) and `path` (optional folder, relative to the workspace; default the workspace root). The limit is 50 MB (`413` above it). File names starting with `.` are refused.

```bash
curl -X POST http://localhost:8000/api/v1/workspace/upload \
  -H "Authorization: Bearer aih_your_key" \
  -F "file=@notes.txt" \
  -F "path=my-project/docs"
```

Returns `filename`, `path` (relative to the workspace), `full_path`, `size` and `sizeFormatted`.

### GET /api/v1/artifacts/{hash}

Download a stored artifact, such as a screenshot an agent took or a page it showed with `ShowPage`, by its SHA-256 hash (64 lowercase hex characters). Chat events link to these as `/api/v1/artifacts/{hash}`.

**Auth:** Required, or a signed link. The caller must be able to open the session that created the artifact; pass `?session_id=` to open it through another session that references it.

Returns the file with its content type. HTML is always sent as a download: the chat shows a page only in a sandboxed frame. When another worker in your network holds the file, it is fetched from there or the response redirects (`307`) to a signed link. Unknown or malformed hashes return `404`.

## Templates

### GET /api/v1/templates

List prompt templates.

### POST /api/v1/templates

Create a prompt template.

## System

### GET /health

Health check (no auth).

### GET /health/live

Liveness probe (no auth). Returns `{"status": "alive"}` straight from the server's event loop, without touching the database. It fails only when the server process has stopped responding. The Docker container restarts AI Shuffle when this probe fails for about 5 minutes in a row. `/api/v1/health/live` is the same probe.

### GET /health/ready

Readiness probe (no auth). Returns 200 with `status: "ready"` when the database answers, and 503 with `status: "not_ready"` and a `reasons` list when it does not. The database check uses its own connection, so it does not wait behind other work. A server that is busy with many agents can briefly fail this probe. Docker may then show the container as unhealthy, but AI Shuffle is not restarted for it. `/api/v1/health/ready` is the same probe.

### GET /api/v1/version

Get API and Claude Code versions.

### GET /api/v1/stats

Get system usage statistics.

### GET /api/v1/tools/surface

Every tool a session can be given, grouped and discovered live from the running registries — the harness builtins, the app's bridge servers, and each configured MCP server. There is no hardcoded list.

**Query Parameters:**

| Parameter | Type | Description |
|-----------|------|-------------|
| `refresh` | boolean | Bust the per-server MCP tool-list cache (10 minutes otherwise) |

**Response:**

```json
{
  "groups": [
    {
      "id": "harness",
      "label": "Harness tools",
      "kind": "harness",
      "server": null,
      "available": true,
      "admin_only": false,
      "tools": [
        { "name": "Read", "description": "Read a file.", "risk": "read" }
      ]
    }
  ],
  "discovered_at": "2026-08-23T12:00:00Z",
  "errors": [],
  "is_admin": true
}
```

`kind` is one of `harness`, `app`, `ai`, `computer_use`, `browser`, `app_config` or `mcp`; `server` names the MCP server for `mcp` groups and is null otherwise. A group whose tools are unusable in this install (an AI tool with no API key, computer use turned off) reports `available: false`, and owner-only groups carry `admin_only: true` rather than being hidden. A server that fails to answer still appears — with an empty `tools` list plus an entry in `errors` — so a broken server is visible instead of silently missing.

This route replaced `GET /api/v1/tools`, `/api/v1/tools/builtin` and `/api/v1/tools/discover`, which are gone.

### GET /api/v1/memory/health

Owner only. The state of the installation owner's long-term memory on this worker. The worker checks itself once an hour and after each curation pass, without model calls, and repairs what it safely can: it moves exact duplicates and unconfirmed harvested facts nobody recalled or saw for a month into an archive that Recall can search. Older facts may later be permanently deleted when the archive fills or they expire; Recall cannot find deleted facts. Facts the user asked to keep are excluded from automatic archive cleanup. There is no retention setting yet. This route only reads; with no recent check it computes one without repairs. A worker with no saved facts reports `healthy` with empty lists.

**Response:**

```json
{
  "state": "attention",
  "checked_at": 1791054858.4,
  "signals": [
    {
      "id": "snapshot",
      "label": "Session snapshot",
      "state": "attention",
      "reason": "Sessions see 26 of 170 facts in one project; the rest need Recall.",
      "detail": { "scopes": [{ "scope": "project:abc", "in_scope": 170, "shown": 26, "omitted": 144 }] }
    }
  ],
  "repairs": [
    { "kind": "duplicates", "count": 2, "at": 1791051258.0, "summary": "Archived 2 exact duplicates." }
  ]
}
```

`state` is `healthy` or `attention`. Signals that need attention come first. `id` is one of `learner`, `usage`, `unconfirmed`, `duplicates`, `capacity`, `snapshot`, `curation`, `protected`, `saves`, `conflicts`, `when` or `delivery`; `detail` holds the counts behind `reason` and differs per signal. `conflicts` is always `healthy`: it notes pairs of rules the user asked to keep that fire in the same situation while only one of them says not or never (`detail.conflicts` counts them, `detail.pairs` lists up to 10 pairs of memory ids). It is a hint to check, not a verdict, and neither rule is held back. `delivery` is always `healthy`: its `detail` counts the memories handed to chats on this worker (`on_time` with a message, `late` with a tool result, and per trigger kind `command`, `path`, `tool` and `words`). `capacity` needs attention from 90% of the 512 facts the user can ask to keep; at 512 new ones are refused until one is forgotten, and nothing already saved is dropped. `repairs` lists the last 30 days, newest first; `kind` is `duplicates` or `unconfirmed`. When a check turns to `attention`, the owner gets one notification (category `memory_health`) for that stretch, at most once a day. The web UI shows the result only in Settings > Memory > Memory health, which asks again each time it opens; the check never adds an item to the sidebar's Needs you lane, because the worker repairs memory by itself.

## Logs

### GET /api/v1/logs

Recent server log lines, newest first, from an in-memory buffer of the last 5000.

**Auth:** Owner only

| Query | Default | Description |
|-------|---------|-------------|
| `limit` | 500 | 1 to 5000 |
| `level` | | `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL` |
| `search` | | Case-insensitive text match |

Returns `lines` (each `timestamp`, `level`, `logger_name`, `message`), `total` (buffered lines), `returned` and `levels` (levels present).

### GET /api/v1/logs/export

The whole buffer as a downloadable text file.

**Auth:** Owner only

### POST /api/v1/logs/client-error

Record an error seen by a client in the error log.

**Auth:** Required

```json
{ "message": "Failed to load session", "source": "frontend", "level": "ERROR", "url": "/chat/sess_abc123", "status_code": 500 }
```

`message` is required. `source` is `frontend`, `ws` or `api` (other values count as `frontend`); `level` defaults to `ERROR`. Optional: `detail`, `url`, `status_code`, `session_id`, `context` (object). Long values are cut to fit: `url` to 2048 characters, `level` to 16, `session_id` to 200, and a `context` over 16 KB is stored as `{"truncated": true, "original_bytes": ...}`. Returns `{"ok": true, "id": ...}`.

### GET /api/v1/logs/errors

The stored error log, most recent first.

**Auth:** Owner only

Query: `limit` (default 100, 1 to 500), `source` (`frontend`, `backend`, `ws` or `api`), `level` and `session_id`. Returns `errors` and `returned`.

## Documentation

### GET /api/v1/documentation

List all documentation pages (this docs system).

### GET /api/v1/documentation/{category}/{slug}

Get a specific documentation page with full markdown content.

### GET /api/v1/documentation/search?q={query}

Search across all documentation. Pages that hold the query's words together, in order, rank above pages that only have them apart. Each result's `snippets` are readable text around the match, without Markdown such as table pipes, link targets or emphasis marks.
