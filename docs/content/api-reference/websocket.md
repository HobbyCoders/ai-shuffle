<!--
title: WebSocket
description: Real-time WebSocket endpoints for chat control and sync
order: 4
-->

# WebSocket API

Real-time bidirectional communication for chat control: starting and stopping turns, permission prompts and questions. Message content (assistant text, thinking, tool calls and results) does not travel on these sockets. It streams over the session event feed, `GET /api/v1/sessions/{session_id}/events` (see [Sessions](/docs/api-reference/sessions)).

## Chat WebSocket

### WS /api/v1/ws/chat

Primary WebSocket connection for chat. It starts and stops turns, carries permission requests and questions, and keeps several devices on the same session in step.

There is no `session_id` path parameter — the session is selected per message. Send a `query` with a `session_id` to continue an existing session, or omit it to create a new one (the server replies with `session_created`). Authentication is via the `token` query parameter or a session cookie.

**Connection:**
```javascript
const ws = new WebSocket('ws://localhost:8000/api/v1/ws/chat?token=aih_your_key');

ws.onopen = () => {
  console.log('Connected');
};

ws.onmessage = (event) => {
  const data = JSON.parse(event.data);
  console.log('Received:', data.type, data);
};
```

**Sending a message:**
```javascript
ws.send(JSON.stringify({
  type: 'query',
  prompt: 'Help me fix this bug',
  session_id: 'sess_abc123',   // omit to start a new session
  profile: 'your-agent-id',   // an agent id from GET /api/v1/agents
  project: 'my-project'
}));
```

### Message Types (Server → Client)

