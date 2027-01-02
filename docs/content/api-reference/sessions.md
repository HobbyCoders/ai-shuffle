<!--
title: Sessions
description: Chat session management, search, export, and import endpoints
order: 2
-->

# Sessions API

Endpoints for managing chat sessions — listing, searching, creating, updating, deleting, exporting, and importing.

AI Shuffle no longer ships a default built-in agent. For ordinary session creation, supply an existing agent ID or configure a project default. Without either, the API selects the first configured agent; with no agents it returns `409` and asks you to create one. Install the optional starter team or create an agent first. Starter-team IDs are newly generated, not fixed IDs such as `general-purpose`.

An API key sees and acts only on the sessions it started (see [Own Sessions](/docs/api-reference/api-users#own-sessions)). A route that takes a `session_id` returns `403` for the owner's session, another key's, or one outside the key's project or agents, and `404` for an id that does not exist. The owner can use every session.

## Bounded chat history

The Chats panel keeps Active/Needs you separate from recent Settled history.
Settled starts collapsed unless you saved an expansion choice; its count covers
all server-visible settled chats, not only the loaded page. Opening reveals a
bounded recent window; Show more and Load older retrieve stable pages without
deleting history. Project/device filters explicitly apply to **loaded chats
only**, not the entire history. Search reaches all history, with **More chat
results** to continue beyond the first 20 matches.

`GET /api/v1/sessions/cursor` accepts `membership=active|settled|snoozed`
(membership is `is_active`, not `status`), plus `device_id` (the owning
instance ID). `snoozed` lists settled chats that carry a `snoozed_until` time;
`settled` leaves them out. The panel shows them in their own **Snoozed** group
under Active, soonest wake first.
`GET /api/v1/sessions/count` returns `{ "total": n }` without row enrichment,
using the same project/profile, device, tag, API-user/admin, instance, hidden
and worker predicates. `exclude_archived` is accepted only for old clients and
has no effect. API keys cannot request another user's total.

Archive is retired. Existing archived conversations become ordinary Settled
chats on upgrade, without changing transcript, ownership, project or real
activity timestamps. Opening history never starts work; sending explicitly
creates a fresh turn. Settling dismisses owner-facing prompts, not unrelated
Monitor jobs or subagents, and never clears an explicit Stop.

Upgrade every worker and refresh older clients to remove their cached archive
controls or read-only UI. During a rolling upgrade, upgraded workers normalize
old archive requests and signed catalogs. A catalog-only archived row becomes
Settled when first received; a later archived catalog never overrides newer
shared membership. An old execution owner can still display its own archive
state until it upgrades. Signed history is retained, not rewritten or re-signed.

Owner-only disposable test creation may set `disposable_test: true` on
`POST /api/v1/sessions` or a new-session chat WebSocket query. The chat is hidden
at birth (also when created on another worker), excluded from ordinary lists,
counts and search, and retained for direct-ID access and export. This is
explicit provenance, never inferred from a title. Cleanup must explicitly Stop
unfinished **test-owned** work before settling; ordinary Settle never means Stop.

## Lifecycle synchronization

Active/Settled membership is shared across paired workers; delete runs on the session's execution owner. An ordered replication backlog can delay these updates and newly created catalog rows. A child operation whose cascading parent has a known deletion record is recorded as a conflict rather than retried forever, allowing subsequent lifecycle updates to drain. This applies only to parents with generated, non-reusable IDs (sessions, tags, notes and API users). Its signed operation remains available for forwarding. A missing parent without a deletion record still waits for replication; permission rules always wait for their agent, whose ID can be reused.

`GET /api/v1/network/status` includes each peer's `sync_warning` and `stalled_streams` (origin, incarnation, next required `head_seq`, reason, pass count and Unix `first_seen_at`). A successful HTTP exchange does not erase a blocked-stream warning. Diagnostic counters are in-memory and restart with the worker. A stalled prefix does not automatically restart transcript backfill or bootstrap; missing retained operations continue using the existing verified state-copy protocol.

## User-message revision

Session list (including paginated/cursor lists) and detail responses include
`last_user_message_at`: a nullable, timezone-aware UTC timestamp, and
`last_user_message_seq`: the nullable integer event sequence of the latest
qualifying authoritative `message.user` event. `last_user_message_epoch` is its
nullable string event-log identity (the same lowest-event ID as the SSE log epoch).
The timestamp advances
when a user message is persisted, including the initial prompt, a delivered
mid-turn steer, a command, or a voice utterance. REST conversations, connector
messages, forwarded prompts on the executing worker, and delivered
owner-configured automation prompts also count. Autonomous agent notes,
wakes, and backend-authored voice notes do not count, even when their transport
role is `user`; their source provenance is preserved in both message stores.

Queuing alone does not advance it. The authoritative event-log insertion and
the legacy message insertion both update the session revision in their own
transaction. Retrying an already committed stable event ID does not advance
it or rebroadcast an answer. Event-log backfill/copy paths do not advance it.
Existing sessions keep `null` until their next user message; it is not
backfilled from turn counts or working time. Authoritative event inserts stamp
all three fields atomically, using the last newly inserted qualifying user event's
sequence (not the batch's final event). Stable-ID retries retain the original
sequence and epoch; rollbacks change none of them. Legacy-only message writes
update the timestamp but preserve the event sequence/epoch, which remain `null`
if never stamped.

After commit, the global WebSocket feed emits `user_session_updated` with
`session_id`, `updates.last_user_message_at`, `updates.last_user_message_seq`,
`updates.last_user_message_epoch`, and `updates.updated_at`,
even when that session is not open on the receiving tab. These match the persisted
revision. Both user-message and assistant-question stamp frames carry the row's
`updated_at` captured in the writing transaction, not the notification's delivery
time. It uses the same ISO 8601 serialization as the session list (including
fractional-second precision and the `Z` suffix for UTC), so clients can order row
snapshots consistently across delivery paths. A changed question sequence bumps
this timestamp; a null-question epoch-only stamp does not, but still sends the
row's current `updated_at`. Account/paired subscribers and other workers receive a session-list
invalidation and reload their authorized rows; worker replication carries all three fields.

Use event order, not wall-clock timestamps, for causal comparisons: a user answer
is later than a question only when all positions are non-null,
`last_user_message_epoch == question.epoch`, and
`last_user_message_seq > question.seq`, within the same session. Ignore lower
sequences from stale deliveries only within an equal epoch. Epochs are opaque
identities, not ordered counters. Discard old question anchors on SSE reset; do
not accept a snapshot from a different epoch as an answer to the current question.
This handles same-transaction prompts/questions and delayed pre-clear snapshots.

Event-backed detail and `/live` messages expose `seq` and `epoch`. The rendered
message `seq` is the last contributing event sequence (including folded assistant
deltas), not the first delta. Rich Fluid/store transcripts retain their IDs,
metadata and presentation; their positions are reconciled with the event
projection by stable event/tool IDs or exact text in occurrence order, before
pagination/truncation. Ambiguous occurrence counts or an unavailable event log
leave positions null rather than inventing a causal anchor. Legacy messages
without an event position have nullable `seq`/`epoch`; pagination offsets are not
event sequences. The SSE stream retains its event `seq` and supplies its log epoch
through the existing reset/caught-up protocol. Legacy WebSocket message frames
expose nullable positions too. Clearing resets `last_user_message_seq` and
`last_user_message_epoch` to `null`; the next log has a different epoch even though
its sequences restart at 1.

## Assistant-question revision

The same row, list/detail, `/live` `session_meta`, `/state`, global
`user_session_updated` updates and replicated catalog expose
`last_assistant_question_seq` (integer or `null`) and
`last_assistant_question_epoch` (opaque string or `null`). They identify the
newest nonempty assistant prose if it asks a question. The exact shared
`asksQuestion` predicate ignores inline code and URL/link targets. An ASCII `?`
counts only at the end of the final prose sentence (allowing closing quotes or
Markdown emphasis). A simple trailing list of choices may follow that question;
earlier self-questions followed by more narration do not count. Prose does not
request attention while the turn is running or parked, or after it is aborted.
An idle, finished turn can still show Awaiting reply until answered or settled.
Thinking, routine tools and system cards are not prose. AskUser/AskUserQuestion
tools suppress a prose preface so that a question is not counted twice; explicit
question cards and permission prompts still request attention during live work.

The append transaction stamps closed `message.assistant` prose and settled
streamed prose (using the last contributing text-delta sequence). Peer deliveries
and mid-turn steers do not split an open prose bubble. A steer answers that
earlier bubble even if subsequent deltas advance its position. Connection-drop
retries hide only prose whose bubble originated after the last attempt boundary,
matching the transcript's retry-card folding. An unfinished stream or later
non-question prose clears the sequence to `null` in the current epoch. Empty prose does not replace the previous nonempty prose. User answers
advance the user pair, not the assistant pair. The post-commit notification
captures the persisted epoch, never the epoch at delivery time. Stable-ID
retries and rollbacks do not publish new positions. No in-memory stream buffer
is required: streamed text is derived from the persisted log, including after a
restart. Older sessions/peers without this pair read as `null`.

Mark Needs you when the question sequence and epoch are non-null, the epoch is
the current session log epoch, and either the user sequence is null or the user
epoch matches and the question sequence is greater than the user sequence. Skip
this for the always-on agent's conversation (`conversation_session_id` of
`GET /api/v1/owner/agent`): the row carries the pair, but a typed question there
is not a wait.
Epochs are opaque: never compare sequence numbers from different epochs.
Clearing resets **both** revision pairs to `null`. Rewind removes user anchors
in the discarded branch and recomputes the question from surviving prose in the
same epoch. Discard cached anchors on reset/clear; delayed pre-clear snapshots
must not reintroduce them. An explicit null question sequence in a current-epoch
row/update clears the row-derived mark; a missing field from an older worker
remains available for the transcript-derived fallback.

## Mirrored transcript freshness

### GET /api/v1/sessions/{session_id}/sync-status

Reports `state` (`checking`, `syncing`, `current`, or `offline`) and
`pending_updates` without changing the transcript. Existing response fields are
preserved. `scope` identifies the comparison:

- `session`: for a materialized mirror with an observed owner transcript head,
  compare local `seq`/`epoch` with `owner_seq`/`owner_epoch`. In the same epoch,
  `pending_updates` is the non-negative sequence gap, not the owner's replication
  operation count. Unrelated chats, session-row/catalog churn and snapshot work
  do not make this chat `syncing`. Across epochs, the state is `syncing` and the
  pending count is the new owner's sequence ceiling, even if that is zero after
  a clear. Epoch identities are never numerically ordered. Sequence gaps are
  positions, not message counts (compaction can leave gaps). During multi-batch
  replacement, the new first-row epoch can coexist with an old tail. The mirror
  must also hold the owner's tail event identity at `owner_seq` before reporting
  `current`; until then the pending count is at least one even if the sequence
  gap is zero. The peer-only `tail_id` witness is read atomically with the epoch
  and ceiling and follows ordered replication; no in-memory replacement flag is
  required, so disconnects and restarts do not falsely complete the replacement.
- `owner`: the conservative owner-wide fallback until per-session data is
  available, including older peers and a missing local copy. Initial transcript
  downloads still return `state: syncing`, `transcript: downloading` and
  `pending_updates: 0`. Unknown session IDs still return `404`.

The authenticated peer exchange supplies requested owner-only transcript heads,
including committed events not yet published to the replication outbox. Interest
is bounded to 128 viewed sessions per receiving worker and expires 600 seconds
without polling. While a viewed session's head is unknown, a poll first exchanges
with the owner directly and waits up to 1.5 seconds for that head (one exchange
per owner, shared by concurrent polls; slower exchanges finish in the
background), so opening a chat does not wait for the next sync pass. Once known,
heads refresh with ordinary peer exchanges, not a new remote request per UI poll. Failed exchanges retain
known backlog. `current` means caught up to the last observed head, not proof
that the owner is online or has made no writes since that exchange. Locally owned
sessions return `scope: session`, `state: current` without comparison fields.

The head uses the same event sequence and lowest-event-ID epoch as SSE and
transcript positions. `last_user_message_seq`/`last_user_message_epoch` identify
only user messages and cannot substitute for this all-event watermark: assistant
output and subagent progress must also count. No timestamp ordering is used.

## Read the Suggested Next Reply

### GET /api/v1/sessions/{session_id}/composer-suggestion

**Auth:** Required, with the same session access checks as session detail.

Returns `{ "session_id": "…", "turn_id": "…", "suggestion": "…" }`, or `null` when no current eligible suggestion is available. This read never calls a model.

With **Suggest next reply** enabled (**Settings → General**), the latest generated hint is saved per code session, even if no browser is watching. The empty composer loads it on return/reconnect and after a turn completes. Switching sessions or reloading does not regenerate it. Starting or continuing a turn, or sending another user message, clears the hint on every watching device. Only the latest completed eligible turn can supply a new hint; reloading cannot restore a superseded hint. A cleared/rewound answer or disabling the feature also prevents the stale hint from being shown. An existing draft is never replaced. Pressing Tab or double-clicking/double-tapping the empty composer accepts the gray hint into the draft; it does not send the message. A single click/tap only focuses the input. Enter does not accept the hint. Escape dismisses it for that browser's current visit.

## List Sessions

### GET /api/v1/sessions

List sessions with optional filters.

**Auth:** Required

**Query Parameters:**

| Parameter | Type | Description |
|-----------|------|-------------|
| `project_id` | string | Filter by project |
| `profile_id` | string | Filter by agent |
| `status` | string | Filter by runtime status (for example active or failed); membership uses `membership` |
| `tag_id` | string | Filter by tag |
| `admin_only` | boolean | Only owner sessions |
| `api_users_only` | boolean | Only API user sessions |
| `api_user_id` | string | Only the sessions of this API user |
| `active_only` | boolean | Only active-group sessions |
| `limit` | integer | Max results (default: 50, max: 100) |
| `offset` | integer | Pagination offset |

```bash
curl "http://localhost:8000/api/v1/sessions?project_id=proj123&limit=10" \
  -H "Authorization: Bearer aih_your_key"
```

For an API key the list holds only its own sessions: `admin_only`, `api_users_only` and `api_user_id` are ignored, `project_id` is replaced by the key's project when it has one, and a `profile_id` outside the key's agents returns `403`. Search applies the same limits.

### GET /api/v1/sessions/paginated

Same as above but returns pagination metadata.

**Response:**
```json
{
  "items": [...],
  "total": 42,
  "has_more": true,
  "offset": 0,
  "limit": 20
}
```

### GET /api/v1/sessions/cursor

List sessions a page at a time using a cursor instead of an offset. Use this for long lists: each page continues exactly where the last one ended, even while sessions are being updated.

**Auth:** Required

**Query Parameters:** the same filters as `GET /api/v1/sessions`, plus:

| Parameter | Type | Description |
|-----------|------|-------------|
| `limit` | integer | Page size (default: 50, max: 100) |
| `cursor` | string | `next_cursor` from the previous page (omit for the first page) |
| `cursor_id` | string | `next_cursor_id` from the previous page |
| `exclude_archived` | boolean | Retired compatibility argument; no effect |

```bash
curl "http://localhost:8000/api/v1/sessions/cursor?limit=50" \
  -H "Authorization: Bearer aih_your_key"

# Next page
curl "http://localhost:8000/api/v1/sessions/cursor?limit=50&cursor=2025-01-15T10:35:00Z&cursor_id=sess_abc123" \
  -H "Authorization: Bearer aih_your_key"
```

**Response:**
```json
{
  "items": [...],
  "next_cursor": "2025-01-15T10:35:00Z",
  "next_cursor_id": "sess_abc123",
  "has_more": true
}
```

Sessions are ordered by most recently updated. Pass both cursor values back unchanged; stop when `has_more` is `false`.

## Search Sessions

### GET /api/v1/sessions/search/query

Search sessions by title and content.

**Query Parameters:**

| Parameter | Type | Description |
|-----------|------|-------------|
| `q` | string | Search query (required) |
| `project_id` | string | Filter by project |
| `profile_id` | string | Filter by agent |
| `limit` | integer | Max results (default: 20, max: 50) |

```bash
curl "http://localhost:8000/api/v1/sessions/search/query?q=authentication" \
  -H "Authorization: Bearer aih_your_key"
```

### GET /api/v1/sessions/search/paginated

Search titles and messages a page at a time. Title matches come first, then the sessions updated last. Takes the parameters of `/search/query`, plus:

| Parameter | Type | Description |
|-----------|------|-------------|
| `admin_only` | boolean | Only sessions that belong to no API user (ignored for API users) |
| `offset` | integer | Matches to skip (default: 0) |

**Response:**
```json
{
  "items": [...],
  "total": 21,
  "offset": 0,
  "limit": 20,
  "has_more": true
}
```

Ask for the next page while `has_more` is `true`. The search stops as soon as the page is full, so `total` is the number of all matches only when `has_more` is `false`. Before that it counts the matches up to the end of this page and one more. Closing the connection also stops the search on the server.

## Session Details

### GET /api/v1/sessions/{session_id}

Get a session with full message history.

```bash
curl http://localhost:8000/api/v1/sessions/sess_abc123 \
  -H "Authorization: Bearer aih_your_key"
```

**Response:**
```json
{
  "id": "sess_abc123",
  "title": "Fix auth bug",
  "status": "active",
  "project_id": "proj123",
  "profile_id": "your-agent-id",
  "messages": [
    {
      "id": 101,
      "role": "user",
      "content": "Help me fix the login flow",
      "created_at": "2025-01-15T10:30:00Z"
    },
    {
      "id": 102,
      "role": "assistant",
      "content": "I'll look at the auth code...",
      "created_at": "2025-01-15T10:30:05Z"
    }
  ],
  "created_at": "2025-01-15T10:30:00Z",
  "updated_at": "2025-01-15T10:35:00Z",
  "is_active": false,
  "snoozed_until": null,
  "tags": []
}
```

### GET /api/v1/sessions/{session_id}/events

Stream the session's event log as Server-Sent Events. This is how clients receive assistant text, thinking, tool calls and tool results, live and in order.

**Auth:** Required, with the same session access checks as session detail.

**Query Parameters:**

| Parameter | Type | Description |
|-----------|------|-------------|
| `from_seq` | integer | Replay events after this sequence number, then stream live (default: 0, the whole transcript, or the part after the last compaction; see below) |
| `tail` | boolean | With `from_seq=0`, open a long chat at its newest turns instead of replaying the whole transcript (default: `false`; see below) |

```bash
curl -N "http://localhost:8000/api/v1/sessions/sess_abc123/events?from_seq=0" \
  -H "Authorization: Bearer aih_your_key"
```

Each event is one frame. `id` is the event's sequence number; use the last one you saw as `from_seq` when you reconnect.

```
id: 42
event: assistant.text_delta
data: {"type": "assistant.text_delta", "seq": 42, "session_id": "sess_abc123", "turn_id": "...", "created_at": "...", ...}
```

Common event types include `turn.started`, `message.user`, `assistant.text_delta`, `assistant.thinking_delta`, `message.assistant`, `tool.use`, `tool.result`, `turn.usage`, `turn.completed` and `turn.aborted`.

In the replay, each run of consecutive `assistant.text_delta` (or `assistant.thinking_delta`) events from the same turn arrives as one merged frame: its `text` is the whole run and its `id` and `seq` are those of the run's last event. Live events after the replay are not merged.

When `from_seq` is `0` and the conversation has been compacted, the replay skips the compacted part, except for its durable `system.compaction_boundary` audit records. Those arrive first with their original `id`, sequence and timestamp. Then one synthetic `event: system.compaction_boundary` frame (no `id`; `data.elidedEvents` counts the skipped prefix) precedes the events from the first turn kept after compaction. A reconnect with `from_seq` above `0` replays from that point and never skips. Add `full=1` to a load from `0` to get every event, whether or not the conversation was compacted.

With `from_seq=0&tail=1`, a long chat opens at its newest turns: about 30, or fewer when they are large. The newest turn always arrives whole, and so does every turn that still has a running task or an unanswered question or permission request. The stream then starts with one `event: window_start` frame (`{"seq": S, "launches": [...]}`, no `id`): the replay starts at event `S`, and older events exist before it. `launches` holds the older events that started other chats and agents, which can still be working. To show older turns, read them page by page from `/events/earlier` (below), or request `from_seq=0&full=1` for all of them. Build the transcript again from the page's events followed by the ones you already have. Do not join separately built parts, because a later event can change an older turn. Without a `window_start` frame, the replay is the whole transcript, also when the conversation was compacted. This happens for shorter chats and for chats whose open turns reach too far back. A reconnect with `from_seq` above `0` ignores `tail`.

After the replay, the stream sends one `event: caught_up` frame (`{"seq": N}`, no `id`). When many events arrive at once later, for example after another worker was away, they come between an `event: catching_up` frame and another `caught_up`, so that a client can show them in one step. Idle streams send `: keepalive` comment lines.

### GET /api/v1/sessions/{session_id}/events/earlier

Read the turns before the ones you hold, one page at a time. Use it after a load with `tail=1`.

| Parameter | Type | Description |
|-----------|------|-------------|
| `before` | integer | The first event you hold: `seq` from `window_start`, or `start` from the page before. Required |
| `turns` | integer | Turns per page, `1` to `120` (default: about 30, or fewer when they are large) |

```json
{"start": 1204, "epoch": "...", "launches": [], "events": [{"type": "turn.started", "seq": 1204, "...": "..."}]}
```

`events` are the same events, in the same order, as a `full=1` replay sends for that range. `start` is the `before` of the next page, or `null` when nothing older is left. `launches` holds the older events that started other chats and agents before `start`. `epoch` names the log, like the `X-Log-Epoch` header of the event stream: when it differs from the one your stream gave you, load the chat again. The answer is `409` when the log is replaced during the read.

### GET /api/v1/sessions/{session_id}/live

Get live session state for streaming. Returns current partial messages and streaming status.

`?include_messages=false` returns the same metadata/lifecycle envelope with
`messages: []`, without loading or projecting any transcript. Add
`&owner_fields=true` to include `session_meta.id` (the session ID), `hidden`
(boolean), `parent_session_id` (string or `null`), `is_remote` and `device_name`.
The ID, hidden flag and parent ID are always present when requested, including
for hidden child chats and forks outside the sidebar page. `session_meta.title`
is always present, even when `null` or an empty string.

These fields use the same session ownership, API-user scope and paired-client
transcript access checks as session detail; `owner_fields` does not grant access
to another user's chat. The top-level `has_running_tasks` boolean counts
running durable background tasks and scheduled wake-ups that have not fired yet,
not retained terminal task cards. Session list, search and detail rows also carry
`next_wake_at` (ISO-8601 UTC or `null`): when the chat's next scheduled wake-up is
due, set only while nothing else runs in the background. The sidebar then shows
the chat at rest, as "Wakes 3:00 PM".
`parked_task_kind` is the session's parked-work kind (string or `null`). Both are
available without messages, so idle polling does not need session detail.

`session_meta.updated_at` carries the session row's current revision timestamp,
serialized identically to the session list and the stamp frames' `updates.updated_at`.
It is included both with messages and with `?include_messages=false`, so clients
can order this snapshot against list rows and WebSocket updates.

The response's `session_meta.last_user_message_at` is a nullable UTC ISO 8601
string with the same value and [user-message revision](#user-message-revision)
semantics as the session row, serialized identically to list/detail responses
(with a `Z` suffix for UTC). It is `null` until a qualifying user message is
persisted. It is included both with messages (the default) and with
`?include_messages=false`, which skips loading the transcript. Clients can use
this metadata-only snapshot to seed the revision without fetching session detail.
`session_meta.last_user_message_seq` and `session_meta.last_user_message_epoch`
accompany it in both forms, with the same nullable values as list/detail and the
session row. `session_meta.last_assistant_question_seq` and
`session_meta.last_assistant_question_epoch` accompany them with the same
[assistant-question revision](#assistant-question-revision) semantics.

### GET /api/v1/sessions/{session_id}/state

Get session state for client reconnection. The response includes the same
nullable UTC ISO 8601 `last_user_message_at` and nullable integer
`last_user_message_seq`, plus nullable string `last_user_message_epoch`, at the
top level, together with nullable integer `last_assistant_question_seq` and
nullable string `last_assistant_question_epoch`. This metadata-only route has no transcript.

### GET /api/v1/sessions/{session_id}/context-usage

Get how much of the model's context window the session is using, broken down by category.

**Auth:** Required, with the same session access checks as session detail.

```bash
curl http://localhost:8000/api/v1/sessions/sess_abc123/context-usage \
  -H "Authorization: Bearer aih_your_key"
```

**Response:** one of three shapes.

```json
{ "available": true, "source": "live", "usage": { ... } }
{ "available": true, "source": "persisted", "captured_at": "2025-01-15T10:35:00Z", "usage": { ... } }
{ "available": false, "reason": "not_connected" }
```

`source: "live"` comes from the running session. When the session is not running, the breakdown saved at the end of its last turn is returned as `source: "persisted"`. `reason` is `not_connected` (no saved breakdown), `timeout` or `unsupported`.

## Session Management

### PATCH /api/v1/sessions/{session_id}

Update session metadata.

`title` and `status` are query parameters, not a JSON body.

A chat that another paired worker runs is renamed on that worker first. If it is unreachable, the request returns `503`; if it refuses or needs an update first, `409`. The title then stays as it was, unless the `503` says the rename was not confirmed: it may still have been saved, and then shows once synchronization catches up. A copy left by a worker that was removed from the network can still be renamed here.

```bash
curl -X PATCH "http://localhost:8000/api/v1/sessions/sess_abc123?title=New%20Title" \
  -H "Authorization: Bearer aih_your_key"
```

### DELETE /api/v1/sessions/{session_id}

Delete a session and all its messages.

For a session owned by another paired worker, deletion runs on that worker before the local catalog copy is removed. The owner publishes a deletion record so other workers remove their copies when synchronization catches up. If the owner is unreachable, the request returns `503`; if it refuses the request or does not support remote deletion, it returns `409`. Neither failure removes the local copy. An orphaned copy whose owner is unknown or removed can still be deleted locally. The same routing applies to batch deletion, where failures are listed in `errors` and other items continue; after one unreachable-owner failure, that owner's remaining items fail immediately rather than repeating the connection timeout.

```bash
curl -X DELETE http://localhost:8000/api/v1/sessions/sess_abc123 \
  -H "Authorization: Bearer aih_your_key"
```

### POST /api/v1/sessions/{session_id}/clear

Clear the conversation but keep the session. The id, title, project and worktree stay; the transcript is emptied and the next message starts a fresh conversation. Running background tasks for the session are stopped.

**Auth:** Required

```bash
curl -X POST http://localhost:8000/api/v1/sessions/sess_abc123/clear \
  -H "Authorization: Bearer aih_your_key"
```

Returns `{"status": "ok", "session_id": "sess_abc123"}`. Returns `409` while a turn is running; stop it first.

### POST /api/v1/sessions/{session_id}/resume

Run the last turn again from where it stopped, without adding a message. This is the **Retry** action after a provider error.

**Auth:** Required

**Query Parameters:**

| Parameter | Type | Description |
|-----------|------|-------------|
| `if_busy` | string | `queue` (default) runs the retry after the current turn; `conflict` returns `409` instead |

```bash
curl -X POST http://localhost:8000/api/v1/sessions/sess_abc123/resume \
  -H "Authorization: Bearer aih_your_key"
```

**Response:**
```json
{ "turn_id": "...", "session_id": "sess_abc123", "queued": false }
```

`queued` is `true` when the retry waits behind a running turn. If a retry is already queued, that turn is returned with `"duplicate": true`. Claude Code sessions cannot be resumed this way and return `409`. When the provider cut the last reply off mid-stream, that partial reply stays in the transcript marked interrupted. If no tool call in it finished before the error, the retry starts again from the user's message and the partial reply stays on a side branch; if one did, the partial reply and its tool calls stay on the re-sent path, and the model reads them and the calls' error results before it continues.

### PUT /api/v1/sessions/{session_id}/run-settings

Change effort, Fast mode or the speed tier while a chat runs, or save a context-window choice separately:

```json
{ "context_window": 200000 }
```

The chosen window must fall within the model's range: from its Standard window (the smaller entry in `context_window_choices`) up to its Extended window (the larger, the model's full context). A value in between raises the Standard cap, so the chat compacts later than the default. The response acknowledges the saved `context_window`. It takes effect on the next turn, including a wake or retry; an in-flight request is not interrupted. A saved pin stays a ceiling when the model changes. An older chat whose picker choice was only remembered in its browser needs that choice selected again to save it on the worker. Unpinned chats keep their model's default window.

`speed` (`standard`, `fast` or `ultrafast`) sets the tier and the `fast` it implies; `fast` alone means Standard when off; when on it keeps a chat already on Ultrafast and is Fast otherwise (so an older client's off-then-on lands on Fast). The stored pair is always consistent: `fast` is `false` only with Standard. `ultrafast` is refused with 409 on a model that does not offer it. In API-lane chats the change applies from the next request. The answer and `GET /api/v1/sessions/{session_id}/live` include `speed`; older clients read `fast`, which is `true` for Ultrafast too. A parent hands its tier to its subagents, and a subagent it starts later takes the tier the parent has then, unless you picked a speed for that subagent's model. Each subagent gets the tier fitted to what it can run: Ultrafast only where its own provider and model offer it, otherwise Fast (for example on another account, on the Claude CLI, or on a worker running an older release). Another open tab or device of the chat gets the saved `fast` and `speed` in a `session_updated` event, also when a message send changes them (a speed picked together with a model switch is saved with the send).

In a Claude Code chat a Fast mode change reaches the running turn only with the next message. While that is so, the answer has `fast_applies_turn`, the id of the running turn, and `GET /api/v1/sessions/{session_id}/live` reports the same field until that turn ends. It is absent otherwise, including on lanes that switch at their next request.

### POST /api/v1/sessions/{session_id}/compact

Compact the chat's context now. This sends the chat a `/compact` turn. In a Claude Code chat, AI Shuffle compacts by default: Fluid trims older tool results, digests older turns, and folds older digests into one coarser summary of the oldest history, without a summarizer request. Your newest request stays whole while the chat still works on it, also when an automatic resume or finished background work started the latest turn. Compacting again keeps freeing space, because Fluid folds its own earlier digests again. This needs Claude Code 2.1.287 or newer, where the AI Shuffle mod loads. A compaction you ask for (this endpoint, **Compact first**, or a typed `/compact`) never uses Claude Code's summarizer: when nothing more can be reclaimed while keeping the current work as it is, the chat is left unchanged and shows **Nothing More to Compact**. If Fluid cannot be reached it shows **Compaction Failed** with the reason; either way nothing is summarized, and a message queued after it is still sent. Only an automatic compaction at the context limit falls back to Claude Code's summarizer when Fluid cannot free enough space, so a chat never overflows. Turn it off with **Smarter compaction** under Settings → Providers → Claude → Sessions (`PUT /api/v1/settings/claude-compaction`); the chat then runs Claude Code's own `/compact`, as does any chat on an older Claude Code. Subagents still use Claude Code's compaction. `HistorySearch` and `HistoryExpand` retrieve evicted content from that chat's stored history, including Claude Code's own text (skill and command text, attachments) that Fluid archives when it leaves the context; Claude Code's own text for the current request, and for the latest earlier request that has any, always stays verbatim. Any other chat runs the app's compaction: older tool results are trimmed and older turns are summarized, the newest work is kept as it is, and a summarized turn can still be read back with `HistoryExpand`. The chat shows **Context Compacted** when it worked, or **Compaction failed** with the reason. When the last request measured the current context, the card shows that provider measurement before compaction and an approximate size after compaction scaled from it. Otherwise both sizes are unscaled chars/4 estimates and the card says "(estimated)". A `~` marks an approximate size: the after size on a measured card, or both sizes on an estimated card. `compact_metadata.token_basis` says whether the sizes are based on a current measurement (`measured`) or chars/4 (`estimate`).

Successful manual and automatic compactions leave durable transcript entries with their timestamp, trigger and available token counts (and configured window when known). Reloading preserves earlier compaction entries even when older conversation turns are summarized. Summary text stays in recoverable history rather than the default visible row.

**Auth:** Required

```json
{ "turn_id": "...", "session_id": "sess_abc123" }
```

**Errors:** `409` while a turn runs or waits in the queue, `400` for a chat that cannot be compacted (voice).

### GET /api/v1/sessions/{session_id}/cache-state

Whether a message sent now would read a large context with a cold provider cache. The composer asks this before such a send and offers to compact first.

**Auth:** Required

```json
{
  "leg": "delegated",
  "context_tokens": 412000,
  "last_call_at": 1791172200.0,
  "idle_seconds": 5400.0,
  "cache_ttl_seconds": 3600.0,
  "cache_write_ttl": "1h",
  "threshold_tokens": 150000,
  "cold": true,
  "large": true,
  "warn": true
}
```

`cold` is `true` when the last real main model call is older than the route's `cache_ttl_seconds`. Zero-prompt snapshots, auxiliary calls and estimated usage do not refresh that time. Lifetimes are idle heuristics, not promises of a hit:

| Route | Idle gap |
| --- | --- |
| Claude Code subscription | 3600 seconds; 300 when the most recent real main cache-writing call wrote only 5-minute entries (credits/API-key mode); read-only calls preserve that evidence |
| Native Anthropic API | 300 seconds |
| ChatGPT subscription / Codex backend | `null`: idle time alone never marks it cold |
| OpenAI Responses API | 1800 seconds, including legacy sessions without a provider row |
| xAI API / SuperGrok | 300 seconds (heuristic) |
| OpenRouter | Upstream TTL capped at 600 seconds: `openai/` 600, `anthropic/` and other slugs 300 |
| Legs without a cache | `null` |

`cache_write_ttl` is `"1h"` or `"5m"` for delegated estimates, otherwise `null`; no request TTL options are changed. `large` is `true` from `threshold_tokens` (at least 150,000) up. `warn` is both `cold` and `large`. `context_tokens` is the last context reading, or the size of the last real prompt when there is none.

### GET /api/v1/sessions/{session_id}/limit-resume

Returns the chat's limit-stop and scheduled-resume state, even with the global resume setting off. All times are Unix seconds. `limit_stopped` is `null` unless the last turn that ran stopped on a usage limit. An unknown reset is explicit: `reset_at: null`, `reset_known: false`, `can_arm: false`, `reason: "reset_unknown"`.

**Auth:** Required

```json
{
  "session_id": "sess_abc123",
  "pending": null,
  "workers": [],
  "armed": false,
  "resume_at": null,
  "limit_stopped": {
    "turn_id": "turn_abc123",
    "provider": "claude",
    "reset_at": 1791173400.0,
    "reset_known": true,
    "can_arm": true,
    "reason": null
  }
}
```

When armed, `pending` holds the existing wake metadata (`fire_at`, `reset_at`, `provider`, `limit_key`, `compact`, `wakeup_id`); `armed` is true and `resume_at` equals `pending.fire_at`. `workers` lists paused background Task workers. This state survives reload and worker restart.

### POST /api/v1/sessions/{session_id}/limit-resume/arm

**Auth:** Owner only. Call the worker that runs the chat.

Send `{"turn_id": "turn_abc123"}` using the id from `limit_stopped`. Arms one continuation after that turn's reset without changing either global setting. Returns the same state as GET. Repeating the request returns the existing schedule without creating another wake. Reset lookup uses the stopped turn's end time, so clicking later does not age its provider reading out of the recency window. The actual wake includes the usual grace period, jitter and stagger; compaction and renewed-limit checks still apply.

Returns `409` with a readable `detail` for an unknown reset, a stale turn, a previously handled limit, or a stopped, settled, moved or busy chat. Manual retry remains available. A newer run, Stop, Settle or handoff invalidates the opt-in. Cancelling or consuming it does not allow another automatic continuation for the same limit.

The event log emits `system` frames with subtype `limit_resume` (`system.note` in storage). With the global setting off, a known reset emits `data.status: "available"`; an unknown reset emits `"no_reset"`. Both include `turn_id`, `provider`, `reset_at`, `reset_known`, `armed: false` and `resume_at: null`. Scheduling emits `"scheduled"` with `armed: true` and `resume_at`; the existing deferred, resumed, cancelled and dropped statuses still apply. Refetch GET after those events to obtain the current action state.

### POST /api/v1/sessions/{session_id}/limit-resume/cancel

**Auth:** Required, with normal session access. Cancelling a per-chat one-shot arm additionally requires the owner. Stopping a paused worker with `task_id`, or cancelling a globally scheduled automatic resume, keeps normal authenticated access.

Cancel the chat's scheduled resume. With `?task_id=<worker id>` it cancels the resume of that paused worker instead; the worker is then stopped. Returns `{"session_id": "...", "task_id": null, "cancelled": true}`, with `cancelled` `false` when nothing was scheduled. Returns `404` for a `task_id` that is not a paused worker of this chat. When the chat runs on another worker in your network, a `task_id` cancel is sent to that worker, where the resume is scheduled; `409` with a `detail` means that worker could not be reached or needs an update.

### POST /api/v1/sessions/{session_id}/wakeup/cancel

**Auth:** Required, with normal session access. Cancelling a per-chat one-shot limit resume additionally requires the owner.

Cancels the wake-up a resting chat waits for, on whichever worker runs the chat. Send `{"wake_at": "2027-01-01T15:00:00+00:00"}` with the chat's `next_wake_at`. Only that wake-up is cancelled; stopping the chat drops everything it still has pending. A usage-limit resume is cancelled as `limit-resume/cancel` does it.

```json
{ "session_id": "abc123", "cancelled": true, "has_running_tasks": false, "next_wake_at": null }
```

`cancelled` is `false` when no wake-up is due at that time any more. `has_running_tasks` and `next_wake_at` are the chat's values afterwards. Returns `409` with a readable `detail` when the worker that runs the chat refused, cannot be reached or needs an update.

### POST /api/v1/sessions/batch-delete

Delete multiple sessions at once.

```bash
curl -X POST http://localhost:8000/api/v1/sessions/batch-delete \
  -H "Authorization: Bearer aih_your_key" \
  -H "Content-Type: application/json" \
  -d '{"session_ids": ["sess_abc123", "sess_def456"]}'
```

Returns `{"deleted_count": 1, "total_requested": 2, "errors": [...]}` (`errors` is
`null` when every session was deleted). A session that does not exist or that the
caller may not delete is skipped and listed in `errors`. Other sessions in the
batch are still deleted; the response remains `200`. There is no reserved or
persistent assistant conversation exempt from deletion.

### POST /api/v1/sessions/{session_id}/archive

Retired alias for ordinary settlement, using the same authorization and shared membership path. The response includes the canonical `session` (`status: active`, `is_active: false`). It never stops running work.

### PATCH /api/v1/sessions/{session_id}/active

Set whether a session is in the Active group. Send a JSON body with the new value; the endpoint returns the updated session. Passing `false` settles the session (it moves to Settled); passing `true` moves it back to Active.

In a worker network, this is shared sidebar state, not an execution command. Any worker holding the session can save the change for an authorized caller even when the execution owner is offline. The change is durable locally and syncs on reconnect; concurrent edits use the network's last-writer-wins order. Owner catalog updates do not overwrite this membership. Settling dismisses a pending prompt: permissions are denied, questions and Vault requests are cancelled, and prose-question attention is cleared on the owning worker (on reconnect if it is offline); only a turn waiting on a prompt is interrupted, not other background work, placement, or ownership. Update all workers for consistent membership on every device.

Older clients may still send `"archived": true`; this means ordinary Settle, even when the execution owner is offline. `"archived": false` uses the explicit `is_active` value and does not restore old work or clear Stop. The legacy metadata query `status=archived` also means ordinary Settle. Signed legacy catalog updates and full snapshots are normalized on upgraded peers; an older server may still display its own archive UI until it upgrades.

There is no Archived settings page, Restore bar, Archive hover action or bulk Archive action. Desktop and the real mobile shell show former archived conversations in bounded Settled history and search. On touch, a left swipe settles a row or brings it back to Active, and a right swipe opens the snooze picker for that row (see Snooze below): it moves to **Snoozed** once you pick a time, and stays where it was if you close the picker. Holding a row in Needs you or Active lifts it: drag it to move it among its project's chats, or let go in place to start selecting (in the phone app this also opens the chat's actions).

Row swipes are judged where you lift, not at the last move the page received. Drag past 40% of the row (capped at 160px), or move at least 60px horizontally from the press and lift within 350ms. That short-swipe route includes brisk drags and counts any pause before moving; returning below 60px before lifting cancels it. The existing speed-based flick route also remains available for later flicks, but a short flick after a pause longer than 350ms can still cancel when a busy page misses its speed samples. The first decisive move locks the axis: a horizontal lock stays horizontal even if you lift diagonally, while a vertical start stays with list scrolling even if it ends horizontally. Only when no decisive move arrived does the lift choose the axis; horizontal displacement must then exceed vertical displacement.

```bash
curl -X PATCH http://localhost:8000/api/v1/sessions/sess_abc123/active \
  -H "Authorization: Bearer aih_your_key" \
  -H "Content-Type: application/json" \
  -d '{"is_active": false}'
```

#### Snooze

Send `{"is_active": false, "snoozed_until": "2026-11-16T14:00:00Z"}` to settle a chat until a time. `snoozed_until` is an ISO 8601 time with a timezone; it must be in the future. A past or naive time, or one sent with `"is_active": true` or `"archived"`, returns `422`. The chat moves to the **Snoozed** group (`membership=snoozed`) and its prompts stay open.

At that time the server moves it back to Active by itself, with no browser open. It comes back earlier when it needs you: a permission or approval request, a question for you, or a Vault request. It also comes back when you send it a message, speak to it on a call, or answer one of its question cards yourself (an Away answer or a dismissal does not count). A call on a chat that is only settled still leaves it settled. Progress, a finished turn and background work do not wake it, and snoozing does not stop work that is already running, such as a watch turn (settling still does). Agents see snoozed chats in `ListSessions` with `state="all"`, with their `snoozed_until`; `state="settled"` leaves them out. Settling it by name (including `SettleSession` with `session_ids`) ends the snooze; a sweep over all settled chats (`all_settled`) leaves snoozed chats alone. Any later `PATCH .../active` replaces the snooze: `true` unsnoozes it, and a plain `false` settles it without a wake time.

`snoozed_until` is part of the shared membership record, so a snooze set on any worker shows on the others and works while the execution owner is offline. The worker running the chat wakes it; other workers step in two minutes after it is due if it is still asleep. Workers that predate snooze accept the record and show the chat as Settled. A settle or unsnooze written by such a worker ends the snooze. A wake never undoes a newer snooze or settle.

### PUT /api/v1/sessions/{session_id}/workspace-folders

Set the extra project folders a code or voice session can work in, besides its own project. The list replaces the previous one.

**Auth:** Required. Every listed project must be one the caller can access.

```bash
curl -X PUT http://localhost:8000/api/v1/sessions/sess_abc123/workspace-folders \
  -H "Authorization: Bearer aih_your_key" \
  -H "Content-Type: application/json" \
  -d '{"workspace_project_ids": ["proj_def456"]}'
```

`workspace_project_ids` (required) holds up to 50 project ids; duplicates and the session's own project are dropped. Returns `{"workspace_project_ids": [...]}` as saved. Returns `400` for a chat-mode session and `404` when a newly added project does not exist.

## Background Tasks

### POST /api/v1/sessions/{session_id}/tasks/{task_id}/stop

Stop one background task (a background agent or a background shell) while the rest of the session keeps running. Task ids are listed in `activeTasks` from `GET /api/v1/sessions/{session_id}/live`.

**Auth:** Required

```bash
curl -X POST http://localhost:8000/api/v1/sessions/sess_abc123/tasks/task_123/stop \
  -H "Authorization: Bearer aih_your_key"
```

**Response:**
```json
{ "session_id": "sess_abc123", "task_id": "task_123", "ok": true, "kind": "shell" }
```

A task that had already finished returns `"ok": true` with `"detail": "already finished"`, so a stale row in the UI clears. A task the app can no longer reach is marked stopped and also returns `"ok": true`. `"ok": false` (still `200`, with a `detail` message) means the stop did not fully work: a background shell whose child processes outlived it, or a task the app cannot find (`detail` is `session not active`, `session not connected` or `task not found`).

When the chat runs on another worker in your network, the stop is sent to that worker and its answer is returned. If that worker cannot be reached, or runs a version too old to stop a single task, the response is `"ok": false` with a `message` that explains why in plain words, ready to show as is.

Background tasks do not survive a worker restart. When the worker starts again it marks every task the previous run left running as stopped (`status` `killed`, `reason` `server_restart`), so `activeTasks` and the sidebar no longer show it as running. The session that started those tasks gets one automatic turn listing which ones were interrupted. Processes the previous run started for agents and background shells (and the processes those started) are stopped at startup when the worker can confirm by process id, start time and command line that they are its own.

## Rewind

### GET /api/v1/commands/rewind/checkpoints/{session_id}

List the messages a session can be rewound to.

**Auth:** Required

Returns `success`, `session_id`, `error` and `checkpoints`, each with `uuid`, `index`, `role` (`user` or `assistant`), `message_preview`, `full_message` and `timestamp`.

### POST /api/v1/commands/rewind/execute/{session_id}

Rewind the conversation to a message: later messages are dropped from what the agent sees on its next turn.

**Auth:** Required

```bash
curl -X POST http://localhost:8000/api/v1/commands/rewind/execute/sess_abc123 \
  -H "Authorization: Bearer aih_your_key" \
  -H "Content-Type: application/json" \
  -d '{"target_uuid": "5f1c...", "target_role": "user", "include_response": true}'
```

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `target_uuid` | string | `""` | `uuid` of the checkpoint to rewind to |
| `target_role` | string | `user` | `user` or `assistant` |
| `include_response` | boolean | `true` | Keep the reply to the target message; `false` also drops the target message |
| `restore_chat` | boolean | `true` | Rewind the conversation |
| `restore_files` | boolean | `false` | Not supported: reported in `error` while the conversation still rewinds |
| `target_event_id` | string | | Names a user message that has no `uuid` yet by the `id` of its `message.user` event. Send `target_content` with it |
| `target_content` | string | | The text of that message. The rewind is refused, and nothing changes, when the saved message has another text |

Returns `success`, `message`, `chat_rewound`, `files_rewound`, `messages_removed`, `error`, `partial_success` and `warning`. A rewind needs `target_uuid` or `target_event_id`: a request with only a text or a count is refused. It is also refused when the agent's history has no certain match for the message: a match needs the agent's own message id, or the same text and the same send time on both sides. So a chat cannot be rewound to a message from another agent, a schedule or a voice call, to one that was delivered into a running reply, or to one from before send times were stored (November 2026). A chat that used Antigravity cannot be rewound at all, because the agent keeps its own copy of the conversation. A refused rewind returns `success: false` and `error`, and changes nothing.

## Swarms

A swarm is a set of tasks an agent hands to other agents, some waiting on others. These two endpoints use the `/api/sessions` prefix, without `/v1`.

**Auth:** Required. An API key must own the session.

### GET /api/sessions/{session_id}/swarms

```json
{
  "swarms": [
    {
      "id": "swarm_9c1e...",
      "session_id": "sess_abc123",
      "title": "Audit the API",
      "status": "running",
      "created_at": "...",
      "updated_at": "...",
      "tasks": [
        { "id": "scan", "title": "Scan routes", "agent": "agent_installed_uuid", "depends_on": [], "status": "completed", "worker_session_id": "...", "result": "...", "error": null, "started_at": "...", "finished_at": "..." }
      ]
    }
  ]
}
```

`status` (swarm and task) is `queued`, `running`, `completed`, `failed`, `cancelled` or `interrupted`.

A swarm left running when the app stopped is settled when the app starts again, or on its chat's next turn: each task takes its worker's real result, and the swarm becomes `completed` when every task completed, otherwise `interrupted`. A swarm with a worker that is still running waits until that worker ends. A task interrupted this way whose worker is continued later (for example with SendMessage) and completes takes that result, and the swarm becomes `completed` once every task has.

### POST /api/sessions/{session_id}/swarms/{swarm_id}/cancel

Cancel a swarm and its unfinished tasks. Returns `{"swarm": {...}}`, `404` for an unknown swarm, or `409` when it cannot be cancelled right now. For a chat that runs on another worker in your network, the cancel is sent to that worker; `409` then also means that worker could not be reached or needs an update, and `detail` says which. Task briefs and reports travel back only over HTTPS; on a plain `http://` LAN link the answer's tasks come from this worker's synced copy of the chat, which can lag the cancel by a moment, or `swarm` holds only `id`, `session_id` and `status` when that copy has not arrived yet. A caller whose access does not include the chat's transcript gets only `id`, `session_id` and `status` in `swarm`, without task briefs or reports. A swarm left running when the app stopped is cancelled here: its workers that are still running are stopped, and it is saved as `cancelled`.

## Vault

When an agent asks for access to a folder on this worker, a machine over SSH, or an HTTPS API service, the owner answers here. Access is temporary, lasts until it expires or the worker restarts, and each write, command or state-changing API request the agent attempts needs a separate approval (unless the session is in Bypass).

**Auth:** Owner only, and only from the desktop app window, the Android app signed in to the worker's HobbyCoders account, a browser at the worker's remote access address that signed in with that account and was approved, or a browser on the same machine using `localhost`, for a native worker that runs without Docker and without the desktop app, or through an HTTPS reverse proxy explicitly configured in `TRUSTED_PROXIES` on the local listener. Other connections get `403`, including plain `http://` LAN addresses and untrusted `X-Forwarded-Proto` headers sent to port 8000 (see [Remote access](/docs/getting-started/remote-access#vault-details)). Refused (`403`) for agent previews.

### GET /api/v1/vault/sessions/{session_id}

Returns `requests` (open asks: `id`, `kind` (`folder`, `machine` or `service`), `purpose`, `expires_at`), `grants` (`id`, `label`, `kind`, `target`, `expires_at`, `writable`, `fingerprint`), `actions` (actions waiting for approval: `id`, `grant_id`, `operation` (`write`, `command` or `http`), `arguments`, `expires_at`), `saved_connections` (the owner's saved sign-ins: `id`, `kind`, `label`, `target`, `fingerprint` and the non-secret fields the edit form shows; never a secret), `vault_available`, `folder_available`, `restart_revokes` and `password_sign_in` (this worker accepts a username and password for a web service; offer that choice only when it is `true`, because an older worker would send the password as a token).

A main chat's snapshot also lists the requests, actions and grants of the subagents (Task and Swarm children) it started on this worker, at any depth. Each of those carries `session_id`, the subagent's session, and `subagent`, its chat title. Answer, decline, approve or revoke them at `/api/v1/vault/sessions/{that session_id}/…`; the main chat's own id refuses them. The app shows no Vault UI in a subagent's own chat. Inherited handles are listed by the subagent's `ChatResources`; the owner's panel keeps the grant on the session that approved it, while a descendant's one-shot actions are still labelled and answered for that descendant.

Mirrored panels receive change notifications from the owning worker. As a fallback, identical cross-worker snapshots back off from 2 seconds to a 30-second maximum even if session events keep resetting the browser timer. Concurrent refreshes share one request. A bounded five-minute in-memory cache holds panel snapshots only (never credentials or usable broker grants); owner changes invalidate it immediately on delivery. Approval, revocation and other mutations always reach the owning broker and recheck authorization.


Service setup does not hold an agent tool open while the owner creates a token. `RequestChatAccess(kind="service")` returns immediately with `status: "awaiting_user"`, `request_id`, `kind` and a preparation `expires_at`. The private card can be reopened for 24 hours on the same running worker. Identical tool retries reuse the request without extending that deadline; cancellation, expiry, ownership change and worker restart invalidate it. Preparation grants no access. When the owner approves or declines the card, the host tells the requesting chat without an owner message: a notice at the next tool boundary of its running turn, or a new turn when it is idle. It names the approved handle (opaque ID, kind, permissions and expiry) or the decline, nothing else. A subagent's card shows in its main chat, so that chat gets the notice instead, naming the request and the subagent but not the handle; the subagent itself is never notified or restarted. Message it to continue. `ChatResources` also lists the handle. While preparation is pending, that tool can return `pending_requests` containing only request IDs, status, kind and expiry, never setup details or tokens.

`ChatResources` also lists this owner's saved sign-ins as `id`, `kind` and owner-chosen `label` only, never addresses, authentication settings or secrets. Use `RequestChatAccess(kind="machine" or "service", saved_id="...")` without connection hints or plugin sign-in to preselect an owned entry (pass `saved_id` alone). Blank or known placeholder hints are ignored; other conflicting hints are refused with the field named. Unknown or wrong-kind IDs are refused. The owner still reviews and approves the card; a saved entry is not a live grant. The owner snapshot includes `saved_id` on these requests.

Owners can enter an SSH hostname (up to 253 characters) in the private card. At approval the worker resolves it to exactly one unicast, non-loopback IP, pins that IP for the grant, and verifies the SSH host key as usual. Unresolvable or ambiguous names are refused; later DNS changes cannot redirect a live grant. The owner sees the pinned IP in the grant target. Agent-supplied `suggested_host` hints remain IP literals only.

Service requests in the owner snapshot also include `status: "awaiting_user"`, `service_provider` (`cloudflare` or `custom`) and `suggested_url`. These are non-secret preparation hints, not approved scope. The model can supply a known public HTTPS API base; credentials, query strings, fragments and private addresses are not allowed as endpoint hints. The Cloudflare preset supplies `https://api.cloudflare.com/client/v4`. Unknown or private endpoints must be entered in the private card, not the conversation. Folder requests can include an editable `suggested_path`; machine and folder requests still wait up to four minutes.

**Plugin services.** When an installed plugin declares a sign-in for a service, the agent can call `RequestChatAccess(kind="service", plugin="<plugin id>", service="<service name>")` instead of giving hints. Blank or known placeholder hints are ignored; other conflicting hints are refused with the field named. The plugin must be switched on and approved. The request in the snapshot then also carries `plugin` and `service`, and `suggested_url` is the address the plugin declares. Show the sign-in state from [GET /api/v1/plugins/oauth/status](/docs/api-reference/plugins#get-apiv1pluginsoauthstatus) and let the owner sign in there before granting. Sign-ins are stored per worker: for a session that runs on another device, sign in on that device. A grant for such a request also lists `plugin` and `service`, and its `target` is the declared address.

Tokens and passwords go only in the Vault card or **Settings › Vault**, never in chat, tool arguments or URLs. Saved sign-ins are kept encrypted, only when the owner chooses. An approved session's local Task descendants (including nested subagents) can use its existing handle with exactly the same permissions and expiry. No credential is copied and no lease is renewed. Revoking or expiring that grant ends access for every descendant, including pending actions and running connections. Each subagent uses its own confirmation mode: a parent's Bypass does not waive a child's action approval. Parents, sibling subagents and unrelated top-level chats cannot use a child's own grant; StartSession chats and ordinary forks do not inherit access. Grants never cross a worker boundary: run the private operation on the granting worker, or request separate owner-approved access where the child runs. Restart still revokes all grants on that worker. Closing a card does not grant or cancel the request. A grant's lifetime (1 to 480 minutes) starts when the owner submits it; one-shot action approvals keep their own expiry.

For Cloudflare, use a [scoped API token](https://developers.cloudflare.com/fundamentals/api/get-started/create-token/), not the Global API Key. Select only the Read permissions and account/zone resources needed for the requested inventory, with an appropriate provider token expiry. A read-only grant only sends GET and HEAD requests; it does not reduce the token's permissions at Cloudflare. Other services need their own documented API base and credential header.

Cloudflare [supports Authorization Code OAuth, including PKCE for public clients](https://developers.cloudflare.com/fundamentals/oauth/create-an-oauth-client/). That requires a registered client, configured redirect URLs and scopes; a publicly authorizable client also requires publisher domain verification. AI Shuffle does not ship a registered Cloudflare OAuth integration here. The guided private-token path is the available option for services no plugin declares; OAuth sign-in exists only for services an installed plugin declares (see above).

### POST /api/v1/vault/sessions/{session_id}/requests/{request_id}

Explicitly grant a current request, with a new connection or a saved one (`saved_id`), not both. Failed validation or connection checks leave preparation available for correction. No private input is returned or stored as a preparation draft.

```json
{
  "connection": {
    "kind": "machine",
    "label": "Build server",
    "host": "192.0.2.10",
    "port": 22,
    "username": "deploy",
    "fingerprint": "SHA256:...",
    "private_key": "-----BEGIN OPENSSH PRIVATE KEY-----...",
    "writable": false
  },
  "minutes": 60,
  "save_connection": false
}
```

`connection.kind` must match the request. For `folder`, send `path` instead of the SSH fields. For `service`, send `url` (an `https://` address, optionally with a path prefix), `secret` (the API key or token, 8 to 8,192 visible characters), `auth_header` (default `Authorization`), `auth_scheme` (default `Bearer`; empty sends the secret alone, for headers such as `X-API-Key`) and `writable` (allow POST, PUT, PATCH and DELETE). To sign in with a username and password instead (HTTP Basic), send `username` (up to 128 characters, no colon), the password in `secret` (8 to 8,192 characters), `auth_header: "Authorization"` and `auth_scheme: "Basic"`; any other header or scheme with a username is refused. Both take visible ASCII characters only (a password may also hold spaces): servers disagree on how other characters are encoded in Basic sign-in, and the worker could not reliably hide them if a service echoed them back. A `secret` sent with `auth_scheme: "Basic"` and no `username` must be the base64 form of such a pair, and is refused otherwise. The worker builds the header itself and does not pass the username, the password or the encoded pair to the agent. The password and the encoded pair are also redacted from responses. The username on its own is not redacted: the agent can read it if the service repeats it in a response. The worker completes a verified TLS handshake before granting; no request or credential is sent at grant time. Self-signed certificates are refused unless the owner explicitly supplies their SHA-256 certificate fingerprint in `fingerprint` through the private card. That exact certificate must still be valid and match the host; no global TLS check is disabled. `label` is 1 to 80 characters; `minutes` is 1 to 480 (default 60); `fingerprint` (`SHA256:...`) is optional; without it the server's key is pinned on first connect. `password`, `private_key`, `passphrase` and `secret` are never returned. Returns `{"granted": true, "saved": false}`. Connection failures return `400` with a message; secrets are never echoed.

A plugin service request is answered with `{"sign_in": true, "writable": false, "minutes": 60}` and no `connection` or `saved_id`; anything else returns `400`. The owner must already be signed in to that service on this worker (`400` otherwise, and the request stays open). `writable` is allowed only when the plugin declares `write` access. The grant holds no token: each `ChatHttpRequest` reads the current access token, sends it as `Authorization: Bearer`, and on a `401` refreshes the sign-in once and repeats the request once. Requests stay under the plugin's declared address, read-only and approval rules are the same as for other service grants, and the tokens are redacted from responses. If the plugin is switched off or its declaration changes, the grant stops working; if the refresh is refused, the saved sign-in is removed and the agent is told to have the owner sign in again.

### DELETE /api/v1/vault/sessions/{session_id}/requests/{request_id}

Decline a request. Returns `{"declined": true}`.

### DELETE /api/v1/vault/sessions/{session_id}/grants/{grant_id}

End a grant now. Returns `{"revoked": true}`.

### POST /api/v1/vault/sessions/{session_id}/actions/{action_id}

Approve or refuse one pending write, command or API request. Body: exactly `{"allow": true}` or `{"allow": false}`. Returns `{"accepted": true}`.

### DELETE /api/v1/vault/sessions/{session_id}/saved/{connection_id}

Forget a saved sign-in and end any grant that uses it. Returns `{"deleted": true}`.

### PATCH /api/v1/vault/sessions/{session_id}/saved/{connection_id}

Change a saved sign-in from a chat. Same body, rules and result as [PATCH /api/v1/vault/entries/{entry_id}](#patch-apiv1vaultentriesentry_id). The app uses this for a chat that runs on another device; for a chat on this worker it links to **Settings › Vault** instead.

A cancelled, expired, answered, restarted or ownership-invalidated request cannot grant access and returns `409`, including late or duplicate submissions. A grant or action that no longer exists also returns `409`. Correctable connection/input failures return `400`, validation failures return `422`, and worker faults return `500`; retryable errors do not extend preparation. The same grant error statuses are preserved when forwarding between updated workers.

For a session that runs on another device, these endpoints forward to that device over the worker network, and grants and approvals stay there. A new connection with a password, key or API secret is sent only when the other device is reached over HTTPS; otherwise the grant returns `409` and you can choose a saved sign-in or enter it on that device. While the other device is unreachable, `GET` returns an empty snapshot and changes return `503`.

### Saved sign-ins (Settings › Vault)

The owner's saved sign-ins, managed without a chat open. These endpoints contact nothing and grant nothing: an agent can use a sign-in only through a request the owner approves in a chat. Secrets go in and never come back.

In a [worker network](/docs/features/worker-network) the saved sign-ins sync to the owner's other workers, so every worker lists the same ones. They travel encrypted, and each worker stores them under its own encryption key. A change to the address, account or secret of a sign-in, or its removal, made on one worker ends the grants built on that sign-in on the others; a rename does not. A worker that saved sign-ins before they synced adds them to the shared list the first time it starts on a version that syncs them. A sign-in saved separately on two workers is then listed twice, under the same name, until one is removed.

**Auth:** Owner only, over the same connections as the Vault card (see above); other connections get `403`. An API user's sign-ins are never listed or changed here.

### GET /api/v1/vault/entries

Returns `{"entries": [...], "vault_available": true}`. A machine entry has `id`, `kind: "machine"`, `label`, `target` (`user@host:port`), `fingerprint`, `host`, `port`, `username` and `uses_key` (a private key is stored, not a password). A service entry has `id`, `kind: "service"`, `label`, `target` (the address), `fingerprint`, `writable`, `auth_header`, `auth_scheme` and `username` (set when it signs in with a username and password, otherwise empty). `vault_available` is `false` when this worker cannot encrypt right now. `409` when the Vault cannot be read.

### POST /api/v1/vault/entries

Save a sign-in. The body is the `connection` object of a grant (see [above](#post-apiv1vaultsessionssession_idrequestsrequest_id)) with `kind` `machine` or `service`; folders are not saved. `label` must be unique among the owner's sign-ins, and a new one is refused while 50 or more are saved. A machine needs a password or a private key (with its optional `passphrase`), not both. Returns `{"id": "..."}`. Invalid input returns `400` or `422` with a message that never quotes what was sent.

### PATCH /api/v1/vault/entries/{entry_id}

Change a sign-in. Send only the fields that change: `label`; for a machine `host`, `port`, `username`, `fingerprint` and one of `password` or `private_key` (with `passphrase`); for a service `url`, `fingerprint`, `writable`, `auth_header`, `auth_scheme`, `username` and `secret`. A missing or empty secret keeps the stored one. Switching a service between a token and a username and password needs the new credential in `secret`: a stored token is never reused as a password, or a password as a token. A sign-in keeps its kind.

Returns `{"updated": true, "revoked": 0, "host_key_cleared": false}`. Changing anything but the name ends the grants built on this sign-in in every chat (`revoked` is how many), since they hold the old address and credential. `host_key_cleared` is `true` when a new machine address dropped the pinned host key; the next connection the owner approves pins the new one.

### DELETE /api/v1/vault/entries/{entry_id}

Remove a sign-in and end the grants that use it. Returns `{"deleted": true, "revoked": 0}`.

## Browser Panel

### POST /api/v1/sessions/{session_id}/browser/panel/start

Start the session's shared browser (the Browser panel) without navigating it or taking control from the agent. No body.

**Auth:** Required

Returns the browser state: `runtime_id`, `revision`, `available`, `busy`, `target_id`, `active_tab_id`, `tabs` (each with `id`, `url`, `title`, `current`), `viewport` and `control` (`owner` is `agent` or `human`). An optional `notice` carries a plain message for the viewer, for example when a site never sent its captcha to this browser and the step has to be finished in the user's own browser. Returns `503` with a reason when the browser cannot start.

## Moving Sessions Between Devices

When several devices share one account, each session runs on one device at a time. These endpoints change which device runs it.

### POST /api/v1/sessions/{session_id}/adopt

Run the session on this device from now on (this device's own name in the device menu). The body is optional.

Plain chat sessions with no project move by conversation history alone, with their question cards and scheduled wake-ups; the device menu offers the move in a saved chat too. On the receiving worker the chat runs in that worker's own workspace folder. Files in the old worker's workspace folder, including chat attachments, are not copied. A project whose folder is not a Git repository on either worker also moves by history alone: the receiving worker must already have that project's folder registered, the session then runs in that folder, and no files are copied. A folder that is a Git repository on one worker but not on the other is refused ("Use the same kind of folder on both workers"), and an owning worker on an older release is refused with a request to update it. For a session in a Git project, cross-worker resume requires a Git project with a single `origin` remote pointing to the same repository on both workers. GitHub and other Git hosts are supported. Both workers must be online, and the receiving worker must already have a clone of the project.

After confirmation, the owning worker commits all non-ignored changes (including new files and deletions) and pushes the session branch without force. The receiving worker fetches that branch, creates a worktree or fast-forwards an existing clean branch checkout, then copies the conversation and native session context. Only after these steps succeed does ownership move. Ignored files, dependencies and local credentials are not copied.

There is no AI Shuffle file-bundle or total-context size cap for this handoff. Repository data travels through Git rather than the worker-to-worker response; Git-host limits and network timeouts still apply. Both workers need a version that supports Git-based resume.

Returns `409` for missing or mismatched remotes, an offline or busy owner, rejected pushes, dirty or divergent receiving checkouts, and unsupported Git states (conflicts, an unfinished operation, submodules, sparse or assume-unchanged files). Unignored `.env`, `.pem` and `.key` files also block automatic publication. Ownership stays on the original worker if a step fails. A commit or push that already succeeded is **not undone**; resolve the reported problem and retry.

**Auth:** Required

```bash
curl -X POST http://localhost:8000/api/v1/sessions/sess_abc123/adopt \
  -H "Authorization: Bearer aih_your_key"
```

**Response:**
```json
{ "session_id": "sess_abc123", "instance_id": "...", "adopted": true, "status": "adopted" }
```

`status` is `adopted`, or `already_local` (nothing changed, `adopted: false`). Send `{"follow": true}` to take the session without pinning it here, so a later message from another device moves it again; `status` is then `unpinned`. Returns `409` while the session is running on another device.

### POST /api/v1/sessions/{session_id}/move

Send the session to another device. Its next turns run there. `target_instance_id` is a device `id` from `GET /api/v1/cluster/installs`.

**Auth:** Required

```bash
curl -X POST http://localhost:8000/api/v1/sessions/sess_abc123/move \
  -H "Authorization: Bearer aih_your_key" \
  -H "Content-Type: application/json" \
  -d '{"target_instance_id": "target-device-id"}'
```

**Response:**
```json
{ "session_id": "sess_abc123", "instance_id": "target-device-id", "moved": true, "status": "moved", "pending_live_run": false }
```

`status` is `moved`, or `already_there` (`moved: false`) when the device already runs it. Returns `404` for an unknown device and `409` when the device is offline, the session's project is not checked out there, or a turn is running.

### Move when this turn ends

A session that is running a turn, has messages queued behind it, has a scheduled wake-up about to fire, is parked on background work (subagents, Monitors, background shells), or has a media generation running, cannot move until that work ends. A finished generation the chat has not shown and will not show by itself (after **Stop**) is not waited for: the move fails at once and says to ask for it first. These endpoints queue the same hand-off the agent's `HandOffSession` tool uses. They run on the worker that owns the session, whichever device you call.

| Method | Path | Body | Result |
|---|---|---|---|
| `GET` | `/api/v1/sessions/{session_id}/handoff` | none | `{"busy": {"running": bool, "tasks": [names], "queued": int, "wake": bool}, "pending": {"handoff_id", "worker", "target_id", "by", "moving"} or null}` |
| `POST` | `/api/v1/sessions/{session_id}/handoff` | `target_instance_id` (optional; omitted means this device), `stop` (optional bool) | `{"queued": true, "handoff_id": "uuid", "worker": "DesktopWorker", "after": "turn" or "queued"}` |
| `DELETE` | `/api/v1/sessions/{session_id}/handoff` | none | `{"cancelled": bool, "handoff_id": "uuid" or null}` |

**Auth:** Required

A queued move waits until the turn, the queued messages and the background work end, then commits, pushes and moves the session like `/move`. `after` is `queued` when queued messages run first; the waiter nudges their scheduler if the original enqueue kick was missed, only when no turn or run is live and at most once a minute. A draining turn gives streaming cleanup up to two minutes before treating a stuck stream as wedged; live background work still prevents eviction. An overdue wake-up with no live timer on the owning worker does not hold the move: its durable row moves normally so the destination can re-arm it. A near-future wake or an overdue wake with a live timer still holds the move. While a wake holds it, `busy` also includes `wake_due_at` (Unix seconds), `wake_overdue` and `wake_armed`, and the once-per-minute waiting log includes those details. Slow transfers log the current export/import step and elapsed times at INFO once a minute, before the operation finishes. It waits at most 10 minutes to become idle; after that it is cancelled and the chat says what was still running. `stop: true` stops the work first, as the Stop button does.

Messages you send while a move waits are held, not run. They run on the new worker after the move, in order. If the move is cancelled, fails or runs out of time, they run on the current worker instead; if a failed move did in fact reach the new worker, they follow the session there. Held messages stay stored on the old worker until the new one has taken each of them, so a restart loses none; delivery is retried for 5 minutes, and a new worker drops a message it already took, so none runs twice. A message the new worker refuses, never takes, or (on an older release) does not confirm is named in the chat, or in a notification when the chat cannot be reached; an older worker gets each message once and is never sent it again. A message whose send went unanswered (a timeout, a lost answer or a server error) is never named as not sent: when delivery ends, the old worker asks the new one by message id, counts one it has as delivered, and names one it cannot confirm as possibly already there, to check before sending it again. The resume turn below follows the same rule. Before the transfer starts, a held message also cancels the session's pending wake-ups, as a sent message does. Once the transfer is in flight it leaves the exported wake set alone; the newer message supersedes those wakes on the receiving worker before they are released.

A move the agent queued with `HandOffSession` resumes the chat on the new worker: after any held messages, one turn starts there with a short system-authored prompt naming both workers and the agent's hand-off note, so the agent continues the work. It is sent once (a resend after a lost reply or a restart is dropped by the new worker). A move you queue yourself, or one that is cancelled, starts no turn on the new worker, and neither does a move after you pressed Stop (on either worker). When the agent's move fails, runs out of time or is refused for an open prompt, the chat stays on the current worker and one system-authored turn starts there, after any held messages, telling the agent why and asking it to fix the cause and call `HandOffSession` again or tell you why it cannot. It is an ordinary wake-up of the chat, sent once per hand-off and kept across a restart: never for your own move or a cancelled move, and pressing Stop after the agent asked, deleting or archiving the chat, or the chat moving to another worker cancels it. A new worker on an older release cannot take the resume turn; the outcome row then says so and the chat waits for your next message there.

Scheduled wake-ups, such as a resume after a usage limit, move with the session. A worker on an older release cannot keep them; the chat then names each one that will not run (once, and only after the new worker accepted the move). If a wake-up is added or changed while the move is in flight, the move is refused and can be retried.

Known limits: if the new worker stops between taking ownership and storing the moved wake-ups, those wake-ups are lost. Files attached to held messages stay on the old worker. A message sent to the new worker while the old one is still delivering held messages there can run before them. A Stop pressed on the old worker is not remembered if that worker restarts before the move's delivery finishes, so the resume turn can still start.

The session records `handoff` rows for queued, cancelled, started and the outcome (`moved`, `failed`, `timeout`), so every device shows the pending move; the `moved` row is written on the new worker, which then owns the session. For an agent's hand-off its `resume` field is `send`, `question` when a detached card is pending or was resolved by the owning target, or `unsupported` / `unknown` when the new worker cannot take the resume turn; a resume turn the new worker refused adds a `resume_failed` row. A queued move is stored on the owning worker, so it survives a restart of that worker; a move that cannot resume is recorded as cancelled. Returns `409` when a move is already queued, the target is unknown or offline, the owning worker cannot be reached, or an approval or Vault card is open ("Answer or dismiss the open prompt first."). A question-only wait can move: a blocking Fluid `AskUser` (without `_nonblocking`) is cancelled here and re-asked with the same text and options as a durable card on the target; answering it queues a fresh agent turn there. The answer includes the hand-off context and note when this worker is the card's designated target and owns the session, even before the later `moved` note arrives or if recording that note fails; answering after a failed, cancelled or timed-out move never claims the chat moved. For the current hand-off, a pending card or a resolution stamped by the owning target suppresses an extra continuation. Target answers and cancels store this marker atomically with their decision, so a mirrored resolution cannot trigger a duplicate turn. A source-side answer, cancellation or dismissal before the move does not consume the hand-off note: the automatic continuation still carries it once. Ordinary cards and older hand-offs do not suppress a new continuation. Older detached cards without target metadata use the matching `moved` record to confirm their context; this compatibility fallback cannot verify the target and can repeat an old moved-from/to description after the chat moves back. CLI `AskUserQuestion` and nonblocking Fluid questions are already posted cards: they travel with the chat without delaying the agent's hand-off continuation or dropping its note. Other live tools, background work, queued messages and wake-ups about to fire still hold the move. Both workers must support moving question cards; an older target is refused without dropping the question, and a target whose capabilities have not arrived yet is waited for. Transient question-preparation failures retain the move and durable card. After a committed detach, interruption and callback notification are retried if needed; failed card broadcasts or attention publication are not replayed, but the saved card remains available on reload. While waiting, the owning worker logs what still holds the move at least once a minute.

Each new request gets a UUID4 string, `handoff_id`, persisted with the pending move across restarts. Repeating the agent's request for the same pending destination returns the same id; cancelling and queuing another move (even to the same worker) gets a fresh id. `HandOffSession` returns `{"queued": true, "handoff_id": "uuid", "worker": "DesktopWorker", "message": "..."}`, or, with `cancel: true`, `{"cancelled": bool, "handoff_id": "uuid" or null}`. A cancellation with nothing pending has a null id. Replacement requests are refused while cancellation is being recorded; retry after the cancellation response. The queued `message` names what holds the move besides the calling turn (queued messages, running background tasks such as subagents, Monitors and background shells, a wake-up due within a minute) and says it waits at most 10 minutes, or says nothing else holds it.

Transcript events have `type: "system"`, `subtype: "handoff"`, `content`, and `data: {"handoff_id": "uuid", "status": "...", "content": "...", ...}`. Group the tool result and these rows by id, not worker label. The same id travels in the transferred `started` row and in the destination note control payloads for `moved`, `held_failed` and `resume_failed`. Existing status-specific fields (`worker`, `by`, `note`, `after`, `still`, `reason`, `resume`, message counts and texts) are unchanged. Historical records and notes from older workers may lack the id; new notices about pre-id legacy moves or `nothing_queued` have a null id and must not settle a newer identified move.

**Source-side completion:** no `sent` transcript row is added. The destination imports the transcript snapshot before asking the source to commit ownership. Before that commit, success is not known; after it, a new source row would not be in the transferred snapshot (and would consume a sequence number independently of destination events). Instead the source emits `user_session_updated` with `session_id` and `updates: {"owner_device_id": "target-device-id", "instance_id": "target-device-id", "placement": {"where": "runner:target-device-id"}}` when ownership commits, including on an idempotent commit retry. This does not depend on the outer receive call returning. The source UI should settle its current hand-off when the session's `owner_device_id` becomes its target device id; use `GET /handoff`'s `pending.target_id` rather than a worker label. Reconnecting clients read the authoritative session owner. Account/paired clients receive a sessions resource-change notification and refetch their authorized session instead of receiving the legacy lifecycle payload. The destination's `moved` row remains the transcript outcome.

## Session Sync

### GET /api/v1/sessions/{session_id}/sync

Polling fallback for WebSocket. Get changes since a sync ID.

**Query Parameters:**

| Parameter | Type | Description |
|-----------|------|-------------|
| `since_id` | integer | Return changes after this sync ID (default: 0) |

## Export & Import

### GET /api/v1/sessions/{session_id}/export

Export a session.

**Query Parameters:**

| Parameter | Type | Description |
|-----------|------|-------------|
| `format` | string | "markdown", "json", or "jsonl" (default: markdown) |
| `share_safe` | boolean | Filter recognized credentials from the export only (default: false). Does not change stored history. |

**Private backup:** In the chat actions menu (click the chat's title; on a phone tap it, then **Export and details**), **Download private backup (.jsonl)** preserves raw history for backup/re-import. It may contain secrets; keep it private. Existing requests without `share_safe=true` retain their original behavior.

**Sharing:** Choose **Export for sharing (.md)** to remove recognized secrets from a separate Markdown download. Review all content before posting: this is defense in depth, not arbitrary-secret detection, and is not a raw backup. Sharing files end in `-share-safe.md` (or `.json`/`.jsonl` for those API formats). Responses include `X-Transcript-Privacy: share-safe` or `private-raw`. Malformed raw JSONL returns `422` for sharing exports, never an unfiltered fallback.

**Harness context:** The app adds private context to each prompt for the model, such as saved memory facts and environment details, inside `<system-reminder>` blocks. Session reads, the live event feed, Markdown and JSON exports, and sharing exports leave these blocks out of user messages. The private raw JSONL backup keeps them, because it is the exact history used for re-import. Only complete blocks in the app's own format, on their own lines and starting with one of the app's known headers, are left out; text you typed, including the literal words `<system-reminder>` inside a sentence, is kept.

```bash
# Export as Markdown (default)
curl "http://localhost:8000/api/v1/sessions/sess_abc123/export?format=markdown" \
  -H "Authorization: Bearer aih_your_key" \
  -o session.md

# Export as JSON
curl "http://localhost:8000/api/v1/sessions/sess_abc123/export?format=json" \
  -H "Authorization: Bearer aih_your_key" \
  -o session.json

# Export for sharing (recognized credentials filtered; review before posting)
curl "http://localhost:8000/api/v1/sessions/sess_abc123/export?format=markdown&share_safe=true" \
  -H "Authorization: Bearer aih_your_key" \
  -o session-share-safe.md

# Private raw backup (JSONL); may contain secrets, do not share
curl "http://localhost:8000/api/v1/sessions/sess_abc123/export?format=jsonl" \
  -H "Authorization: Bearer aih_your_key" \
  -o session.jsonl
```

### GET /api/v1/data-export/all

Download everything in one ZIP: every chat, every agent and the project list. This is **Settings → System → Export all data**. Owner only: API keys and paired devices without owner rights get `403`.

The ZIP is built while it downloads, one chat at a time, so a long history can take a few minutes. It holds one folder, `ai-shuffle-export-<date>-<time>/`:

| Path | Contents |
|------|----------|
| `README.txt` | What the export holds and what it leaves out. |
| `chats/<date>-<title>-<id>/chat-private.jsonl` | The chat's private raw backup, the same file as `format=jsonl` above. Missing for a chat with no saved history. |
| `chats/<date>-<title>-<id>/chat-private.md` | The same chat as Markdown, the same as `format=markdown`. |
| `agents/<agent_id>-agent.json` | The agent's export file, importable with `POST /api/v1/agents/import`. `env` is always `null`. |
| `projects.json` | The projects, as `GET /api/v1/projects` returns them. |
| `manifest.json` | `type: "ai-shuffle-export"`, the counts, and each chat's metadata, files and any `problems` (why a file is missing). |

**Never included:** AI provider sign-ins and API keys, tokens, saved credentials, app settings, the install key, `.env` files, and agents' environment variables. **Private:** chats are raw backups, so anything typed into a chat or printed by a tool is in the file. The response carries `X-Transcript-Privacy: private-raw`; keep the file private.

### POST /api/v1/sessions/import

Import a session from JSON file.

**Auth:** Required

The imported session belongs to the caller. For an API key, an export that names an agent outside the key's assigned agents returns `403`, and a key limited to one project files the session under that project (an export naming another project returns `403`). For the owner, and for an API key with no project limit, an export naming a project this install does not have is imported without a project.

Errors: `400` for a file whose name does not end in `.json`, invalid JSON, JSON that is not an object, a missing `session` or `messages` field, a `session` that is not an object or `messages` that is not an array, a message that is not an object, a `title`, `profile_id` or `project_id` that is not a string, a `total_cost_usd`, `total_tokens_in`, `total_tokens_out` or `turn_count` that is not a number, or a message the transcript cannot hold (the `detail` names the message by number: `metadata` or `metadata.timestamp` of the wrong type, a `role`, `type`, `subtype`, `toolName`, `tool_name`, `agentType` or `agentDescription` that is not a string, an `id`, `toolId` or `tool_id` that is neither a string nor a number, or `content` that is neither a string nor an array); `413` for a file over 50 MB. These are checked before anything is saved. `500` with "Could not write the imported transcript; nothing was imported." when the transcript cannot be written; the new session is removed again, so nothing is left behind.

### POST /api/v1/sessions/import-jsonl

Import a Claude Code CLI JSONL session.

**Auth:** Owner only

## Session Forking

### POST /api/v1/sessions/{session_id}/fork

Fork a session at a specific message, creating a branch.

```bash
curl -X POST http://localhost:8000/api/v1/sessions/sess_abc123/fork \
  -H "Authorization: Bearer aih_your_key" \
  -H "Content-Type: application/json" \
  -d '{"message_index": 5}'
```

## Create an Empty Session

### POST /api/v1/sessions

Create a session without a first message. The composer's call button uses it: it creates the conversation from the current picks and then starts a call on it. Send the first message later over the chat WebSocket with the returned `session_id`.

**Auth:** Required

All fields are optional. `project_id` or `project_v2_id` (not both) files the session under a project; with neither it is projectless. `mode` is `code` (default) or `chat`; `voice` is refused with 400. `worktree_id` runs the session in an existing worktree of `project_id`. `overrides` takes the same `model`, `effort`, `permission_mode`, `context_window`, `fast`, `speed` and `workspace_project_ids` as a query and stores them as the session's run settings. `away_mode` (`true` or `false`; anything else is refused) creates the session with Away on (questions get their recommended answer, approval requests are declined); the reply's `away_mode` says whether it is on, and is `false` when the device that runs the session needs an update to take it. Agent rules match `with-worktree` below.

`target_instance_id` (a device `id` from `GET /api/v1/cluster/installs`) creates the session on that device, which then runs it, as a first message with a device pick does. This install keeps a read-only copy. A call on it still runs here: see [Calling a chat another worker runs](/docs/features/voice#calling-a-chat-another-worker-runs). It returns `409` when the device is unknown, offline, awaiting approval or does not have the project checked out, and when the device does not accept the session; nothing is left behind in that case. If the device was reached but did not answer, even when asked a second time, it returns `409` and keeps the read-only copy here, since the device may have created the session. If the session does not respond, delete it and start a new one. It cannot be combined with `worktree_id` (`400`).

A refusal adds `"not_created": true` next to `detail` when no session was made, here and for `with-worktree`. Without it the session may exist, as in the last case above.

```bash
curl -X POST http://localhost:8000/api/v1/sessions \
  -H "Authorization: Bearer aih_your_key" \
  -H "Content-Type: application/json" \
  -d '{
    "project_id": "proj123",
    "profile_id": "your-agent-id",
    "overrides": {"model": "sonnet", "permission_mode": "default"}
  }'
```

Returns `{"session_id": "...", "mode": "code", "away_mode": false}`.

## Worktree Sessions

### POST /api/v1/sessions/with-worktree

Create a session linked to a git worktree for isolated development.

**Auth:** Required

For an API key with assigned agents, `profile_id` must be one of them (403 otherwise). When it is omitted the key's only agent is used, or 400 if it has several; the project's default agent is not used. With a `prompt`, `overrides` apply to the first turn; without one they are stored as the session's run settings. `away_mode` works as in `POST /api/v1/sessions` above.

```bash
curl -X POST http://localhost:8000/api/v1/sessions/with-worktree \
  -H "Authorization: Bearer aih_your_key" \
  -H "Content-Type: application/json" \
  -d '{
    "project_id": "proj123",
    "profile_id": "your-agent-id",
    "branch_name": "feature/new-feature",
    "create_new_branch": true,
    "base_branch": "main"
  }'
```
