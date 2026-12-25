<!--
title: Unified generation tools
description: Source selection, prices, confirmation receipts and unattended generation contracts
order: 14
-->

# Unified generation tools

`ai-tools.generateImage`, `generateVideo`, `generateAudio` and `textTo3D`
accept `prompt`, optional `source` (`fal`, `openai`, `xai`, `chatgpt`,
`supergrok`, case-insensitive, or an exact account ID), `model`, `worker` and
`options`. `options` uses the selected model's declared input schema, the same
schema service used by Default models. `searchModels` looks up sources,
accounts, holding workers, models, verified status, prices and schemas on
demand. No model catalog is added to session prompts. It quotes only the top
fal model per kind (three with `output_type`). Next to the quotes it returns
the previous fal catalog search as `fal_models`: every category, matched on
name, description and tags, with `endpoint_id` fields. Quote one by passing
`source: "fal"` and its `endpoint_id` as `model`. Peers are asked in parallel
with a 15-second limit; a request pinned to this worker does not ask them. A
malformed peer reply marks only that worker unavailable, and the fal catalog
search is returned even when the priced lookup fails.

The same source/account/model/options on several workers is one option: a usable
local holder is preferred, otherwise the holder is chosen by worker ID. Different
accounts or options remain separate. A single quoted match exposes its price both
on the option and at the top level; with several matches, read each option's price.
Default options are resolved by the same pricing code used for generation. Where
fal can estimate a model, a run's price is fal's own estimate of that exact
request, after any account discount; an approximate one gets a 15% margin, named
in `price.basis`. fal's listed rate for such a model is only its base rate, so it
never stands in for a missing estimate, also when fal stops estimating the model. Other models are priced from fal's
per-endpoint rate and unit (image, megapixel, second,
minute, second blocks such as "5 seconds", characters, video tokens). fal is
never sent local paths or file contents for a price; a sample address takes
their place. A quantity set to `auto` or left unset is priced at the largest value the
model declares (for example the longest duration), so the estimate never
under-reserves the daily cap. An estimate built on such an assumption carries
`price.basis`, for example `length up to 30 s (the model picks it)`. Picking
the options lowers the quote to what they cost. fal's estimate is one figure for
the whole run, so its `price.unit` is `run` and `amount` equals `total`, also for a
run that makes several files; `item` is the price of each file.

A price that still cannot be computed has `status: "unknown"`, null
`amount`/`total` (never zero), a machine-readable `price.reason`, a sentence
in `price.detail` and, when fal lists one, its raw `price.rate`
(`{"amount": "0.0214", "unit": "1000 tokens"}`). Reasons are
`no_pricing_row`, `pricing_request_failed`, `schema_unavailable`,
`unsupported_unit`, `billed_by_usage`, `depends_on_input` (for example input
video length), `needs_option` (pick a size or length), `length_not_declared`,
`needs_prompt`, `rate_not_listed` and `invalid_options`. An unknown price can
also carry `price.typical`, what one run cost on average according to fal, and
`price.at_least`, the part of the run fal could price. Both are USD per run and
only inform: the status stays `unknown`.