| Type | Description | Key Fields |
|------|-------------|------------|
| `user_streaming_sessions` | Sent once on connect: your sessions that are running a turn now (for an API key, its own sessions) | `sessions` (each with `session_id`, `project_id`, `worktree_id`, `worktree_branch`, `compacting`), `session_ids` |
| `user_compaction_changed` | One of your sessions started or stopped compacting its context (sent to every device of the owner) | `session_id`, `compacting` |
| `session_attention_snapshot` | Sent once on connect: your sessions with a prompt still waiting for an answer | `sessions` (each with `session_id`, `count`, `kind` of `permission` or `question`, `questions`) |
| `session_attention` | A prompt of the session was opened or closed; sent to every device of the owner. `count` is every prompt that waits, `questions` how many of them are questions (the rest are permissions). A Task worker's approval counts for the parent session that shows it | `session_id`, `count`, `kind`, `questions` |
| `history` | Message history for a session (on `load_session`) | `session_id`, `session`, `messages`, `isStreaming` |
| `session_created` | New session created for an omitted `session_id` | `session_id`, `title`, `request_id` (echoed if sent), `away_mode` (whether Away is on, if the `query` asked for it) |
| `tool_use` | A tool call started (for tracking pending tools) | `session_id`, `id`, `name`, `input` (replaced by a truncation marker when over 4 KB) |
| `tool_result` | A tool call finished | `session_id`, `tool_use_id`, `name`, `output`, `is_error` |
| `permission_request` | A tool needs approval. `deferrable: false` marks a request that can only be approved or denied (a Switch model prompt or a provider safety check); it is absent otherwise. It does not say which `remember` values the request takes; read `remember_scopes` from `get_pending_permissions` | `session_id`, `request_id`, `tool_name`, `tool_input`, `queue_position`, `queue_total` |
| `user_question` | The agent asks the user a question | `session_id`, `request_id`, `tool_use_id`, `questions` |
| `done` | Turn complete | `session_id`, `metadata` (`total_cost_usd`, `tokens_in`, `tokens_out`, `model`, `duration_ms`, ...) |
| `interrupted` | Turn ended by an interrupt | `session_id`, `message` |
| `interrupt_confirmed` / `interrupt_failed` | Reply to `interrupt_for_query` | `session_id`, `turn_continues` (`true` when the running turn was kept), `message` (on failure) |
| `stop_result` | Reply to a `stop` whose `turn_id` names a turn that had already ended with no work still running from it, so nothing was stopped (`stopped: false`). Show the message and stop waiting for that Stop; a Stop that stopped something is answered by the turn's own end instead. A repeat Stop while that turn is still being stopped (interrupting or draining) gets no reply, so the page keeps waiting on the first | `session_id`, `turn_id`, `stopped`, `message` |
| `query_queued` | The send was admitted durably (locally or by the executing worker). Correlated sends receive `client_message_id` and `turn_id`; older queued-only acknowledgements may omit them | `session_id`, `client_message_id`, `turn_id` |
| `session_not_found` | Reply to `load_session` for an unknown session (and, for an API key, for another principal's session) | `session_id` |
| `session_closed` | Reply to `close_session` | `session_id` (null when no session was selected) |
| `permission_response_ack` | Reply to `permission_response`. `result` is `{"resolved": true, "auto_resolved_count", "auto_resolved_ids"}` on success (plus `"deferred": true` for a deferral), or `{"error": "Request not found"}` when the request is unknown or already answered. Deferring a request marked `deferrable: false` returns an `error` and leaves it waiting. An unknown `decision` returns `{"error": "Invalid permission decision"}`, an unknown `remember` returns `{"error": "Invalid remember scope"}`, and `remember: "profile"` on a request whose session has no agent returns `{"error": "Remember scope unavailable", "remember_scopes": [...]}`; each leaves the request waiting so it can be answered again | `session_id`, `request_id`, `result` |
| `user_question_response_ack` | Reply to `user_question_response` | `session_id`, `request_id`, `success`, `reason` (`not_pending` when the question was already answered) |
| `queued_message_removal` | Reply to `remove_queued_message`, routed to the executing worker for mirrors. `withdrawn` removes the bubble and recovers its text; `already_delivered` retires it without recovering text and shows an Already sent notice. An unknown `client_message_id` is fenced against late admission for 5 minutes (bounded to 4096 recent cancellations per worker) and returns `withdrawn`. Legacy row-only absence may return `not_found`; recover the text with a warning to check history before resending. `unavailable` means the executor could not confirm cancellation: retain the bubble and allow retry. Legacy `outcome` is `cancelled` for `withdrawn`, otherwise equals `verdict` | `session_id`, `message_id`, `client_message_id`, `verdict`, `outcome`, optional `message` |
| `pending_permissions` | Reply to `get_pending_permissions` | `session_id`, `pending`, `deferred` |
| `pending_questions` | Reply to `get_pending_questions` | `session_id`, `questions` |
| `tabs_sync` | Another of your devices sent `tabs_update` | `tabs`, `activeTabId`, `source_device_id` |
| `permission_queue_update` | The permission queue changed. Three forms: deferred requests were put back in the queue (`requeued_ids`); a request was deferred (`resolved_ids` and `deferred_ids`, both holding its id); a remembered rule answered other waiting requests (`resolved_ids`) | `session_id`, `remaining_count`, plus `requeued_ids`, or `resolved_ids` and `deferred_ids`, or `resolved_ids` |
| `sync` | Multi-device update. With `event_type: "queue_updated"`, `data.queued_messages` is the session's current queue | `event_type`, `session_id`, `data` |
| `error` | Runtime turn failures, including progress-watchdog timeouts, carry the same `turn_id` as their recorded `turn.aborted` event; correlate by that id, not by message text. Request-validation errors and pre-admission refusals have no failed turn to name; older workers may also omit `turn_id`. A pre-admission refusal of `query` or `queue_message` with a valid `client_message_id` echoes that id, including access, agent, placement, attachments, forwarding and rate-limit refusals. Remove that optimistic echo, append its words to the existing composer draft, and show the reason; do not stop the already-running turn. One exception: `maybe_applied: true` means the request reached the worker that runs the chat but its answer was lost, so the message may still run; do not treat it as refused until its receipt or a withdrawal settles it. With no admission, receipt or refusal after 10 seconds, show Send unconfirmed and allow unsend/recovery, never auto-resend. A missing cancellation verdict times out after 10 seconds and re-enables retry | `message`, `session_id` (when the error concerns a session), `turn_id` (runtime turn failure), `client_message_id` (refused send), `maybe_applied` (the send may still run), `not_created` (`true` when a first message was refused and no session was made; without it one may exist) |
| `ping` | Keep-alive, every 30 seconds; answer with `pong` | `timestamp` (always null) |

Every server frame also carries `_seq`, a number that increases by one per frame on the connection. It is a delivery diagnostic: a gap means a frame was dropped or replaced by a newer one of the same kind. Recover state from the event feed and the pending lists, not from the socket.

Other devices watching the same session receive the same control frames. Content reaches every device through the session event feed.

### Message Types (Client → Server)

| Type | Description | Key Fields |
|------|-------------|------------|
| `query` | Start a new query (creates a session if `session_id` is omitted) | `prompt`, `session_id`, `profile`, `project`, optional `client_message_id`, optional `run_in_worktree` (new session only: the `id` of a worktree from `GET /api/v1/git/worktrees` to run in; refused when it is gone or belongs to another project) |
| `queue_message` | Queue a message to send after the current stream completes | `content`, `session_id`, `profile`, `project` |
| `remove_queued_message` | Request withdrawal of one queued message; keep it visible until `queued_message_removal` confirms withdrawal | `session_id`, `client_message_id` (preferred), or legacy `message_id` |
| `clear_queued_messages` | Remove every queued message for the session | `session_id` |
| `load_session` | Load/switch to a session and receive its history | `session_id` |
| `watch_session` | Follow a session without loading its history. The server answers with one `sync` `queue_updated` frame for it (see Message Queue below); send it again to retry when that frame says `queue_status: "unavailable"` | `session_id` |
| `close_session` | Stop following the current session; replies `session_closed` (with a null `session_id` when none was selected) | — |
| `stop` | Stop the current turn, its background work and queued messages. A queued message the agent has already read stays in the chat as read; the others are kept as not sent. A `turn_id` for a turn parked on background work stops that work; one for a turn that has ended and left nothing running replies `stop_result` | `session_id`, `turn_id` (optional) |
| `permission_response` | Approve, deny or defer a tool use | `request_id`, `session_id`, `decision`, `remember`, `pattern` |
| `get_pending_permissions` | List open and deferred permission requests for the current session | — |
| `requeue_deferred_permissions` | Send deferred permission requests again as new `permission_request` frames | `session_id` |
| `user_question_response` | Answer a `user_question` | `request_id`, `session_id`, `answers`, `dismissed`, `skipped` |
| `get_pending_questions` | List unanswered questions for the current session | — |
| `interrupt_for_query` | With a message id: "Send now", which has the running turn read that queued message at once. Without one: interrupt the running turn so a new `query` can follow. Replies `interrupt_confirmed` or `interrupt_failed` | `session_id`, `turn_id`, `message_id` or `client_message_id` |
| `tabs_update` | Share this device's open tabs with your other devices, which receive `tabs_sync`; no reply | `tabs_data` (`tabs`, `activeTabId`) |
| `pong` | Keep-alive response to a `ping` | — |

A `stop` records a durable boundary for the work already admitted. Delayed cleanup belongs to that Stop, not to a newer message or a resumed attempt of the same turn; cancelled wake text cannot become a fresh instruction. Automatic cleanup on another worker requires that worker to affirmatively advertise and enforce generation-scoped Stop. An old, unknown, unreadable or unreachable owner is left alone rather than risk stopping newer work; local Stop is unchanged. Missing legacy input attribution also prevents automatic cleanup. The response and durable `system` note (`stop_incomplete`, `incomplete: true`) say that work on the named worker may **still be running**: update that worker, or open it and stop the work there. Old queued user Stops without an enforceable boundary are reported incomplete, never retried through an unsafe legacy action. This is not a successful/all-stopped result and does not impose a global worker-version lockout.

Every client frame is a JSON object with a string `type`. A frame with an unknown `type` is answered with an `error` frame (`Unknown message type: ...`), and so is one whose `type` is missing or not a string (`Missing message type`). A frame that is not a JSON object (invalid JSON, an array, a string, a binary frame) gets `Invalid message: expected a JSON object`. The connection stays open, but the 11th frame on a connection that is not a JSON object closes it with code `1007`. A frame may be at most 10 MiB; a larger one closes the connection (code `1009`).

A connection may send 30 frames in any 10 seconds (`pong` does not count). A frame over the limit is not processed and is answered with `{"type": "error", "message": "Rate limited: too many messages. Please slow down."}`; the connection stays open.

An API key acts only on its own sessions, the ones it started. Every frame that names a session (`query` or `queue_message` with a `session_id`, `watch_session`, `stop`, `interrupt_for_query`, `permission_response`, `requeue_deferred_permissions`, `user_question_response`, `remove_queued_message`, `clear_queued_messages`) is refused with an `error` frame when the session belongs to the owner or another key, or is outside the key's project or agents. `interrupt_for_query` replies `interrupt_failed` instead. The refusal carries `session_id` and `message` (`Access denied to this session`; for the key's own session whose agent is no longer one of its agents, the message names that agent instead) and changes nothing; it is the WebSocket equivalent of the REST 403. A session id that does not exist gets the same refusal, and `load_session` answers another principal's session with `session_not_found`, as it does an unknown id, so neither reveals whether a session exists. The owner's connection is not limited this way.

