<!--
title: Model Providers
description: Provider rows (OpenAI, ChatGPT, xAI, Grok, OpenRouter, custom), model catalog fetch, ChatGPT and Grok sign-in, Google Antigravity, banked rate-limit resets, usage tracking keys, and the model registry
order: 13
-->

# Model Providers API

Endpoints for the model providers stored as provider rows (OpenAI, ChatGPT, xAI, Grok, OpenRouter and custom endpoints), and for the model registry that lists every selectable model. Claude is set up through its own endpoints: see [claude-auth](/docs/api-reference/miscellaneous#get-apiv1settingsclaude-auth) and [Authentication](/docs/api-reference/authentication).

Every endpoint on this page except `GET /api/v1/models` and `POST /api/v1/model-providers/refresh-capabilities` needs owner access. API-user keys (`aih_...`) get `403`. The examples send an owner token from `POST /api/v1/owner/login` (see [Owner password](/docs/api-reference/authentication#owner-password)).

## Providers

### The provider object

Every endpoint that returns a provider returns this shape. Stored secrets are never returned: `auth_token_set` and `auth_token_masked` show whether an API key is stored (the mask is the key's first 7 and last 4 characters, or `""` for a key under 22 characters), and `codex_access_token_set` / `codex_refresh_token_set` show whether a ChatGPT or Grok sign-in is stored.

```json
{
  "id": "5f0c2a7e-1b3d-4c8e-9a61-2d4f7b9e0c11",
  "name": "OpenRouter",
  "provider_type": "openrouter",
  "base_url": "https://openrouter.ai/api",
  "api_dialect": null,
  "auth_token_set": true,
  "auth_token_masked": "sk-or-v...9f2c",
  "models": [{ "id": "openai/gpt-5.6", "label": "GPT-5.6", "context_window": 400000 }],
  "default_model": "openai/gpt-5.6",
  "small_fast_model": null,
  "extra_env": {},
  "context_window": null,
  "max_output_tokens": null,
  "enabled": true,
  "slot": "openrouter:key",
  "auth_mode": null,
  "codex_account_id": null,
  "needs_reauth": false,
  "codex_access_token_set": false,
  "codex_refresh_token_set": false,
  "account_email": null,
  "account_plan": null,
  "workers_requiring_update": [],
  "created_at": "2026-09-01T10:00:00+00:00",
  "updated_at": "2026-09-01T10:00:00+00:00"
}
```

`auth_mode` can be set to `plan_key` for Kimi, MiniMax and OpenCode (omit or use `null` for their pay-as-you-go API keys). For other providers it is managed by their existing sign-in flow. It becomes `chatgpt` after a [ChatGPT sign-in](#post-apiv1model-providersprovider_idcodexdevicestart) and `grok` after a [Grok sign-in](#post-apiv1model-providersprovider_idxaidevicestart). `needs_reauth` is `true` when a stored sign-in has stopped working and must be done again. `account_email` and `account_plan` are the email and plan id (such as `plus` or `pro`) read from a stored ChatGPT sign-in, for display; each is `null` when the sign-in does not carry it, and the token itself is never returned.

### Saved accounts and active slots

Save any number of accounts, including multiple ChatGPT or SuperGrok sign-ins.
`slot` is read-only: `openai:key`, `openai:subscription`, `grok:key`,
`grok:subscription`, `openrouter:key`, `kimi:subscription`, `kimi:key`,
`minimax:subscription`, `minimax:key`, `opencode:subscription`, `opencode:key`,
or `null` for an independent custom gateway.
Subscription `auth_mode` wins over `provider_type` (including a `custom` row with
`auth_mode: "chatgpt"`). API keys and subscriptions occupy separate slots.

At most one account is enabled per slot; a slot may also be entirely off.
Creating with `enabled: true`, PATCHing `enabled: true`, toggling on, activating,
or completing a device sign-in selects that account and disables its siblings
in the same transaction. Turning an account off does not activate another one.
An idempotent activate call is preferable to toggle for an account switch.
Re-fetch the provider list after switching: the response contains only the
selected row, not the siblings whose `enabled` changed. No secret is returned.

Existing `prov:<row_id>:<model>` chat, automation and subagent pins follow an
enabled sibling in the same slot when their saved account is disabled, keeping
the same model ID. Model availability and credential checks still apply to the
active account. No fallback crosses slots or independent gateways. Deleted pins
keep the missing-provider error; their slot is not guessed. Usage records retain
the account captured for the turn, even if the owner switches before settlement.

Selections sync as shared `model_provider_slot:<slot>` settings, using the
network's last-writer-wins ordering on one selection record per slot. Provider
row `enabled` flags are reconciled to that selection after row or setting sync,
including snapshots and out-of-order account arrival. Older peers that only send
row flags cannot override an existing shared selection; upgrade them to switch
accounts across workers. Credentials remain encrypted in transit. On upgrade,
v93 keeps the earliest-created enabled row per slot (ID breaks creation-time
ties), disables duplicates without deleting them, and preserves existing off
selections on subsequent startups.

### Native Kimi, MiniMax and OpenCode keys

These text providers run on Fluid's native agent loop through Anthropic Messages;
no vendor CLI or OAuth login is used. `GET /api/v1/model-providers/native-options`
(owner only) returns `{ "providers": [...] }` with seven enrollment choices, including on a
fresh install: six for these providers and one for [Google Gemini](#native-google-gemini-key),
which differs as described there. Each choice has `provider_type`, plain `display_name`, `auth_mode`,
`credential_kind` (`subscription` or `api_key`), `credential_label`, `slot`, `base_url`,
`api_dialect: "anthropic"`, `key_page_url`, `key_prefixes`, and
`usage_meter_available`. An empty `key_prefixes` means no documented prefix
hint, not an invalid key. Prefixes are not used as credential validation.
`usage_meter_available` is `true` only where the vendor documents a usage
endpoint the saved key can read: the Kimi API balance (`kimi:key`) and the
MiniMax M Plan remaining quota (`minimax:subscription`). The other four have
no meter. On the default endpoint each gets a usage popover section with one
line saying so ("No quota meter for this key" for the plans, "No balance meter
for this key" for the pay-as-you-go keys) and a Dashboard link to the
vendor's own page: Kimi Code on
[My Quota](https://www.kimi.com/membership/subscription?tab=quota), the
MiniMax API on [Balance](https://platform.minimax.io/user-center/payment/balance),
and OpenCode Console and OpenCode Go on the
[OpenCode console](https://opencode.ai/console). The built-in Claude API row
(the saved Anthropic key) gets the same kind of section, kind `claude_api`:
"Credit balance is shown only in the Claude Console", linking to Console
[Billing](https://platform.claude.com/settings/billing).

| Provider type / display | Plan label / slot | API label / slot |
| --- | --- | --- |
| `kimi` / Kimi | Kimi Code membership / `kimi:subscription` | Kimi API (pay as you go) / `kimi:key` |
| `minimax` / MiniMax | MiniMax M Plan / `minimax:subscription` | MiniMax API (pay as you go) / `minimax:key` |
| `opencode` / OpenCode | OpenCode Go / `opencode:subscription` | OpenCode Console (pay as you go) / `opencode:key` |
| `google` / Google Gemini | none | Google AI Studio API key / `google:key` |

Create through `POST /api/v1/model-providers`, for example:

```json
{"name":"My Kimi plan","provider_type":"kimi","auth_mode":"plan_key","auth_token":"<private key>","enabled":true}
```

Use the other provider types from the table for MiniMax and OpenCode. For a cash
API key omit `auth_mode` (or send `null`); `api_key` is accepted as an input alias
and stored as `null`, preserving the existing API-key row shape. The server fills
`base_url`, `api_dialect`, and preset `models` when omitted. An explicit `base_url`
is an override, such as the Kimi China endpoint. Endpoint roots are:

| Provider | Plan root | Pay-as-you-go root |
| --- | --- | --- |
| Kimi | `https://api.kimi.ai/coding` | `https://api.moonshot.ai/anthropic` |
| MiniMax | `https://api.minimax.io/anthropic` | `https://api.minimax.io/anthropic` |
| OpenCode | `https://opencode.ai/inference/go/anthropic` | `https://opencode.ai/inference/anthropic` |

Messages append `/v1/messages`. Each request identifies as `ai-shuffle/<version>`;
OpenCode's conversation header stays stable across turns, checkpoints and learner
calls. No client impersonation is used. Claude server tools, beta features and
explicit cache markers are disabled for these providers; translated OpenCode
models do not inherit Claude aliases, context windows, prices or effort defaults.

The response is the normal saved provider object plus `native_provider` (the same
enrollment metadata). `auth_token_set: true` indicates a saved key and
`auth_token_masked: "********"` is its only public key representation, including
short keys. There is no raw-key readback. List saved accounts with `GET
/api/v1/model-providers`; a fresh install returns `{ "providers": [] }`. Any number
may be saved. Select one with `POST /{id}/activate`, or `PATCH /{id}` with
`{"enabled":true}` (paths relative to `/api/v1/model-providers`). The existing
slot rule allows one plan **and** one cash API key active together. Use PATCH with
`auth_token` to replace a key; blank leaves it unchanged. Provider and credential
kind are immutable on these rows: create another row to change them.

Saving or replacing a key makes a tiny authenticated Messages request (which can
consume quota). Only `401` or an `authentication_error` rejects it with a clear
`400`, without saving the replacement. A `403`/permission error (for example a
model outside the plan tier), redirects, outages and other indeterminate failures
do not prevent saving. Authenticated requests never follow redirects. Explicit
`POST /{id}/check-key` returns `{"status":"valid"}` only after successful inference,
or `{"status":"unavailable"}` when verification is indeterminate. A public model
list is never proof that an OpenCode key works. `POST /{id}/fetch-models` returns
the normal catalog response; Kimi Code has no documented models endpoint, so its
preset stands. MiniMax refresh excludes older models unsupported by its current
Messages API. OpenCode cash catalogs exclude IDs ending in `-free`.

Usage is attributed as `billing: "subscription"` for plan keys and `api` for cash
keys. Plans do not generate dollar estimates. Cash prices stay unknown unless a
documented provider-specific price exists. Kimi API keys (balance) and MiniMax
M Plan keys (remaining quota) have usage meters, refreshed in the background like
the other providers in [Usage Limits](/docs/api-reference/miscellaneous#usage-limits).
Kimi Code, MiniMax API, OpenCode Go and OpenCode Console keys are never polled;
the usage popover shows them a section with the no-meter line and the
vendor's dashboard link described above. OpenCode Console turns still record
their per-turn cost from responses. These accounts can
be selected for automations without warnings. Plan rows participate in interactive
defaults and unbound background selection just like ChatGPT and SuperGrok
subscriptions, and a bound session may use its own helpers on that plan. Like
those subscriptions, plan rows are excluded from silent cross-account failover.

Key pages are returned by the metadata endpoint: Kimi Code
`https://www.kimi.com/code/console`, Kimi API
`https://platform.kimi.ai/console/api-keys`, MiniMax plan
`https://platform.minimax.io/console/plan`, MiniMax API
`https://platform.minimax.io/user-center/basic-information/interface-key`, and
OpenCode `https://opencode.ai/console`. The MiniMax plan prefix hint is `sk-cp-`.

Creating a native account (or trying to convert another provider into one)
returns `409` naming the workers to update when any current network member does
not advertise native Messages support in its latest signed presence. Offline
members are still checked; missing or unsupported signed capabilities require
an update. Contact metadata alone is not proof of support. No network, or a
network containing only this worker, is allowed. If the worker check itself
fails, the request returns `503` and nothing is created; retry it. Existing
native accounts may
still be edited, activated
or deleted; provider and credential kind remain immutable.

This creation-time check does not protect against an older-build worker joining
after an account already exists: upgrade every worker before joining. Sync
preserves encrypted keys and accepts legacy rows missing optional metadata.
New workers skip unsupported future rows in registry/capability enumeration and
fail closed on execution instead of guessing Claude from a model ID.

### Native Google Gemini key

A `google` row holds one Google AI Studio API key and runs on Fluid's native agent
loop through Google's Interactions API (`POST /v1beta/interactions` with
`store: false`). It is not the `gemini_api_key` setting, which only feeds the
image and video tools. `native-options` adds a seventh choice:
`provider_type: "google"`, `display_name: "Google Gemini"`, `auth_mode: null`,
`credential_kind: "api_key"`, `credential_label: "Google AI Studio API key"`,
`slot: "google:key"`, `api_dialect: null` and `key_page_url`
`https://aistudio.google.com/apikey`.

```json
{"name":"My Gemini key","provider_type":"google","auth_token":"<private key>","enabled":true}
```

The server fills `base_url` (`https://generativelanguage.googleapis.com`) and the
preset models when omitted: `gemini-4-carbon`, `gemini-4-argon`,
`gemini-3.8-flash`, `gemini-3.6-flash`, `gemini-3.5-flash-lite` and
`gemini-3.1-flash-lite`, each with a 1,048,576-token context window. `auth_mode`
must be omitted, `null` or `api_key`, and `api_dialect` must be omitted.

Saving or replacing a key lists one model (`GET /v1beta/models?pageSize=1`), which
spends no tokens. Only `401`, `403` or a `400` `API_KEY_INVALID` rejects it; outages
and rate limits do not prevent saving. `POST /{id}/check-key` uses the same request:
`{"status": "valid"}`, `{"status": "unavailable"}` when Google could not be reached, or
`400` when Google rejected the key. The worker records the verdict locally
(`credential_status`: `ok` after an accepted check on save, check-key or model fetch,
`rejected` after a rejection, unset when the key was never checked or when the check on
saving could not finish; a later check that cannot finish keeps the earlier verdict). A rejected row stops counting as ready until a check passes or the key or
endpoint changes; a verdict about a key replaced while the check ran is dropped.
`POST /{id}/fetch-models` pages through Google's model list and keeps `gemini-*`
text models (image, audio, TTS, Live and embedding models are left out).
Requests never follow redirects and send the key in the `x-goog-api-key` header,
never in the URL.

Effort maps to Gemini's `thinking_level` per model: Gemini 4 and 3.8 Flash take
low, medium or high; 3.6 Flash, 3.5 Flash-Lite and 3.1 Flash-Lite also take
minimal. Usage is attributed as `billing: "api"`, with thinking counted as output
and implicit cache hits as cache reads. Costs use Google's published Standard-tier
prices (including the dated Gemini 4 and 3.8/3.6 Flash price changes); a model
without a published price has no dollar estimate. Google documents no rate-limit
response headers, so there is no allowance meter.

Creating a `google` row returns `409` naming the workers to update when any current
network member does not advertise Gemini support in its latest signed presence,
with the same rules as the native Messages providers above. Provider type is
immutable: a row cannot be converted into or out of `google`.

### Per-model local sampling and reasoning (backend/API)

For a `custom` provider with `api_dialect: "openai"`, model entries may include
`local_settings`. Set these only for a server and chat template whose documented
API supports them; server capabilities are not guessed from the URL or model name.
The settings apply to new connections and model hot-swaps; reconnect an already
connected session after editing its provider configuration.

```json
{
  "id": "my-local-model",
  "label": "Local model",
  "local_settings": {
    "server": "llama_cpp",
    "sampling": {"temperature": 0.6, "top_p": 0.95, "top_k": 20, "min_p": 0.0, "repeat_penalty": 1.1},
    "reasoning": true
  }
}
```

Use these entries in `models` on POST or PATCH. PATCH replaces the whole model
list: preserve other entries and their metadata. GET returns the stored settings.
Omit `local_settings`, set it to `null`, or replace the entry without it to clear
all overrides. New or changed local settings with unknown keys or invalid values
return `400`, as do local settings on another provider type/dialect. PATCH preserves
unchanged settings for the same model ID, even if a newer worker synced values this
worker does not recognize; renaming, toggling, and editing other models remain
possible. New IDs and changed settings are always validated. Changing the provider
type or dialect revalidates all remaining settings; clear incompatible settings first.

- `server` (required): `llama_cpp` or `vllm` (explicit protocol declaration, not detection).
- `sampling` (optional object): `temperature` in [0, 2], `top_p` and `min_p` in
  [0, 1], integer `top_k` >= 0 (0 disables top-k), `repeat_penalty` > 0. Only finite
  numbers are accepted; booleans are not numbers. All fields are optional.
- `reasoning` (optional boolean): sends `chat_template_kwargs.enable_thinking`.
  Use only with a compatible reasoning template (for example Qwen3). It is
  independent of effort: `reasoning.effort` is still sent only when the model's
  `reasoning_capabilities` allows it. Most local templates support a switch,
  not effort levels; declare `effort_levels: []` for those models.
- `preset` (optional): explicit vendor recommendations, `qwen3-thinking`
  (temperature 0.6, top_p 0.95) or `qwen3-non-thinking` (0.7, 0.8). Both set top_k
  20 and min_p 0 and select the corresponding reasoning switch. Explicit
  `sampling` fields and `reasoning` override preset values. Source:
  [Qwen3-8B best practices](https://huggingface.co/Qwen/Qwen3-8B#best-practices).
  Presets are opt-in, not inferred for quantizations, derivatives or future models.

Without an explicit preset, omitted settings keep server defaults. Existing
providers/sessions receive no new tuning defaults. llama.cpp receives sampling
fields as named above; vLLM receives `repetition_penalty` instead of
`repeat_penalty`, and `top_k: -1` instead of 0. Other local-server protocols are
not declared supported by this contract. No new UI controls are included.

#### Offline request comparison

With test dependencies installed, run from the repository root:

```bash
PYTHONPATH=fluid python -m scripts.effort_wire_snapshot --output /tmp/effort-before.json
# Repeat after a change with --output /tmp/effort-after.json
# Then compare:
diff -u /tmp/effort-before.json /tmp/effort-after.json
```

This deterministic harness drives stored session settings and turn overrides
through the real adapter/request builders, captures HTTP at a fake transport,
and records CLI effort flags without starting Claude. It makes no paid calls.
It records request parameters, **not** task quality, tokens or latency. A matching
snapshot is not evidence that a tuning change improves outcomes. Do not change
production defaults without an approved outcome benchmark; the separate
`scripts/effort_benchmark.py` is a live, opt-in outcome experiment, never run by
this snapshot harness or CI.

### GET /api/v1/model-providers

List all providers, enabled or not.

**Auth:** Owner only

```bash
curl http://localhost:8000/api/v1/model-providers \
  -H "Authorization: Bearer $OWNER_TOKEN"
```

**Response:** `{"providers": [ ...provider objects... ]}`

`workers_requiring_update` lists, per provider, the workers on your network that cannot run it yet: Kimi, MiniMax, OpenCode, Google Gemini and Antigravity rows need a worker that reports support for them, and a worker that reports nothing counts as not supporting them. It is `[]` for every other provider, and is filled in only by this list endpoint. Moving, starting or handing off a chat, sending a message or assigning an automation that uses such a provider to one of those workers is refused with `409` (or an error message) naming the worker.

### POST /api/v1/model-providers

Create a provider. Returns the new provider object (`200`).

**Auth:** Owner only

**JSON body:**

| Field | Type | Required | Notes |
|-------|------|----------|-------|
| `name` | string | Yes | Display name |
| `provider_type` | string | Yes | One of `openrouter`, `custom`, `openai`, `chatgpt`, `xai`, `grok`, `kimi`, `minimax`, `opencode`. Anything else is `400`. |
| `base_url` | string | Except native vendors | Must not be blank for existing providers (`400`). Native vendors use the server default when omitted. For `openrouter`, a trailing `/v1` is removed. |
| `auth_mode` | string or null | No | Native vendors only: `plan_key` for subscription keys, omitted/null for pay-as-you-go. |
| `api_dialect` | string | No | `anthropic` or `openai` (anything else is `400`): the wire format a `custom` endpoint speaks |
| `auth_token` | string | No | API key. Stored encrypted and never returned. Blank means no key. |
| `models` | array | No | Objects with string `id` and `label` (`400` otherwise). Audio, voice, image and video models are dropped on save. |
| `default_model` | string | No | |
| `small_fast_model` | string | No | |
| `extra_env` | object | No | String-to-string map (`400` otherwise) |
| `context_window` | integer | No | |
| `max_output_tokens` | integer | No | |
| `enabled` | boolean | No | Default `true` |

```bash
curl -X POST http://localhost:8000/api/v1/model-providers \
  -H "Authorization: Bearer $OWNER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "OpenRouter",
    "provider_type": "openrouter",
    "base_url": "https://openrouter.ai/api",
    "auth_token": "sk-or-v1-your-key",
    "models": [{"id": "openai/gpt-5.6", "label": "GPT-5.6"}],
    "default_model": "openai/gpt-5.6"
  }'
```

A `400` is also returned when credential storage is unavailable and an `auth_token` was sent.

### PATCH /api/v1/model-providers/{provider_id}

Update a provider. Takes the same fields as create, all optional, with the same validation. Only the fields you send change. Returns the updated provider object.

**Auth:** Owner only

- Omitting `auth_token` or sending it blank keeps the stored key. Replacing the key or changing the endpoint invalidates its shared discovery snapshot; setup always checks the current key live, never from a cached catalog.
- Sending `context_window` or `max_output_tokens` as `null` clears it; omitting it leaves it unchanged.
- `models` replaces the whole list. Send `expected_revision` from the provider response to guard a curation save. A stale revision returns `409` without changing the provider; reload its current selection before editing again.

```bash
curl -X PATCH http://localhost:8000/api/v1/model-providers/5f0c2a7e-1b3d-4c8e-9a61-2d4f7b9e0c11 \
  -H "Authorization: Bearer $OWNER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"default_model": "openai/gpt-5.6", "context_window": null}'
```

Returns `404` if the provider does not exist.

### DELETE /api/v1/model-providers/{provider_id}

Delete a provider. A stored ChatGPT sign-in is revoked first when possible; a failed revoke does not block the delete. The shared discovery snapshot for the provider is removed too.

**Auth:** Owner only

```bash
curl -X DELETE http://localhost:8000/api/v1/model-providers/5f0c2a7e-1b3d-4c8e-9a61-2d4f7b9e0c11 \
  -H "Authorization: Bearer $OWNER_TOKEN"
```

**Response:** `{"success": true}`. Returns `404` if the provider does not exist.

### POST /api/v1/model-providers/{provider_id}/activate

Select this saved account. No body. Returns the provider object (`200`) with
`enabled: true` and its `slot`. Any enabled sibling in that slot is disabled
atomically; custom gateways are enabled independently. Calling it again keeps
the same account active. It does not sign in, refresh models, or verify a key.

**Auth:** Owner only (`401` without owner access; API-user keys get `403`).
Returns `404` with `{"detail":"Model provider not found"}` for an unknown ID.
The existing create/PATCH and device enrollment validation errors are unchanged.

### POST /api/v1/model-providers/{provider_id}/toggle

Flip `enabled`. No body. Returns the updated provider object. Turning on disables other accounts in the same slot atomically. Turning off leaves that slot off. Disabling invalidates readings but keeps billing access for re-enabling.

**Auth:** Owner only

```bash
curl -X POST http://localhost:8000/api/v1/model-providers/5f0c2a7e-1b3d-4c8e-9a61-2d4f7b9e0c11/toggle \
  -H "Authorization: Bearer $OWNER_TOKEN"
```

Returns `404` if the provider does not exist.

### Timeouts and provider errors

Sessions on these providers call the provider directly. These settings bound those calls; set them as environment variables or in `.env` and restart. They apply to every such session the app starts.

| Setting | Default | Meaning |
|---------|---------|---------|
| `PROVIDER_READ_TIMEOUT` | `600` | Longest silence, in seconds, between two reads of a model response. For OpenAI (Responses), also the longest the provider may send only keep-alive heartbeats after answering and before its first event; the turn then ends as a reply cut off mid-stream. Once the first event has arrived, heartbeats keep the call open (a long reasoning step can send nothing else for minutes) and only `PROVIDER_STREAM_DEADLINE` limits it, so with that set to `0` nothing does. `0` keeps the default |
| `PROVIDER_STREAM_DEADLINE` | `900` | Wall-clock limit, in seconds, for one whole model call; `0` disables it |
| `PROVIDER_FIRST_BYTE_TIMEOUT` | `60` | Seconds to wait for a call's first byte (the response headers and the first event), on every provider these sessions call: Anthropic, OpenRouter, OpenAI (Responses) and `custom` rows in either `api_dialect`. The call is retried only when not even the response headers arrived; once the provider has answered, the turn ends as a reply cut off mid-stream instead of sending the request again. `0` disables it |
| `PROVIDER_FIRST_BYTE_TIMEOUT_LOCAL` | `0` | The same wait for a provider whose `base_url` is a server on this computer or the local network (a loopback, private or link-local address, `localhost`, a `.local` name or `host.docker.internal`), such as Ollama or vLLM. A local server can hold its headers while it loads a model, so `0` (the default) disables it; set it to bound local servers too |

A provider error carries the HTTP status and the provider's own short message (`provider returned HTTP 429: ...`), and a `429` shows the rate-limited notice. When the provider's `Retry-After` asks for longer than 30 seconds, the request is not retried: the error keeps the provider's own message, the rate-limited notice says how long to wait and until when, turns nobody typed (wake-ups, automations) wait until it ends, and a Task worker is re-dispatched only after that wait (or not at all, with the time to try again, when the wait is longer than the re-dispatch backoff cap). Only a refusal the provider marks as a spent usage or subscription allowance shows the usage-limit banner, offers Resume once and resumes automatically after the reset (never before that wait ends); an ordinary `429` gets the rate-limited notice alone, whatever its message says. Billing errors that providers send as `429` (for example `insufficient_quota`) are reported as `402` and are not retried. A reply cut off mid-stream keeps its partial text, marked interrupted; [Resume](/docs/api-reference/sessions#post-apiv1sessionssession_idresume) re-sends the turn. When no tool call finished before the error, it starts again from the user's message and the partial reply stays on a side branch; when one did, the partial reply and its tool calls stay on the re-sent path, and the model reads them and the calls' error results before it continues.

## Model catalog

### GET /api/v1/model-providers/{provider_id}/model-catalog

**Auth:** Owner only

Read the last successful discovery snapshot without contacting upstream, or `null` if none matches the current credential and endpoint (`404` if the provider does not exist). The snapshot contains `source`, `models`, `hidden`, `recommended`, `binding`, `fetched_at` (UTC), `fetched_by_device` and `fetched_by_name`. It is separate from the curated `models` selection.

`binding` is an opaque, domain-separated HMAC of the provider type, endpoint, dialect/auth mode and decrypted credential identity. Paired workers derive its secret from their network key; unpaired workers use a local-only secret and skip sharing. It is not a public hash that can verify guesses of a weak gateway token. No credential or endpoint is stored in the snapshot. Provider responses expose the current fingerprint as `catalog_binding`, and live discovery includes `binding` even when sharing is skipped. Different ciphertexts for the same key do not change it. Subscription account IDs also keep it stable across routine token renewals; a legacy sign-in without an account ID conservatively binds to the access token of the request that actually succeeded, including a successful retry after token renewal. Legacy snapshots without a binding are ignored.

Saving re-checks the binding used for the upstream request, and reading re-checks it against the current provider. An in-flight old-key refresh or a delayed sync record therefore cannot make an old-key catalog usable after a credential change. The panel hides mismatched results, including oversized catalogs that were never shared. When catalog sync arrives before the matching provider row, its candidate remains hidden until the provider binding catches up; ordinary echoes of the same proven binding keep the full local metadata.

Settings > Providers shows this shared snapshot and its **Last refreshed** time and worker. Refreshing on one worker publishes it to the others through settings sync; open Models tabs update without a page reload and newly discovered models stay unchecked. Concurrent selection edits are reconciled from the current provider revision.

### POST /api/v1/model-providers/{provider_id}/fetch-models

Fetch the provider's live model list from upstream so you can pick which ones to offer. Send the models you want back through [PATCH](#patch-apiv1model-providersprovider_id) as `models`; refresh never adds or removes curated models. Known per-model context windows are included in the result and missing windows on already-curated models are backfilled from presets or the upstream catalog. Existing per-model windows, including owner edits, are kept. Concurrent provider edits take precedence over the backfill.

**Auth:** Owner only

- A provider signed in with ChatGPT lists the ChatGPT/Codex models for that account.
- A provider signed in with Grok, and every other provider, calls `{base_url}/models` when `base_url` already ends in `/v1`, otherwise `{base_url}/v1/models`, with the stored key.
- A Google Antigravity provider has no HTTP model list: Google's agent names its models (and each model's thinking levels) when a chat starts, and that list is saved for the row. This call returns the saved list with `source: "agent"`, `agent_version` (the agent's version) and `fetched_at` (when the agent reported it); it does not start the agent. Before a first chat on the row's current sign-in or key it returns the built-in preset list (`source: "preset"`). A list captured on a stored Google sign-in holds only on the worker that captured it and only until that sign-in ends (sign-out, a new sign-in, or the row's removal); elsewhere, or after that, this call returns the preset until a chat on the current sign-in reports again. A list captured on a Gemini API key is shared by paired workers while the row keeps that key.

```bash
curl -X POST http://localhost:8000/api/v1/model-providers/5f0c2a7e-1b3d-4c8e-9a61-2d4f7b9e0c11/fetch-models \
  -H "Authorization: Bearer $OWNER_TOKEN"
```

**Response:**
```json
{
  "source": "upstream",
  "models": [
    { "id": "openai/gpt-5.6", "label": "GPT-5.6", "context_window": 400000, "pricing": { "prompt": "0.000002", "completion": "0.000008" } }
  ],
  "hidden": [
    { "id": "openai/gpt-image-2", "label": "GPT Image 2", "media_kind": "image" }
  ]
}
```

`models` holds text models only, at most 2000. Each has `id` and `label`, plus `context_window`, `pricing` (OpenRouter prices) and `reasoning_capabilities` when upstream reports them. `hidden` lists the audio, voice, image and video models that were held back, each with a `media_kind`.

A successful fetch returns the complete live catalog and tries to save a compact, token-free snapshot in the shared `model_catalog:<provider_id>` system setting (maximum 512 KiB). If needed, the shared copy omits pricing first, then context/reasoning metadata and recommendations; it never truncates model IDs or labels. If even that cannot fit, sharing is skipped with one warning and the previous snapshot is kept. Successful sharing adds `fetched_at`, `fetched_by_device` and `fetched_by_name` to the live response; these are `null` if sharing was skipped. The panel keeps the complete live result even when the shared copy is compacted or not saved. Failed upstream fetches leave the previous snapshot intact. Snapshots contain public model metadata and worker attribution, never credentials or endpoints.

**Errors:** `404` provider not found. `409` when a ChatGPT or Grok sign-in is missing or expired (sign in again). `400` when credential storage is unavailable. `502` when the upstream request fails. Sharing or size-limit failures do not fail successful discovery.

### POST /api/v1/model-providers/refresh-capabilities

Refresh the reasoning-effort information of the models already saved on the given providers, from each provider's live catalog. For a ChatGPT sign-in it also stores each model's speed tiers (`service_tiers`) from that account's catalog. The saved model list is not otherwise changed, and a model whose support is unknown upstream keeps the support already on record. Disabled or unknown providers are reported as failed. A result for a provider is reused for 60 seconds.

**Auth:** Required

**JSON body:** `provider_ids` (array of strings, required): at most 100 ids, each 1 to 200 characters (`422` otherwise). Duplicates are ignored.

```bash
curl -X POST http://localhost:8000/api/v1/model-providers/refresh-capabilities \
  -H "Authorization: Bearer aih_your_key" \
  -H "Content-Type: application/json" \
  -d '{"provider_ids": ["5f0c2a7e-1b3d-4c8e-9a61-2d4f7b9e0c11"]}'
```

**Response:** `{"refreshed": ["5f0c2a7e-..."], "failed": [], "revisions": {"5f0c2a7e-...": "376d744d-..."}, "usable": ["5f0c2a7e-..."]}`. `revisions` holds the revision of each provider you asked about after the refresh, and `usable` lists those that can run a model now (`null` when unknown). A provider that [GET /api/v1/models](#get-apiv1models) does not list is in neither. When both match the `capability_generation` and `usable` you already have, this refresh changed nothing about these providers, so there is no need to read the catalog again because of it. Other parts of the catalog can still have changed for other reasons.

## ChatGPT and Grok sign-in

Providers can sign in with a ChatGPT subscription or a Grok (SuperGrok) subscription instead of an API key, using a device code: start the sign-in, open `verification_uri` in any browser and enter `user_code`, then poll until the status is `complete`. The pending sign-in is held in server memory, so after a server restart start again. The tokens are stored encrypted and never returned.

### POST /api/v1/model-providers/{provider_id}/codex/device/start

Start a ChatGPT sign-in. No body.

**Auth:** Owner only

```bash
curl -X POST http://localhost:8000/api/v1/model-providers/5f0c2a7e-1b3d-4c8e-9a61-2d4f7b9e0c11/codex/device/start \
  -H "Authorization: Bearer $OWNER_TOKEN"
```

**Response:** `{"user_code": "ABCD-1234", "verification_uri": "https://..."}`

**Errors:** `400` credential storage unavailable. `404` provider not found. `502` the sign-in could not be started upstream.

### POST /api/v1/model-providers/{provider_id}/codex/device/poll

Check a ChatGPT sign-in once. No body. Poll until done.

**Auth:** Owner only

**Response:** `{"status": "pending"}` or `{"status": "slow_down"}` (keep polling; for `slow_down`, poll less often), or `{"status": "complete", "provider": { ... }}` with the updated provider object, now with `auth_mode` `chatgpt` and `needs_reauth` `false`.

**Errors:** `400` when no sign-in was started for this provider, or when the sign-in failed or expired (start again). `404` provider not found.

### POST /api/v1/model-providers/{provider_id}/xai/device/start

Start a Grok sign-in. Same response and errors as the ChatGPT start. `verification_uri` already contains the code when Grok supplies such a link.

**Auth:** Owner only

```bash
curl -X POST http://localhost:8000/api/v1/model-providers/5f0c2a7e-1b3d-4c8e-9a61-2d4f7b9e0c11/xai/device/start \
  -H "Authorization: Bearer $OWNER_TOKEN"
```

### POST /api/v1/model-providers/{provider_id}/xai/device/poll

Check a Grok sign-in once. Same statuses and errors as the ChatGPT poll. On `complete`, `auth_mode` is `grok`, and a provider with no saved models gets the default Grok model list.

**Auth:** Owner only

## Google Antigravity

Google Antigravity runs Google's own Antigravity agent (`agy`) on the worker and drives it over the Agent Client Protocol. The agent does its own file and shell work and asks AI Shuffle before it acts; AI Shuffle's tools, and the MCP servers the session connects, reach it through one MCP server. To keep the prompt small, that server lists only a few everyday tools in full; the agent sees the rest by name and runs them through `LoadTools` and `CallTool`, with the same approval card and rules as calling the tool directly. The models are the ones the agent itself lists: Google's Gemini models, and any other model it offers. Rows have `provider_type: "antigravity"` and one of three `auth_mode` values:

| `auth_mode` | In Settings | How it connects |
| --- | --- | --- |
| `gemini-api-key` | Gemini API key | A key from Google AI Studio, stored encrypted like any other key |
| `oauth-business` | Business Google sign-in | Antigravity offers this only through a browser on the worker: sign in there with `agy`, or use a key |
| `oauth-personal` | Personal Google sign-in | The agent's own sign-in link and code, from **Settings > Providers > Google Antigravity** |

The agent keeps a Google sign-in in its own files on the worker. AI Shuffle starts and cancels the sign-in and signs the agent out, but never reads or returns its token.

### In Settings

**Settings > Providers > Google Antigravity** (and the first-run setup) shows whether the agent is installed and its version. **Install Antigravity** downloads Google's release for the worker from its official manifest (Windows, macOS and Linux, on x64 or arm64) and checks it against Google's checksum. Once installed, **Check for update** asks Google for a newer release: it says the agent is up to date, or installs the new version, switches to it and removes the older copies it can (one still running on Windows is left for next time). A worker also checks once when it starts, at most every 10 minutes, but only for the copy AI Shuffle installed. An `agy` you installed yourself is never changed: an update installs AI Shuffle's own copy, which then runs instead, and the message says so. Each row has an **Overview** tab (status, sign-in or key, sign-out), a **Models** tab (which models the picker offers) and a **Usage** tab. The **Models** tab lists the models the agent itself offers, with the agent's version and the time: when the tab has no list yet for the current sign-in or key, and on **Refresh**, it asks the agent (`agy models`, which starts no chat), and every chat start updates the list too. While a list is being fetched the tab says **Fetching list**, even after you leave the tab and come back, and you can tick or untick models meanwhile. A model it newly offers appears unticked, and a ticked model it no longer offers stays ticked, marked **Not listed by the agent**. When the agent cannot answer (not installed or not signed in on this worker), the tab keeps the last list it gave for the current sign-in or key, or else a built-in set of Gemini models, and says the agent has not listed its models yet. The model picker offers each model's thinking levels (for example low, medium, high, xhigh) as the effort control. If a chat asks for a model the agent does not offer, the agent runs its own choice and the chat shows a **Model rerouted** note naming the model that answered.

**Interactive only.** A personal sign-in row runs only in chats you type into yourself. Automations, scheduled or automatic turns, Task, Swarm and subagent children, sessions another agent started, requests the voice assistant writes on its own, answers Away mode gives for you, and background calls are refused with a message that names the reason and points back to the row. **Allow unattended use** on the row's Overview tab lifts this; it is off for every new row. Key and business rows are not limited.

**Usage.** Google documents no usage API for Antigravity. When you open the usage popover or press **Refresh** on its section in **Settings > Usage**, AI Shuffle asks the agent for its own `/usage` reading (at most every 30 seconds) and shows the quota left for each group and time window the agent reports. A reply that cannot be read shows **Unavailable**, an older reading is marked as old, and both link to the Antigravity FAQ (Google publishes no usage page for these plans). Stats count a Google sign-in as a subscription and a Gemini API key as API use.

### Antigravity endpoints

All of these are owner only, under `/api/v1/antigravity`.

| Endpoint | What it does |
| --- | --- |
| `GET /meta` | `provider_type`, `auth_modes` (`id`, `label`, `headless`, `guarded`), `dashboard_url`, `guard_default` and `default_models` |
| `GET /status` | `installed`, `version`, `source` (`app` when AI Shuffle installed the agent, `path` for an `agy` on PATH, `override` for `AI_SHUFFLE_ANTIGRAVITY_BIN`, or `null`), `can_install` (Google publishes a build for this worker), `unsupported_message` (why not, when `can_install` is false; otherwise `null`), `install` (`kind`: `install` or `update`, `state`: `idle`, `running`, `succeeded` or `failed`, `version`, `message`, `error`) and `workers_requiring_update` |
| `POST /install` | Download and install Google's agent for this worker's platform; poll `GET /status` |
| `POST /update` | Check for update: the same background job. It finishes with `message` "Antigravity is up to date (X)." or "Antigravity updated from X to Y."; poll `GET /status` |
| `GET /providers` | This leg's rows (no keys) with `guard_applies`, `allow_unattended` and `guarded`. They also appear in `GET /api/v1/model-providers` |
| `POST /providers` | Create a row: `{"name", "auth_mode", "api_key"?, "models"?, "default_model"?, "enabled"}`. Returns the provider object plus `guard_applies`, `allow_unattended` and `guarded` |
| `GET /providers/{id}/status` | `state` (`signed_in`, `signed_out`, `not_installed` or `error`), `message`, the guard fields, `auth_mode` and `login` (a sign-in waiting for its code, started on any device, or `null`) |
| `PUT /providers/{id}/guard` | `{"allow_unattended": true}` lifts the guard on a personal sign-in row |
| `POST /providers/{id}/login` | Start a sign-in: `{"login_id", "state": "awaiting_code" or "failed", "url", "message"}`. On a row already signed in on this worker nothing starts: `state` is `signed_in`, `login_id` is `null` and `message` says to sign out first to change accounts |
| `POST /providers/{id}/login/{login_id}/complete` | `{"code"}` from the Google page; returns `signed_in` or `failed` (a wrong or expired code says so; start the sign-in again for a new code) |
| `GET /providers/{id}/login/{login_id}` | The sign-in's current `state` (`awaiting_code`, `completing`, or `ended` once it finished, failed, was cancelled or expired, on any device), without asking the agent. The sign-in panel reads it every few seconds while it waits for a code |
| `DELETE /providers/{id}/login/{login_id}` | Cancel a sign-in |
| `POST /providers/{id}/sign-out` | Sign the agent out on this worker |

```bash
curl -X POST http://localhost:8000/api/v1/antigravity/providers \
  -H "Authorization: Bearer $OWNER_TOKEN" -H "Content-Type: application/json" \
  -d '{"name": "Gemini key", "auth_mode": "gemini-api-key", "api_key": "<private key>", "enabled": true}'
```

**Errors:** `400` when a key is missing for `gemini-api-key`, sent for a sign-in mode, or the guard is changed on a row that is not a personal sign-in. `404` provider or sign-in not found (a sign-in expires; start it again). `409` `{"message", "workers"}` when a worker on your network needs an update before it can run this provider; `503` when that check fails (nothing is created; retry). Rename, enable and delete a row through the normal provider endpoints above.

## Banked rate-limit resets

ChatGPT and Grok subscriptions can hold banked credits that reset a used-up rate-limit window. These endpoints list them and spend one.

**Auth:** Owner only for every endpoint in this section.

| Method | Path | Body | Notes |
|--------|------|------|-------|
| `GET` | `/api/v1/model-providers/{provider_id}/codex/rate-limit-reset-credits` | | ChatGPT provider (`provider_type` or `auth_mode` `chatgpt`) |
| `POST` | `/api/v1/model-providers/{provider_id}/codex/rate-limit-reset-credits/consume` | `credit_id`, `idempotency_key` | Spend one ChatGPT credit |
| `GET` | `/api/v1/model-providers/{provider_id}/grok/rate-limit-reset-credits` | | Grok provider (`provider_type` or `auth_mode` `grok`) |
| `POST` | `/api/v1/model-providers/{provider_id}/grok/rate-limit-reset-credits/consume` | `credit_id`, `idempotency_key` | Spend one Grok credit |

The list response:

```json
{
  "available_count": 1,
  "credits": [
    { "id": "cr_123", "reset_type": "codex_rate_limits", "status": "available", "granted_at": 1790000000, "expires_at": 1792600000, "title": null, "description": null }
  ]
}
```

`reset_type` is `codex_rate_limits`, `grok_rate_limits` or `unknown`. `status` is `available`, `redeeming`, `redeemed` or `unknown`. Times are Unix seconds; `expires_at` may be `null`.

The consume body is JSON with two required, non-blank strings, `credit_id` and `idempotency_key`; any other field is `422`. Reuse the same `idempotency_key` when retrying the same request.

```bash
curl -X POST http://localhost:8000/api/v1/model-providers/5f0c2a7e-1b3d-4c8e-9a61-2d4f7b9e0c11/codex/rate-limit-reset-credits/consume \
  -H "Authorization: Bearer $OWNER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"credit_id": "cr_123", "idempotency_key": "b7e1c9d2-reset-1"}'
```

**Response:** `{"outcome": "reset", "windows_reset": 1}`. `outcome` is `reset`, `nothing_to_reset`, `no_credit` or `already_redeemed`. After a `reset`, the provider's used-up windows are cleared from [usage limits](/docs/api-reference/miscellaneous#usage-limits).

**Errors:** `404` provider not found. `400` wrong provider kind, or credential storage unavailable. `409` the sign-in is missing or expired (sign in again). `502` the upstream reset-credit service is unavailable; on a consume request it means the provider did not confirm the reset, which may or may not have been used, so read the credits again before retrying.

## Usage tracking keys

Optional admin keys that let the app read account spend for a provider. Each key is stored encrypted and never returned; the responses only say whether one is configured and show the latest reading. Readings appear in [usage limits](/docs/api-reference/miscellaneous#usage-limits). fal.ai needs no extra key: its balance is read with the [fal.ai API key](/docs/api-reference/miscellaneous#post-apiv1settingsintegrationsfal-ai).

**Auth:** Owner only for every endpoint in this section.

### Provider-reported API balances

In **Settings > Usage**, under the xAI API key, configure balance access
separately from the inference key. The management key is write-only, encrypted at
rest and under the network key during sync, and included in secret re-encryption.
Trusted workers share this access, but keep their own readings and errors.
Disconnecting access syncs the removal. Restoring another installation's database
alone does not authorize using or publishing its billing key; authenticated sync does.

Create a management key in console.x.ai → Settings → Management Keys, with
billing read permission. The normal API key resolves `team_id` through
`GET https://api.x.ai/v1/api-key`; the management key reads
`GET https://management-api.x.ai/v1/billing/teams/{team_id}/prepaid/balance`
and `/postpaid/invoice/preview`. The UI shows prepaid remaining, cycle usage
and postpaid spending limit. The documented `val` fields are **USD cents**;
purchases are negative ledger entries, so remaining is `-total.val / 100`.
Unknown units/currencies or non-finite amounts are rejected, never guessed.
Invoice preview is optional: a refused/missing invoice does not hide prepaid
credit; `invoice_error_kind` reports that failure separately. A malformed
limit is omitted with `spending_limit_error_kind`, preserving cycle usage.
A budget-deferred invoice keeps its previous cycle/limit values and optional
error states. Proto JSON's omitted zero fields are treated as zero; an omitted
spending limit is unknown. Cycle usage adds the absolute prepaid usage because
its sign is undocumented; the sign and cycle totals still need comparison with
a live account.

Polling is demand-driven, with roughly one request per credential/endpoint every
300–330 seconds network-wide under the shared usage budget. Workers defer new
requests while the network founder is offline. Opening balance status or choosing
**Refresh balance** requests a poll (30-second forced-refresh cooldown;
per-endpoint budgets still apply). The UI re-reads while that poll runs, and at
most once a minute while the open page has no current reading. Readings
remain fresh for ten minutes to cover budget jitter; `fresh_until` is supplied
by the server. A newly synchronized key schedules a refresh only after commit.
Workers share normalized readings without extra upstream calls; `observed_at`
and `source_worker` retain the original time and source.

Configured access with no reading or error is `pending`; a shared-budget wait
is `deferred`. A failed first reading remains `unavailable`. Failed/expired
readings never expose old credit as current. A 401/403 pauses requests until
the credential changes or is deliberately re-saved. Inference-key rotation,
provider changes and disabling the provider invalidate readings but retain
billing access. Only explicitly disconnecting balance access removes that key.
In-flight snapshots from an older binding are rejected.

Owner-only endpoints for official xAI API providers under
`/api/v1/model-providers/{provider_id}` (other providers get `400`):

| Method | Path | Body / result |
| --- | --- | --- |
| GET | `/balance-access` | Configuration, source, freshness, credits, re-auth state; never the key |
| PUT | `/balance-access` | `{"key": "…"}` management key |
| DELETE | `/balance-access` | Remove balance binding and snapshot |

OpenAI API credit and organization spend are not collected or displayed.
ChatGPT/Codex subscription usage and banked resets are separate and unchanged.

### OpenRouter usage key

For an official OpenRouter provider only: `provider_type` `openrouter` with `base_url` on `https://openrouter.ai`. Other providers get `400` on GET and PUT. The key is an OpenRouter management key; the reading is the account credit balance in USD.

| Method | Path | Body | Notes |
|--------|------|------|-------|
| `GET` | `/api/v1/model-providers/{provider_id}/openrouter-usage` | | Status |
| `PUT` | `/api/v1/model-providers/{provider_id}/openrouter-usage` | `management_key` | Save the key and start polling |
| `DELETE` | `/api/v1/model-providers/{provider_id}/openrouter-usage` | | Remove the key; works even if the provider has since changed type or URL |

PUT body (JSON): `management_key` (required; no whitespace, at most 4096 characters, `400` otherwise).

```bash
curl -X PUT http://localhost:8000/api/v1/model-providers/5f0c2a7e-1b3d-4c8e-9a61-2d4f7b9e0c11/openrouter-usage \
  -H "Authorization: Bearer $OWNER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"management_key": "sk-or-v1-your-management-key"}'
```

**Response** (all three endpoints):
```json
{
  "configured": true,
  "source": "OpenRouter management API",
  "scope": "Account credit ledger (USD)",
  "credits": { "total_credits": 50.0, "total_usage": 12.5, "balance_remaining": 37.5, "currency": "USD" },
  "fetched_at": null,
  "last_error_kind": null
}
```

`credits` is `null` until the first reading arrives.

**Errors:** `404` provider not found. `409` on PUT when the provider is disabled. `503` on PUT when secret storage is locked, or when the key was saved but polling could not resume yet.

## Model registry

### GET /api/v1/models

The full list of selectable models: the built-in Claude models plus the models of every enabled provider. Use it to fill model pickers and to check model ids.

**Auth:** Required

```bash
curl http://localhost:8000/api/v1/models \
  -H "Authorization: Bearer aih_your_key"
```

**Response:**
```json
{
  "models": [
    { "value": "sonnet", "label": "Sonnet", "family": "sonnet", "auto_permission_supported": true, "context_window": 1000000, "effort_levels": ["low", "medium", "high", "xhigh", "max"], "default_effort": "high", "effort_metadata_version": 0 }
  ],
  "default": "sonnet",
  "inherit_value": "",
  "legacy_map": { "claude-sonnet-4-6": "sonnet" },
  "providers": [
    {
      "id": "5f0c2a7e-1b3d-4c8e-9a61-2d4f7b9e0c11",
      "name": "OpenRouter",
      "provider_type": "openrouter",
      "auth_kind": "api",
      "plan_type": null,
      "capability_generation": "9b2e4f10-7c3a-4d8e-b1f6-0a5c3e7d2b94",
      "auto_permission_supported": false,
      "models": [
        { "id": "openai/gpt-5.6", "label": "GPT-5.6", "context_window": 400000, "context_window_choices": [], "max_output_tokens": null, "effort_levels": null, "default_effort": null, "effort_metadata_version": 0 }
      ],
      "default_model": "openai/gpt-5.6"
    }
  ],
  "claude": { "auth_kind": "api", "plan_type": null }
}
```

- `models`: enabled built-in/subscription Claude models offered in pickers. Use `value` as the model id.
- `hidden_models`: Claude subscription models disabled from pickers, carrying full metadata (label, family, context window, effort levels) so existing chats and profiles keep working.
- `default`: the default model, what a new chat runs when you pick none: the model you use most while its provider can run it, else the default model of the oldest provider that can run (adding another key never moves it), Claude's last, or `""` when every model on the ready provider(s) is disabled. `inherit_value`: the value that means "inherit from the parent" (for subagents). `legacy_map`: full Claude model ids and the short id each maps to.
- `providers`: enabled providers only, never with keys. `auth_kind` is `subscription` for ChatGPT and Grok subscription providers and `api` otherwise; `plan_type` names the subscription plan when known. `capability_generation` changes whenever the provider is edited. `effort_levels` lists the reasoning-effort levels a model accepts: `[]` means none, `null` means unknown (see [refresh-capabilities](#post-apiv1model-providersrefresh-capabilities)). A model has `"ultrafast": true` when chats on it can use OpenAI's Ultrafast tier: on a ChatGPT sign-in only when that account's catalog lists it for the model (Pro and some Enterprise and Edu plans). The tiers come only from the catalog the worker fetches for the signed-in account, and count only while that account is the provider's sign-in: tiers sent in a provider save are ignored, a model the fresh catalog no longer lists loses them, and after a sign-in to another account (on any worker) none count until that account's catalog is read. On an OpenAI API key it is offered for exactly GPT-6 Astra, GPT-6.1 Sol, GPT-6.2 Astra and GPT-6.2 Sol (`gpt-6-astra`, `gpt-6.1-sol`, `gpt-6.2-astra`, `gpt-6.2-sol`). Other providers never offer it. A ChatGPT provider with a saved model whose tiers the current account has not fetched (saved before tiers were stored, added to the list since, or fetched by another account) has `"speed_tiers_stale": true` until its capabilities are refreshed. A provider has `"task_ready": false` when a subagent could not start on it now (no key, or a sign-in that lapsed), and `account_ids` when it has switched-off accounts whose saved agent models now run on it.
- `claude`: how this install signs in to Claude (`auth_kind` `api`, `subscription` or `null`, with `plan_type` when known). On a subscription sign-in it also has `cli_models` (`cli_version`, `captured_at`) once Claude Code has listed its models on this worker. It has `"task_ready": false` when a subagent could not start on Claude now (switched off or signed out).

### Claude subscription models

On a Claude subscription, the model list comes from the worker's Claude Code CLI. Claude Code sends it when a chat starts, and AI Shuffle also asks for it at startup and on refresh, without sending a prompt. The four short ids (`haiku`, `sonnet`, `opus`, `fable`) are listed first, labelled with the version Claude Code currently runs for them, such as "Opus 5.5". Their effort levels follow what Claude Code reports. Every versioned model Claude Code lists, such as `claude-opus-4-6` or a Mythos model, appears after them. By default every model is offered in pickers; in **Settings → Providers → Claude → Models** you can check or uncheck individual models (aliases or versions) to choose which ones appear in model pickers, while keeping existing chats and profiles working. A versioned model runs exactly that model, with its own effort levels and context window. Before Claude Code has listed its models, only the four short ids are listed.

Each worker keeps its own list, for the Claude account it came from. After you switch Claude accounts, AI Shuffle asks Claude Code again; until it answers, only the four short ids are offered. A model id goes unchanged to the Claude Code that runs the chat, including the subagent default and the model a chat hands to a chat it starts. A worker signed in with an API key or a cloud account, or on an older AI Shuffle release, runs the short id for a versioned subagent default; a model with no short id, such as Mythos, counts there as no default, so that worker asks for one. Until it updates, an older worker also refuses to start a chat handed to it on a full id; nothing starts there. If that worker's Claude Code does not know the id, the turn fails with Claude Code's error; it never runs another model in its place. API-key and cloud sign-ins keep the built-in list.

#### GET /api/v1/models/claude/subscription

Returns the full (unfiltered) list of Claude subscription models for **Settings → Providers → Claude → Models**, each with its `id` (the value pickers save and the PUT below takes), `slug` (the model it runs: `claude-opus-5-5` for `opus` once Claude Code has listed its models, otherwise the `id`), `label`, and `enabled` flag (`true` by default unless disabled in pickers), along with `captured`, `cli_version`, and `captured_at`.

**Auth:** Owner only

#### PUT /api/v1/models/claude/subscription/models

Enables or disables a single Claude subscription model in pickers.

**Auth:** Owner only

**Body:** `{"model": "<id>", "enabled": true|false}`

**Response:** `{"disabled_models": [...], "model": "<id>", "enabled": true|false}`

#### POST /api/v1/models/claude/refresh

Asks this worker's Claude Code for its model list again, then returns the same body as `GET /api/v1/models`. No prompt is sent.

**Auth:** Owner only

**Errors:** `409` when this install is not signed in with a Claude subscription, or Claude Code did not answer.

### Claude API key models

#### GET /api/v1/models/claude/api-key/{account_id}

Returns the Anthropic model catalog and curation state for a saved Anthropic API key: `{"models": [...], "curated": [...] | null, "fetched_at": "<iso>" | null}`. Pass `?refresh=true` to force a fresh read from Anthropic; otherwise a cached catalog for that key is returned without contacting Anthropic. `curated` is `null` until the owner explicitly saves a selection (meaning all listed models are offered in pickers).

**Auth:** Owner only

**Errors:** `404` when the saved key does not exist; `502` when Anthropic rejects the key or cannot be reached.

#### PUT /api/v1/models/claude/api-key/{account_id}/models

Saves the curated list of models offered in pickers for a saved Anthropic API key (an empty list hides all models for that key).

**Auth:** Owner only

**Body:** `{"models": [{"id": "...", "label": "..."}]}`

**Response:** `{"models": [...]}`