fal's models, their inputs, rates and default prices are kept in one file,
`fal-catalog.json` in the data folder. It is served at once, also after a
restart. An hour-old list is refreshed behind the reply, and only new or changed
models are read again. Prices in it are read with the owner's key, shown only to
the owner and dropped when the key changes, even while fal cannot be reached. Removing the
key or turning fal.ai off counts as such a change: reading stops, and starts again with
the next key. A run is paid with the key that priced it, read anew for each call: if that key
was changed or fal.ai turned off before the run is submitted, also while its approval waits, it
is refused and nothing is sent. An approval or receipt covers only the fal account it was
given for, at any price: after a key change the owner is asked again. The owner's key is the
one stored in Settings or, while none is stored, `FAL_KEY` in the app's own environment; API
users never get that one. A job that a new key cannot see says so. Estimates
are read first, models on screen before all others, and rates only where fal cannot
estimate or a run is approved by its rate. A
price fal could not give is asked for again after five minutes. A model missing from the list is
looked up by its exact ID. Admitting a run (the quote behind the cap, the
confirmation and a peer's submit check) always asks fal for the current price; if
that read fails the price is `pricing_request_failed` and nothing is submitted. An
input fal refuses is reported with the field and the reason before anything is paid.
A local file named in the input has to exist on the worker that would run the model;
one that does not is refused before the price is read or you are asked to approve it.

`searchModels` returns compact schemas by default: declared field names, types,
required flags, enums, defaults and numeric bounds, without descriptions or the
raw OpenAPI document. Each schema is limited to 32 fields and 4 KiB, with individual
values limited to 512 characters of JSON. Omitted values/fields set
`schema.truncated: true`; oversized option defaults set `options_omitted: true`.
The default response is at most 32 KiB of ASCII-escaped JSON; omitted results set
`truncated: true` and match counts remain unchanged. Pass `full_schema: true` to
request complete schemas and defaults. Choice cards still receive complete schemas.
Media-related boolean switches such as `generate_audio` stay boolean, not file inputs.

Every call to the four generation tools or `runFalModel`, including subscription
images priced **Included**, goes through the guard below: a known price,
confirmation above the threshold and the daily cap. Nothing unpriced is
submitted unattended. One interactive exception: in a chat turn with a
permission prompt, a local fal model whose listed rate applies but whose
quantity is unknown (`billed_by_usage`, `depends_on_input`, `needs_option`,
`length_not_declared`) may run once if the user approves it on that prompt.
`unsupported_unit` qualifies only with a `typical` cost. A missing, failed or
inapplicable rate (`rate_not_listed`, for example
Seedance at 4k) never qualifies. The prompt shows fal's rate, what a run usually
costs when fal knows it, and says the total is not bounded. The largest of one
billing unit, `typical` and `at_least` is reserved against the daily cap
first, and a full cap refuses it. A rate of $0 never qualifies. An approval covers
the rate and `at_least`: if either changes, you are asked again. Remote workers, unattended runs and clients
without a prompt keep refusing. If fal's price differs after any approval,
the call returns `reason: "price_changed"` with the new price and submits
nothing. The choice card never remembers an unpriced pick.

- **Remembered choices.** A call without `source` or `model` uses the
  account's remembered choice for that kind (see below) without asking, in
  interactive and unattended runs alike. With none, an interactive run returns
  `choose` and the chat shows a choice card; an unattended run is skipped and
  reported, never guessed. Ask mode keeps its permission prompt for the
  person-present sources `user`, `queue`, `worktree`, `api`, `resume` and
  `connector`, and for any voice-mode session, even when model routing calls
  the run unattended. Every other unattended source goes straight to admission
  for these tools, `searchModels` and the native aliases, including unknown or
  new sources. This covers automation/wake-up turns, automatic continuation,
  unpark/unpark-pump, promotion and provider-agent work without maintaining a
  background-source allowlist. A saved Deny rule and all stored-choice,
  pricing, confirmation and spending guards still apply. The prompt decision and the guard
  read the same active-turn context, even on a reused tool server. Turn and
  client cleanup release only the binding they own, never a newer turn's.
  With no active turn, a late call is denied/skipped immediately with
  `no_active_turn`, not left waiting for an unanswered prompt; it cannot reuse
  connect-time choices or interactive preference-write permission.
- **Saved Settings defaults.** A fal.ai model explicitly saved for image,
  video, audio or 3D generation in the previous Default models page is copied
  into the account's remembered choices once, with its saved options, before
  the run starts. It is then an ordinary remembered choice and always goes
  through the guard below. The previous unguarded fal path is never used for
  these four tools, because it would submit a fal job with no known price,
  cap or confirmation.
- **Saved choices that cannot be read.** If the account's choices cannot be
  read (database, account service or identity failure), nothing saved is
  assumed and nothing runs unasked. An unattended run returns
  `status: "skipped"`, `reason: "choices_unreadable"` with a report; an
  interactive run returns `choose` with `choices_unreadable: true`. A named,
  priced request still runs through the guard. The built-in fal default is not a choice: with nothing
  saved, the user is asked. The ChatGPT-plan image setting
  stays a provider rule and is not migrated. Chat mode has no Settings default.
- **Named choices in interactive runs** outrank a remembered choice for that request and go through the resolver below: price, confirmation and the
  daily cap. A named model the guard cannot price or resolve is refused, never
  run on another path. Outside chat mode, a guarded fal result run on this worker
  also returns the workspace `file_path`, so `editImage` and `imageToVideo`
  can chain on it. A fal request from a peer or a chat with no saved session
  is refused before submission, so no worker-local path is ever returned.
- **ChatGPT-plan images.** While Image generation is set to the ChatGPT plan,
  `generateImage` keeps main's rule (#1796): no fal source or fal model, on
  this worker or a peer, and no fal options in a choice card. The legacy Settings
  handler is never used by unified generation: choose a verified account/model
  from the card or Catalog and remember it to run unasked. A worker that holds
  a fal key applies its own setting too: if its Image generation is the
  ChatGPT plan, it lists no fal image models for peers and refuses to run one.
- **`runFalModel`** runs any fal endpoint with published inputs, including
  image-to-video, upscalers and other models that take no prompt, through the
  same guard. A prompt is needed only where the model requires one, and none is
  ever made up. `output_type` is optional when the kind can be inferred; `text`
  runs models that answer with data (captions, transcripts, JSON), returned as
  `data`. Text models have no choice card and run on this worker only. An unattended call needs a remembered or job-stored
  choice and must pass pricing, confirmation and daily-cap checks; otherwise
  it skips and reports why. Interactive calls the guard cannot price or resolve
  are refused, never sent to the previous handler. Models without published
  inputs, live streaming endpoints and unknown output types are refused
  interactively or skipped unattended, with the reason. While images are set to the ChatGPT
  plan it still refuses fal image models.
- **Old or unreachable peers** are listed as unavailable but never make a
  named request ambiguous when a usable candidate matches.
- **Native plan tools.** `GenerateNativeImage` and `GenerateNativeVideo` stay
  registered for sessions running on a verified ChatGPT or SuperGrok account
  (and `GenerateNativeImage` on an OpenAI/xAI API-key account with a reviewed
  image record), as guarded aliases of `generateImage` and `generateVideo`. They never submit
  with the session's account implicitly: they use the same remembered or job
  choice, price, confirmation and daily-cap admission, return the same results
  (including `choose`, shown as the same choice card) and never use fal.ai.
- **Stored Native generation settings** decide eligibility per account. A
  `null` group is shown as unavailable and never run. Unreadable stored JSON keeps the
  verified image default and disables video; an account with no stored row keeps
  the provider defaults, including SuperGrok video.

## Catalog and job-choice APIs

`GET /api/v1/generation/catalog` returns `entries`, `favourites`, `kinds` and
`limit`. Optional filters are `kind` (`image`, `video`, `audio`, `3d`), `source`,
`model`, `query` and `limit` (1–50, default 15, per kind/source/holding worker).
With no kind it queries all four. Use search filters to browse large fal catalogs;
this is a bounded on-demand view, not a complete offline model inventory.
Each entry contains `source`, `account`, `worker` (the holding worker ID),
`model`, `kind`, `verified`, `available`, `reason`, `options`, `schema`,
`quick_settings`, `price` and `status` (`available`, `unpriced`, `unavailable`).
Prices retain `currency`, `unit`, decimal-string `amount`/`total` and `status`;
unknown amounts are null, never zero. Native account-disabled routes remain
visible with their verified combination and price but `available: false`.
Ordinary API users see only their own permitted sources, not owner accounts.
Catalog lookup submits no generation; a quote/admission must still recheck cost.
An optional `operation` (it needs `kind`) limits fal entries to that operation,
and `worker` asks only that worker (the picker reads a browsed row's options from
the worker that listed it). A lookup that names a `model` is a detail read that is
quoted next: it reads no listing price, so it never waits on a listing rate read.
With `operation`, a fal model whose declared inputs that operation's tool cannot
fill is `available: false` with the reason, so it cannot be picked. The check is
the one that builds the request: the source file goes in the input the model
declares for it, under its own name (`image_url`, `image_urls`,
`start_image_url`, `input_image_url` and so on), read from the schema: the one
required input of that kind, else the one for a reference, else the usual name,
else the only one there is, else the start image. A list input gets a list. A file for another purpose (a
mask, a last frame, a garment, a voice sample, a style image) is never taken for
the source: a model that requires one says so, and `runFalModel` runs it. Nor is
a text about a file: a description, a prompt, a label, an ID or a size. One rule
(type, format, name and description) decides that for the picker, the price, the
local file check and the run. It reads `image_url`, `imageUrl` and `image-url` as
one name, and an input declared with `format: uri` is a file whatever its name. Every
picker sends an operation: the chat card sends the tool call's, and Settings and the automation picker send the one the browsed
list was for (the kind's text operation). When only a plain choice, number or text
without a default is missing, the model stays available and `needs` names those
inputs: the card asks for them before it prices or runs the model.

### Provider and model listing

The model picker lists in two steps, for one kind and one operation. Operations
are `text-to-image`, `edit-image`, `reference-to-image`, `text-to-video`,
`image-to-video`, `reference-to-video`, `extend-video`, `text-to-audio`,
`audio-to-audio`, `text-to-3d` and `image-to-3d`; each belongs to one kind and one
generate tool, and the default is the kind's text operation. An unknown operation,
or one of another kind, is a `422`.

`GET /api/v1/generation/providers/{kind}?operation=` returns `kind`, `operation`,
`operation_label` and `providers`. Each provider has `source`, `account`,
`workers`, `available`, `reason` and `native`. Accounts are merged across your
workers. fal is listed once per worker that holds a fal key, each row with that
`worker`, its `worker_name` and its `model_count`, because each worker lists its
own catalog: the user picks the worker. A worker running older code that cannot
page or filter by operation, or that prices fal models from their base rate, is its
own unavailable row with the reason "Update <worker> to run fal.ai models there." With no keyed worker there is one
unavailable fal row saying so; while images use the ChatGPT plan, fal rows are
unavailable with that reason. Plan accounts only generate from a prompt, so they
are not offered for edit, reference, extend or image-to operations. A fal row is
available when its worker holds a key and lists models for the operation; one
model's missing schema never hides it.

`GET /api/v1/generation/models/{kind}` returns one page of one provider's models.
Parameters are `source` (default `fal`, or an account), `operation`, `query`
(server-side search on the model ID, name and description), `offset` and `limit`
(1–50, default 20), and `worker` for fal (a fal provider row's `worker`; omitted
means this worker). The response has `models`, `total`, `offset`, `limit`,
`has_more`, `worker`, `notice` and `available`. Rows are catalog entries plus fal's `name`, `category` and
`description`, and a `status`. fal rows keep fal's own order, most used first, and
one the operation's tool cannot run is `unavailable` with what it needs. A page comes from the catalog file with each
model's price at default options, and prices older than a day are read again behind
it. A model not priced yet is `unpriced` with `price.reason: "not_quoted"` and, when
known, the raw `price.rate`. With a key other than the owner's, a page reads fal's
rates in one batch instead and shows a total only for models fal cannot estimate. A model fal
has no rate for keeps its own reason (for example `no_pricing_row`). When fal's
pricing service is rate limited, the page keeps rates it already knows and marks
the rest `pricing_request_failed`. Unknown totals are null, never zero. fal pages
come only from the named worker, never another, so pages never mix two catalogs; a
search with no match there is simply empty. When that worker cannot answer
(offline, no longer keyed, or running older code), the page is
empty with `available: false` and a `notice` saying why; the picker keeps the rows
it already shows and offers a reload.

`PUT /api/v1/generation/favourites/{kind}` accepts a choice directly
(`source` or `account`, `model`, optional `worker`, `options`).
`DELETE` clears it. There is one optional favourite per account/kind, returned
in the catalog's `favourites` map. It is a bookmark only: it never updates
remembered/last choices or authorizes unattended generation.

For scheduled automation jobs, owner-only
`GET /api/v1/generation/jobs/{automation_id}/choices` returns `job_id` and a
per-kind `choices` map. `PUT .../choices/{kind}` stores a choice directly;
it must pin `account`, `worker` and `model` (and may include `source`, `options`).
Like remembering, it is stored only after a server-side quote priced it, with
nothing submitted: a pick that is unavailable or has no verified price is a `409`
saying why, and the job keeps the choice it had. Saving the job again with the
exact pin it already has is not a new pin: it stays, with `unchanged: true` and
a warning. The warning says unattended runs will skip it only when they would (no
verified price, or unavailable). A pin stored before the operation check that would
now be refused as a new pin (its `incompatible` reason) is kept and said to be
refused only as a new pin, since runs still merge its saved options and the call's.
When its saved options alone leave a required input to the call (such as
`image_url`), the warning says a run works only if the call supplies it, and
`unattended_skip_reason` is null. An optional `operation`
query parameter (default: the kind's text operation) names what the pick is for;
a fal model whose inputs do not fit it, or the text operation that runs pinned
picks, is a `422` naming the reason, and nothing is pinned. The response adds the save-time
`price`, `priced`, `quote_error`, `unattended_skip_reason` and `warning`.
`DELETE .../choices/{kind}` clears it. Writes use the same preview-cookie
protection as preferences. The generic `/api/v1/preferences/{key}` route refuses
(`403`) writes to remembered picks, favourites and job pins (`generation.choice.*`,
`generation.favourite.*`, `generation.job.*`), so none skips these checks. Job choices are account-scoped preferences, separate
from favourites and remembered picks. A run session's stored `automation_id`
binds these choices in the production RunContext; tool arguments cannot invent
a job binding. Each kind uses its job choice first, then its remembered choice.
Unreadable job choices fail closed; current options, price and cap are checked
at execution time, not assumed from the save.

OpenAI/xAI API-key images are available only for the exact combination with a
reviewed live-probe record in `app/core/native_image_verification.py`. The
table pins one exact image combination and explicit output/text-input USD rates
per provider; it drives native settings, catalog eligibility, admission pricing
and the official `images/generations` adapter. No subscription, custom gateway,
redirect, automatic retry or other-provider fallback is used for these API calls.
A table record is not evidence of access on every account: provider rejection
still fails without a second submission. An API-key account also appears in the
catalog only once the app has confirmed its key (a successful model-list fetch).

## Conversational preferences

Owner sessions with the app-config tools enabled can call
`app-config.generationPreferences` with `action: "get"`, `"remember"` or `"forget"`.
`get` returns remembered picks (optionally filtered by `kind`) without migrating
legacy settings. Writes require a kind and `confirm: true` after the user's
acknowledgment; `remember` also requires a `choice` using discovered source/account,
model, worker and declared options. Like the card, `remember` first takes a fresh
quote: a pick without a verified price is not remembered, the current default stays,
and the result is `success: false` with the price `reason`. No caller-supplied
preference identity is used.
Only interactive owner turns can write: unattended runs (including automation,
background, delegated, hidden and voice sessions) cannot save their own choices,
even with `confirm: true`. Discovery callers default to read-only.

An optional `job_id` targets an existing automation instead of the remembered pick.
A job choice must pin account, worker and model. A job pin goes through the same
writer as `PUT .../jobs/{automation_id}/choices/{kind}`: an unfit or unpriced new pin
is refused (`success: false` with the reason) and nothing is written; the pin the job
already has is kept with `unchanged: true` and the same warning in `message`. Read/remember/forget use the same
store as the HTTP APIs and the production run context; favourites remain separate.
Every generation call re-reads the stored choices, so a write takes effect on the
next call, including later turns of a Claude session whose tool server lives as long
as the session.
Saving is not a quote, availability verification, generation or spend approval.
Every execution still validates the stored choice, current price, confirmation and
cap. API-user sessions do not get owner app-config tools; their existing scoped
choices API is unchanged.

## API-image verification records

Each record below comes from one owner-approved live probe (#541): exactly one
submission, a named smoke-run ID, the running revision, a sanitized account alias,
the actual model/options, a decoded artifact with its container and dimensions,
observed usage/billing, and reviewed conservative output and input USD rates. An
error or uncertain outcome must not trigger a retry or a different provider.

| Named probe | Endpoint and exact enabled options | Live result | Enabled record |
| --- | --- | --- | --- |
| `generation-379.openai-image.r1028` | OpenAI `/v1/images/generations`; `gpt-image-2.5-sunburst-2026-09-08`, `size=1024x1024`, `quality=low`, `output_format=png`, `n=1` | One 1024x1024 PNG; 14 text-input and 196 image-output tokens (about $0.006) | $0.02 per image output bound plus $5 per million input tokens (prompt bytes + 1024 overhead) |
| `generation-379.xai-image.r1028` | xAI `/v1/images/generations`; `grok-imagine-image`, `resolution=1k`, `aspect_ratio=1:1`, `response_format=b64_json`, `n=1` | One 1024x1024 JPEG; provider-reported cost $0.02 | $0.02 per image, no separate input rate |

Both probes ran on 2026-10-28 against revision `6484ffab8`, each through the app's
`images/generations` adapter with the connected API-key account. Public documentation
is not account-specific capability evidence. Other models, sizes, formats, quality
levels or API video routes need separate verification; no result may be extrapolated
to an untested combination.

## Selection contract

With no source/model or remembered/job choice, the tool returns `choose`.
It offers up to four options, preferring different accounts. It returns fewer
when fewer exist; it does not invent accounts to reach a minimum of two.
`Same as last time` comes first when supplied by the caller and still present.
Each option includes the complete options and the schema's `fields` the card draws
(never the full JSON `input_schema`); `quick_settings` contains at most four
defaults. The whole result stays under 40,000 characters, below the Claude CLI's
50,000-character limit for showing a tool result inline: when longer, the fields
are compacted as for `searchModels`, then options are dropped from the end with
`truncated: true`. Saving and running re-read the full schema. IDs below are
placeholders, not selectable models.

```json
{
  "status": "choose", "success": false,
  "price": {"currency": "USD", "unit": "item", "amount": null, "total": null, "status": "unknown"},
  "kind": "image",
  "options": [
    {"source": "fal", "account": "account-b", "worker": "worker-a", "model": "model-b", "options": {"size": "square"}, "kind": "image", "verified": true, "price": {"currency": "USD", "unit": "item", "amount": "0.05", "total": "0.05", "status": "estimated"}, "quick_settings": {"size": "square"}, "schema": null, "available": true, "reason": null, "label": "Same as last time"},
    {"source": "fal", "account": "account-a", "worker": "worker-a", "model": "model-a", "options": {"size": "square"}, "kind": "image", "verified": true, "price": {"currency": "USD", "unit": "item", "amount": "0.05", "total": "0.05", "status": "estimated"}, "quick_settings": {"size": "square"}, "schema": null, "available": true, "reason": null}
  ],
  "message": "The user sees these options as a choice card and can remember a pick. Do not list them again or pick for them; wait for their reply."
}
```

The `choose` result also carries a `message` telling the agent the user sees
a card and to wait for the reply. When the remembered choice is no longer
available (its account or model is gone, its worker is unreachable, or its
saved options are no longer declared), an interactive run returns `choose`
with `remembered_unavailable: true` instead of refusing. That happens only when the
saved options themselves no longer fit; options or a prompt supplied in the
call that the model rejects are refused with `reason: "invalid_request"`. When it has no known
price, an interactive run returns `choose` with `remembered_unpriced: true`,
so the user re-picks a priced option. An unattended run never submits an
unpriced remembered choice: it returns `status: "skipped"`,
`reason: "stored_choice_unpriced"` and a report saying the model has no known
price and where to pick another one.

The resolver takes a trusted `RunContext`: `remembered_choice`, `job_choice`,
`last_choice`, their per-kind maps `remembered_choices` and `last_choices`,
session identity and whether this is unattended. These are not agent-editable
tool arguments. A job choice takes precedence over a remembered choice. With
neither stored choice, an unattended run returns `status: "skipped"`,
`reason: "no_stored_choice"` and a plain-language report, even if an agent
supplies a source in its tool call. A result that ran the remembered choice has
`remembered: true`. If an unattended call names a source, account, model or worker
that differs from the remembered choice, it returns `status: "skipped"` and
`reason: "named_choice_differs_from_stored"` before any catalog lookup or submission.
The owner must select the named choice; tool arguments never replace the stored one.
A job's own stored choice is the owner's binding for that job: an unattended job run
uses it whatever source, account, model or worker the call names (declared options in
the call still apply, under the same price, confirmation and cap checks), and the
result has `job_choice: true`.
A matching named choice keeps the normal pricing, confirmation and daily-cap checks.

## Remembered choices

Choices are account preferences, in the same store as other per-account
preferences:

- `generation.choice.<kind>` (`image`, `video`, `audio`, `3d`): the remembered
  pick, `{source, account, worker, model, options, origin}`. `origin` is
  `card`, `settings`, `migrated` or `conversation` (saved through
  `generationPreferences`).
- `generation.lastChoice.<kind>`: the latest pick from a card, offered first as
  "Same as last time" but never run without asking.
- `generation.forgottenChoice.<kind>`: the remembered choice that "Ask me next
  time" dropped. It is offered as the last choice only while there is no real
  last pick, so a choice saved in Settings stays first on the next card. A
  real pick always comes first, whichever worker made it.
- `generation.choicesMigrated`: set once the saved Settings defaults were
  copied. A remembered choice is never overwritten by the migration.

`GET /api/v1/generation/choices` lists them; `PUT /api/v1/generation/choices/{kind}`
saves a pick (`remember: false` records only the last choice). An optional
`operation` query parameter (default: the kind's text operation) names what the
pick is for. A fal model whose inputs do not fit that operation's tool is a `422`
with the reason and nothing is saved; with `remember: true` it must also fit the
kind's text operation, which is the one that reuses remembered picks. Choices
saved without an operation keep loading and resolving as before. A pick is
remembered only when the server-side quote priced it; otherwise it is saved as
the last choice only, with `remembered: false` and a warning saying so. The save
response includes a server-side `price`, `priced`, `unattended_skip_reason` and a `warning` when the
choice cannot run unattended. An unpriced model reports `stored_choice_unpriced`.
An unavailable account/model or failed quote reports `stored_choice_unavailable`,
with the quote's error in `quote_error` and the warning. The optional quote has a
two-second timeout; a failed quote keeps the pick as the last choice. No price is inferred
for an unpriced model, and saving never reserves or submits a generation. Frontend
clients must display this warning after saving or remembering a pick: the chat
choice card, Settings, Default models and the automation editor show the fresh
price, or the warning and keep the card (or the job's picker) open so it stays
in view. A collapsed chat card still says unattended runs will skip the pick.
`DELETE /api/v1/generation/choices/{kind}` asks again next time.
`GET /api/v1/generation/options/{kind}` lists priced options across accounts
and `POST /api/v1/generation/quote` validates options against the model's
declared schema and prices them, with nothing reserved or submitted. Its optional
`operation` says what the pick is for: the file that operation's tool supplies is
priced with a stand-in. Settings,
Default models shows and changes the remembered choice per kind.

The chat choice card opens on the agent's recommended options and your saved or
last pick, so the common case is one click. It suggests only models the tool can
run as shown, checked by the rule that refuses a run. "Use this" works only for the
model you picked last: while that one is loading or cannot be used, nothing runs. **All models** opens the same
provider, then model, then options picker that Settings, Default models and the
automation job picker use. Pick a provider, search or page its models for the
operation the tool call needs, then set the model's declared options. The price
is quoted again with `/quote` as options change. Models without a known price
show "Unknown" with fal's reason; the remember, threshold and daily-limit rules
above apply unchanged.

## Confirmation contract

The threshold is **USD 0.10**. Either a per-item price or a batch total above
that threshold needs your approval. In a chat in the app, the regular permission
prompt asks you and the tool waits for your answer. A typed "yes" is an ordinary
message and approves nothing; if you decline, the tool returns `refused` with
`reason: "declined"` and nothing is charged. A caller with no prompt to show gets
this result instead, with no budget reserved and no provider called:

```json
{
  "status": "needs-confirmation", "success": false,
  "price": {"currency": "USD", "unit": "item", "amount": "0.25", "total": "0.25", "status": "estimated"},
  "kind": "image",
  "choice": {"source": "fal", "account": "account-a", "worker": "worker-a", "model": "model-a", "options": {"size": "square"}},
  "threshold_usd": "0.10", "confirmation_token": "<receipt>",
  "retry": {"source": "account-a", "model": "model-a", "worker": "worker-a", "options": {"size": "square"}, "confirmed": true, "confirmation_token": "<receipt>"}
}
```

Retry the same tool with the original prompt and the `retry` fields only after
the user approves. The receipt is one-use, expires after 15 minutes and is bound
to the session, prompt, kind, account (for fal, the one the key is for), worker, model, options and quote. It
survives rebuilding the tool server on the next turn. Changing any bound value
requires a new confirmation. A bare `confirmed: true` does not authorize spend.
An unattended run cannot approve its own spend: above the threshold it returns
`status: "skipped"`, `reason: "needs_confirmation"`, with no receipt or retry,
and it never accepts a receipt issued to an earlier interactive turn.

Every result has a `price` object. USD amounts are decimal strings, not floats.
`estimated` is not an invoice. `unknown` has null amounts, never zero. An unknown
price returns `refused` with `reason: "price_unavailable"`, even when confirmed;
`error` says why the price is missing and where a priced model is chosen: for an
unattended run that is a setting, or the job's own **Media generation** choice.
Every failed or unknown-outcome submission, local or on a peer, says "Do not
call again without the user's go-ahead." Expired unused receipts are deleted
when the next one is issued.

## Spending and worker protocol

A durable reservation applies the existing daily spending limit (Settings >
Usage) before submission. Reservations remain counted after errors, cancellations or unknown
outcomes, until the next day; they are conservative estimates, not invoices.
A run that would pass the limit returns `reason: "daily_cap"`. Its `error` gives
the estimate, what the day has used, when the limit resets (midnight in the
owner's time zone) and the setting: **Limit per day** in **Settings > Usage >
Spending**, on the founder when workers are networked. When a paired worker that
holds the account refuses the run itself, the result is `status: "failed"`
without that reason, and the same text is in `result.error`.
Networked generation reserves on the network founder so two account-holding
workers cannot independently spend the same generation budget. Spending by
coordination chats and the work they start is included using the existing
accounting rules.

Worker presence advertises `generation: 2` and `fal_estimates: 2`. A worker without
that `fal_estimates` knows only fal's base rates, or does not say which fal account gave a
price, so it runs no fal model for another
worker: the call is refused with "Update <worker> to run fal.ai models there." A worker that
holds the account runs a fal model only for a request that names the account it was approved for. Its
subscription accounts still work. Versioned catalog, prepare,
reservation, overrun accounting and execution use authenticated worker controls. An old
worker refuses with an update message; there is no fallback provider or replay
of an uncertain paid submission. A fal job can outlast the call that started it: see
[Long-running fal jobs](#long-running-fal-jobs). Native media and fal outputs are returned as
session-owned artifacts, not peer-local paths. Chat generation cannot read
local media outside chat uploads.

A fal option that takes a file or URL (`image_url`, `image_urls`, `mask_url`,
`mesh_url`, ...) also takes a local path or `file://` URL, at any depth in the
options. Chat calls name the plain path of an upload, not a `file://` URL. Up
to 10 MB of files per run travel inside the request; the rest are uploaded to
fal first, and an upload that has not finished when the job must be submitted is
stopped. A named file that does not exist is refused before anything is
submitted. A run returns the model's product first and its other files after
it: a 3D run returns the GLB before other formats, never a thumbnail in its
place. A tool that makes one kind also saves the extras, such as a video's last
frame or an edit's mask; the 3D tools link their model's other formats. A finished run is always a success. A file that cannot be downloaded, is over
100 MB or cannot be stored is returned by its saved path or by fal's own link, with a
`note` saying so. fal's links stop working after a while, so download the file soon. A reply of text or data alone is
shown whole, up to about 60,000 characters; beside files only its first 2,000 are shown.
A reply over 2,000 characters is also kept whole at `data_url` (under `reply`), and the chat links to it
(**Full reply**) wherever `data_truncated` says that it was cut.

## Current limits of this backend draft

Only verified subscription combinations from the native capability table and
the reviewed API-image records above are eligible. The exact SuperGrok video combination has a USD 0.02 estimate from
the verified native probe: 1 second, 480p, 16:9, silent. It is not a quote for
other settings or proof of a subscription quota debit. The result carries the
backend's actual reported cost when present, with price status `reported`.
Reported overruns increase the founder's accounting, even beyond the daily cap;
they never authorize another submission. Lower costs do not release the
conservative reservation. A provider-reported cost is not a verified invoice.

fal prices come from the account's pricing API. For models priced by rate, the shared model-schema service
normalizes capitalization, plurals and `per` unit labels. It resolves
item/request/generation counts, seconds or minutes (including multi-second billing
blocks) with declared duration units, characters or 1K-character/UTF-8-byte blocks
with known input length, and megapixels with
explicit dimensions or fal's documented `image_size` presets. An unresolved size
can use the largest allowed preset only when every enum option has known
dimensions. Fractional billing units round up for each output. A catalog-only
character price has unknown total until text is supplied. Unsupported units
(including tokens and compute time), unbounded dimensions or ambiguous
duration/count parameters refuse submission rather than guess. A duration's unit
counts only when it belongs to the field's own value: its name (`duration_seconds`),
units on its enum values (`"5s"`), a range of its values with a unit ("4 to 30s")
that bounds it, or a sentence about the field that names its unit ("Duration of
the video in seconds", "Clip length (seconds)"). Other mentions of seconds, such
as how long rendering takes, do not count. Conditional
pricing formulas are not inferred from arbitrary resolution names.

OpenAI/xAI API-key images run only with the exact reviewed record above, priced
from its output bound plus the prompt's text-input bound (`status: "estimated"`),
and count toward the daily cap like fal. OpenAI/xAI API video, audio and 3D
remain unavailable: this base's Default models schema endpoint is fal-only and no
other API media combination has a record. ChatGPT/SuperGrok image costs are not
reported by their native adapters. Their verified image route runs on the
account's ChatGPT or SuperGrok subscription login and carries no per-item
charge, so it is priced `status: "included"` with a zero amount. It runs
without confirmation and is not counted toward the daily cap: it adds USD 0
to the day's spending (only a day already past the cap refuses it, like every
other generation). An included price is never used as a substitute for an
unknown price. They also keep working through the Settings default and the
native plan tools above. ChatGPT
video and native audio/3D have no verified combinations.

## Editing, animating and extending media

`editImage`, `generateWithReference`, `imageToVideo`, `extendVideo`,
`audioToAudio` and `imageTo3D` pass the same guard as generating: the USD 0.10
threshold, your approval and the daily spending limit. They keep their own
handlers and run the model the call names, else the one chosen in Settings >
Default models. A remembered or last-used generation pick never changes it.

- The model you pick is the model that runs. Only a text model, which takes no
  file, gives way to its own version for files (`text-to-video` to
  `image-to-video`, `nano-banana-pro` to `nano-banana-pro/edit`), if fal has
  one. The price, the approval and the result name that version.
- Several references need a model that takes a list; a model for one image is
  refused with the reason. `generateWithReference` takes at most 14 images, or
  fewer where the model says so.
- The call that is priced is the call that is sent. An argument the tool does
  not take, or a length the model does not declare, is refused rather than
  dropped. A prompt for a model without a text input (an upscaler) is not sent.
  `imageToVideo` takes whole seconds and runs the next length the model offers,
  or its longest; the price is for that length. The approval and the result say
  when either happens.
  `imageToVideo` and `extendVideo` also take
  `negative_prompt`, which replaces a saved one.
- The approval shows every option that is sent, the model's defaults included,
  and that very request runs.
- Approval covers the contents of local source files. If one changes before the
  run starts, the run is refused and must be priced again. For a web address,
  approval covers the address only, not what it serves. Inline audio is shown as
  a short hash.
- The models chosen in Settings apply from your next message, also in a chat that
  is already open.
- A price that is not known behaves as it does for generating: refused, or run
  once with your approval when fal bills by usage.
- An unattended run uses only the model chosen in Settings and skips an edit
  above the threshold or without a price. Your permission mode still applies, so
  an unattended edit can also ask for permission first, as before.
- A failed or cancelled edit stays counted until the next day.
- Image edits set to your ChatGPT plan carry no charge, so they never ask for a
  price and do not count toward the limit.

Results use the generation envelope: `status`, `price` and `choice`, with the
tool's own output in `result`. An edit on the ChatGPT plan returns the tool's
output directly, without the envelope.

`imageTo3D` takes `topology`, `enable_pbr` and `target_polycount` only for a
model that declares them. They are part of the price and the approval; for any
other model they are refused before anything is submitted. A `prompt` goes to the
model's texture prompt when that is the only prompt it has, as with Meshy 7.5.

## Long-running fal jobs

fal charges for a job once it accepts it, however long it then takes. Every fal
job, from any of the tools above, is therefore stored as soon as fal confirms it
and followed until its files are saved, whatever happens to the call that started
it: a timeout, **Stop**, a closed chat or an app restart does not lose it. A job
is never submitted twice.

- A call waits up to 4 minutes after fal has the job. If the job is not done by
  then, the call returns `status: "submitted"` with `success: null`, a `message`
  and a `job`: `job_id`, `request_id`, `model`, `price`, `submitted_at` and
  `state`. The time you take to approve the price does not count.
- When the job ends, the chat gets a new turn that shows the result. After
  **Stop** the file is still saved, but the chat only gets a note. That is also
  so if **Stop** comes after the job ended and before that turn showed it.
- If a call is cut off before it could answer (an app restart, **Stop**) and the
  chat then makes the identical request, that call returns the job already paid
  for, without a new price approval. Asking once more after that starts another.
- A job another version of the app recorded cannot be compared like that. If one of
  the same kind (image, video, audio, 3D) was cut off and never shown in this chat,
  a call is `refused` once with `reason: "interrupted_job"`: nothing is submitted,
  no approval is used, and `jobs` and `error` name each such job, its model, options
  and state. After `getGeneration` has shown it, the same call runs. This happens
  after an update, or for an account on a worker with another version. Without
  `getGeneration`, a call is refused at most twice for each such job.
- `textTo3D` and `imageTo3D` accept `wait_for_completion: false`, which returns
  `submitted` right away. The result still comes by itself.
- **`getGeneration`** returns a job of this chat by `job_id` (or fal's request
  ID), in the same form as the tool that started it. `collected: true` marks a
  charge an earlier result already showed.
  Without an ID it lists the chat's jobs, 10 at most: first those that still run
  or were not shown yet, then the newest. It is free, needs no approval and
  never reads another chat's jobs. An agent whose list of allowed tools has a
  generation tool can use it too, unless it is denied.
- Trouble reaching fal, a missing key or a failed download is retried. If a
  finished file cannot be saved, the job stays `submitted` and `message` gives
  fal's own link to it; after an hour of retries it is `completed` with that link.
  Only fal's own answer that the job failed makes it `failed`, and only then does the
  result repeat fal's words; any other trouble is told as an HTTP status and the request ID. A reply of text or
  data alone is a result like any file. A finished job whose reply names the
  expected media but holds no file of it stays `submitted`, with its request ID,
  fal's links and the names of the result's fields. 48 hours after the job was submitted, or after an hour of failed
  downloads, the app stops looking on its own; `getGeneration` makes it look again for at
  least 10 minutes.
- If no confirmation came back while submitting, the result says it is not known
  whether the job runs. Look at your requests on fal.ai before trying again.
- A submitted job counts once toward the daily limit and the chat's API usage.
- A 3D result has the saved file in `file_path` and `output_url`, preferring GLB,
  the finished model before a copy from before its remesh, and fal's own links,
  which expire, in `model_url`, `model_urls` (every 3D format in the reply; one that only a
  rigged copy or a part has stands under that file's own name) and
  `thumbnail_url`.
- A file over 100 MB is saved but not copied into the chat: `note` says so and
  the result points to the saved file.

For a fal account on another worker, that worker runs and stores the job and this
one collects it (`generation_jobs: 1` in its presence). Through a worker on an
older version, video and 3D are refused before anything is priced or submitted,
and the error names the worker to update; images and audio are waited for as
before, at most 5 minutes.

Jobs stay on the worker they were started on. A chat therefore cannot move to
another worker while one of its jobs runs, or while a finished one has not been
shown in the chat: the move answers `409`, says which of the two it is and names the
`job_id`. Jobs
that failed, or that the app stopped looking for, do not hold the chat. They stay
behind, `getGeneration` on the new worker does not find them, and asking for the
same thing there starts and charges a new job. If a chat is deleted, its open jobs
are still saved to disk.