A `query` on an existing session may omit `profile` (or send `null`) to use the session's stored agent, including when another device owns the session. An explicitly named agent that does not exist is refused before a turn is queued: the sending socket receives an `error` frame with `session_id` and `message: "Profile not found: <id>"`. It does not fall back to the session's agent.

For an API key with assigned agents, `query` and `queue_message` apply the same agent restriction as the REST endpoints. A `query` whose explicit or inherited `profile` is outside the key's agents is refused with an `error` frame and nothing runs. For a new session, an omitted `profile` selects the key's only assigned agent; a key with several must name one. On `queue_message` a named `profile` must be one of the key's agents; an omitted one keeps the session's agent, which must be one of them too.

### Permission Handling

When the agent wants to use a tool that requires approval:

```javascript
// Server sends permission request
// { type: "permission_request", session_id: "sess_abc123", tool_name: "Bash", tool_input: { command: "rm -rf /tmp/old" }, request_id: "req_123" }

// Client approves or denies via a "decision" of "allow" or "deny".
// "remember" optionally keeps the choice: "none", "session", or "profile" (the agent).
// Offer only the values listed in the request's remember_scopes
// (from get_pending_permissions).
// On an API key's connection "profile" is kept to the session, like "session".
// "pattern" optionally narrows a remembered rule.
ws.send(JSON.stringify({
  type: 'permission_response',
  session_id: 'sess_abc123',
  request_id: 'req_123',
  decision: 'allow',
  remember: 'none'
}));
```

`remember` sets how long the answer lasts. `"none"` (or leaving it out) answers this request only. `"session"` gives later calls of the tool in this session the same answer while the worker running the session holds it in memory: it ends when the session goes idle (the end of each `/query` background turn, or the session being unloaded) or the worker restarts. `"profile"` saves a permanent rule on the agent that applies in every session and syncs to every worker; the owner lists and removes these with the [saved approvals API](/docs/api-reference/agents#saved-approvals). Without a `pattern`, a remembered answer covers every call of the tool.

Each entry in `pending_permissions.pending` and `.deferred` carries `remember_scopes`, the `remember` values worth offering for that request: `["none", "session", "profile"]` for an ordinary request, `["none", "session"]` for a request whose session has no agent, and `["none"]` for one that can only be answered once (a safety check, a Switch model prompt, or a prompt relayed from a subagent on another worker). The live `permission_request` frame does not carry it, so a client that shows a new prompt should send `get_pending_permissions` and offer only a one-shot answer until the reply arrives. Treat a missing `remember_scopes` as `["none"]`. The list is advice for what to show, not a limit: the server still accepts a kept answer sent from another install, for a requeued prompt, or for a prompt whose card was released. Safety checks and relayed prompts are always answered once, whatever `remember` says.

An agent-wide (`"profile"`) rule applies to every session on that agent, so only the owner can create one. An API key that sends `remember: "profile"` gets a rule for its own session only, the same as `"session"`. A `decision` of `"defer"` sets the request aside without answering it; `remember` and `pattern` are ignored. A request marked `deferrable: false` cannot be deferred: the reply carries an `error` and the request stays open for an approve or deny. Deferred requests come back in `pending_permissions.deferred`, and `requeue_deferred_permissions` sends them again. The server confirms every answer with `permission_response_ack`.

`get_pending_permissions` and `get_pending_questions` act on the session selected by the last `load_session` or `watch_session` on this socket. Send them after reconnecting to restore prompts that are still open. With no session selected, each replies with empty lists and a null `session_id`.

`requeue_deferred_permissions` sends each deferred request again as a `permission_request`, then one `permission_queue_update` with the `requeued_ids` (empty when nothing was deferred) and the `remaining_count` of open requests.

### Provider Safety Checks

When the provider's safety check declines a request (Anthropic's refusal, an OpenAI or OpenRouter content filter), the turn pauses on a `permission_request` with `tool_name: "ModelGuardrail"`. Its `tool_input` names the `provider_label`, the `category`, the `requested_model`, the `suggested_model` to continue on and a plain `message`. Answer it with `decision: "allow"` to retry this turn on `suggested_model` (the next turn goes back to the chat's model), or `"deny"` to stop the turn. It is answered once (`remember_scopes` is `["none"]`), cannot be deferred, and no permission mode answers it, Bypass included. With nobody to answer (Away mode, an unattended run), the turn stops. Either way the session's event feed records a `guardrail_blocked` note. Before the prompt it records an `attempt_discarded` system note (no card): remove the assistant text, thinking and tool messages streamed since the last user message, tool result or turn start, since that declined output is not part of the reply. Voice exchanges and briefs (`turn_id` starting `voice-` or `brief-`) are not part of the declined call: ignore them when finding that point, and keep their messages. A provider that answers with another model than the one requested is shown in the `model_info` note's `served_model` and `rerouted` fields, and a `model_rerouted` note.

A Claude Code turn that asked for Fast mode, or had a request run fast, records a `fast_outcome` system note. `content` is the sentence to show. `outcome` is `fast`, `partial`, `standard` or `unknown`, from the speed each request reported (`fast_calls`, `standard_calls`, `unknown_calls`; a request that reported no speed counts as unknown). `requested` and `requested_at_end` are the Fast setting when the turn started and when it ended: Claude Code reads it once per turn, so a change during a turn applies from the next message, and `PUT /sessions/{id}/run-settings` answers `fast_applies: "next_message"` while that is so. `state` and `disabled_reason` are Claude Code's `fast_mode_state` and `fast_mode_disabled_reason`, verbatim. An ordinary turn with Fast off has no note.

A turn on OpenAI's Ultrafast tier records the same note. Its `outcome` can also be `ultrafast` (every request ran on Ultrafast), counted in `ultrafast_calls`. Each request counts by the `service_tier` its response reports (`ultrafast`, `priority` for Fast, `default` for standard); a response that names no tier, or one the app does not recognize, counts in `unknown_calls`, never as standard, and the note says the provider didn't report a recognized speed. `speed` and `speed_at_end` are the tier (`standard`, `fast` or `ultrafast`) when the turn started and ended, and a change applies from the next request. If OpenAI refuses Ultrafast for the account or model (an error naming the `service_tier` field, on a request that sent Ultrafast and streamed nothing), the request is sent again on Standard and the rest of the turn stays on Standard whatever is picked meanwhile, instead of failing; the refused request does not count against the turn's model-call limit. Rate limits, server errors and other client errors never cause this. The note is recorded whenever any request of the turn sent Ultrafast, whatever tier the turn started or ended on: `disabled_reason` is `ultrafast_unavailable` and the note says "Ultrafast isn't available for this account/model; ran on Standard." A turn on Fast in these lanes has no note.

For an OpenAI Responses test chat, the owner can put its session ID in the list preference `diagnostics.observe_service_tier`. From its next turn, each completed main request’s `turn.usage` record includes `service_tier_requested` (`none` if omitted) and `service_tier_reported` (`absent` if omitted). These fields contain only short, normalized tier identifiers or `unrecognized_format`, not the response body. The preference defaults to off. Remove the ID after testing; this stops new observations but does not erase earlier ones.

### Answering Questions

A `user_question` frame carries `questions`. Reply with `answers`, an object keyed by each question's `question` text. List questions the user skipped (by the same key) in `skipped`, or send `"dismissed": true` to close the prompt without answering.

```javascript
ws.send(JSON.stringify({
  type: 'user_question_response',
  session_id: 'sess_abc123',
  request_id: 'req_456',
  answers: { 'Which database?': 'PostgreSQL' }
}));
```

An accepted human answer to a nonblocking AskUser card starts a fresh peer-chain
budget, just like a new user message. This also applies when the answer joins a
running turn or resumes a parked turn. The existing hop, action and new-session
limits still apply to that new chain. Replaying an already accepted answer does
not reset it again. Away-mode automatic answers and background/peer wakes retain
their existing budget; dismissing a card without answering grants no new budget.

### Message Queue

A `query` sent while a turn is running is queued and answered with `query_queued`. `queue_message` adds to the same queue explicitly. After every change the server sends the whole queue:

```json
{
  "type": "sync",
  "event_type": "queue_updated",
  "session_id": "sess_abc123",
  "data": {
    "queued_messages": [
      { "id": "turn_789", "session_id": "sess_abc123", "content": "Also update the tests", "profile_id": "your-agent-id", "project_id": "my-project", "position": 0, "created_at": "2025-01-15T10:36:00Z", "client_message_id": "client-0123456789abcdef0123456789abcdef", "command_id": "client-0123456789abcdef0123456789abcdef" }
    ]
  }
}
```

The frame that answers `watch_session` (sent when a client opens a session or reconnects) also says whether the queue could be read, and from where:

```json
{
  "type": "sync",
  "event_type": "queue_updated",
  "session_id": "sess_abc123",
  "data": {
    "queue_status": "available",
    "queue_owner_device_id": "remote-owner-id",
    "queued_messages": [],
    "pending_peer_messages": []
  }
}
```

- `queue_status: "available"` — the arrays are the queue as the device that runs the session holds it. For a session that runs on another device, the queue is read from that device, so a message sent from here stays visible after switching chats and back. `queue_owner_device_id` names that device, or is `null` when the session runs here.
- `queue_status: "unavailable"` — the queue could not be read (the owning device is offline, the read failed, or the session is moving between devices). **Both arrays are omitted.** This is not an empty queue: keep the messages you already show, mark them as unconfirmed, and send `watch_session` again to retry. The web and mobile apps keep each chat's pending messages when you switch away, show them again at once when you come back, and retry with backoff (2, 4, 8, 16, then every 30 seconds) while the chat is open.
- Queue frames sent after a change (a send, a removal) have no `queue_status`; treat them as available.

Optional `command_id` and `client_message_id` on a row carry the `client_message_id` its `query` was sent with. Match rows by that identity, not by text: two queued messages can have the same words. A message leaves the queue when it is delivered (its `message.user` in the event feed carries the same `command_id`) or withdrawn. An `unavailable` frame says nothing either way.

Generate a fresh `client_message_id` (`client-` plus 32 lowercase hexadecimal random digits) for each `query`. It is stored as the turn command id, echoed in queue rows and cancellation replies, and carried through engine steering and delivery receipts. Cancel using the same identity and `session_id`, even before a queue acknowledgement arrives; no expiring local-id map or text matching is needed. Legacy callers may still name `message_id`. Keep the chip in a cancelling state until `verdict: "withdrawn"`, then remove it and restore its draft. If delivery wins, `verdict: "already_delivered"` leaves the chip marked sent and shows the warning; it must not restore the draft. A missing/error reply is not proof of withdrawal. `clear_queued_messages` requests removal of all queued messages. There is no guaranteed undo interval. Cancellation transactions survive switching chats within the tab: a late withdrawal verdict restores text only when its own chat is open again. Every withdrawal of an owner's message, held or queued, and whoever removed it (×, `clear_queued_messages`, Stop, the worker), writes a content-free `queued_message.withdrawn` receipt with its `command_id` to the session event log. Every page watching the chat sees it in its feed, live or after reconnecting, so a page that sent the message learns it will never run even when another tab or device withdrew it. Retrying either identity still reports withdrawal after the row is gone. A message missing from the queue is not evidence of withdrawal or delivery: delivery removes the row too.

A `query` queued behind a running turn is also offered to that turn, which reads it at its next step instead of waiting for the turn to end: a tool that is already running finishes (when several run at once, all of them), and the agent reads the message before it starts anything else. Tool calls the agent had already lined up are not run; their results say so, and the agent makes them again if they are still wanted. To have the message read at once, send `interrupt_for_query` with its `client_message_id` (or the queue row's `message_id`): the running tool or reply is cut short and the same turn goes on with the message and any queued before it. `turn_continues: true` in the reply says so. A message that turn cannot take, or an agent backend or device that cannot do this, gets the plain interrupt instead: the turn ends and the queue runs. A message that already left the queue stops nothing. The message stays in the queue until the turn reads it, and removing it before then takes it back. A message the running turn cannot take (one for a different agent, model, effort, permission mode or set of `workspace_project_ids`, or any message on an agent backend that cannot accept messages mid-turn) runs as its own turn after the current one. For a session that runs on another device, the message is forwarded without `workspace_project_ids` and always keeps the session's own workspace folders, so the device you type on cannot add or remove folders.

### Connection Lifecycle

1. **Connect** — open the socket with a `token` query param or session cookie
2. **Authenticate** — session cookie or API key validated on connection
3. **Select a session** — send `query` (with or without a `session_id`) or `load_session`
4. **Receive content** — assistant text, thinking and tool output stream over `GET /api/v1/sessions/{session_id}/events`. The socket carries control frames: `tool_use`/`tool_result`, `permission_request`, `user_question`, then `done`, `interrupted` or `error`
5. **Handle permissions** — approve/deny tool use as needed
6. **Reconnect** — send `load_session` to receive a fresh `history`, and reopen the event feed from the last `seq` you saw

## Sync WebSockets

Two additional endpoints power multi-device synchronization:

- **WS /api/v1/ws/sessions/{session_id}** — per-session sync stream for a single session.
- **WS /api/v1/ws/global** — global sync stream for user-level events across sessions.

## Connection Parameters

| Parameter | Description |
|-----------|-------------|
| `token` | Query parameter — API key (e.g. `?token=aih_your_key`) or owner token. Optional with cookie auth on `/ws/chat` and `/ws/global`; required on `/ws/sessions/{session_id}` |
| `device_id` | Query parameter — unique device identifier for multi-device sync. Optional on `/ws/chat`; required on `/ws/sessions/{session_id}` and `/ws/global` |
| `session_id` | Path parameter on `/ws/sessions/{session_id}` (not on `/ws/chat` or `/ws/global`) |

Authentication is performed via:
- Session cookie (for the owner's web UI)
- API key or owner token in the query string: `?token=aih_your_key`

A disabled API key fails authentication (`4001`). An open socket's key is checked again every 30 seconds whether or not the client sends anything (on `/ws/chat` also before every frame is acted on), so a key that is disabled, deleted or rotated while connected loses its sockets with `4001`: at once when the change is made through the API users routes, otherwise within about 30 seconds. Paired devices (the Android app, the mobile shell) are watched the same way: unpairing a device (`DELETE /api/v1/pairing/clients/{client_id}` or `DELETE /api/v1/mobile/devices/{device_id}`) closes every socket it holds with `4001` at once, and so does the device logging out (`POST /api/v1/auth/logout`); a device revoked another way or one whose session token is replaced loses them within about 30 seconds. This covers every socket kind: `/ws/chat`, `/ws/sessions/{session_id}`, `/ws/global`, the browser panel socket, the voice audio socket and streaming (realtime) transcription; the voice and transcription sockets also drop their provider connection. A check that cannot complete (a database or account-service outage) is retried and never closes a live socket.

## Error Handling

WebSocket close codes:
- `1000` — Normal closure
- `1007` — Too many frames that were not JSON objects (`/ws/chat`)
- `1009` — Frame larger than 10 MiB
- `1013` — Authorization temporarily unavailable; retry later
- `4001` — Authentication failed, the API key was disabled, deleted or rotated while connected, or the paired device was unpaired, logged out or had its session token replaced
- `4003` — Access denied (`/ws/sessions/{session_id}`): for an API key, the session is not one it started, or it belongs to another project or agent; for a paired device, the chat is one it may not read (the same account rule as the chat's transcript and images)
- `4004` — Session not found
