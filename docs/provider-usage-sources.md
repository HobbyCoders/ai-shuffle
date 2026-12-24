# Provider usage sources

Source review: 2026-10-19. This describes the implemented readers and their
limits. An endpoint returning a successful response does not establish support
for a third-party integration or permission under a subscription's terms.

## Capability registry

Every source is defined once in `app/core/usage_sources.py`. Each entry names
the endpoint, the credential, the scope, whether the data is read passively or
polled, the minimum interval, the failure policy and the provider dashboard
where the owner can compare the figure. The poller takes its jobs from the
registry, and every polled request goes through a guard that refuses URLs the
registry does not list. There is no fallback to dashboard-internal or alpha
billing endpoints beyond the ones listed: a figure no source can report is shown
as unavailable, with the dashboard link.

The usage API (`GET /api/v1/usage/limits`) returns the registry entry with each
provider row (`source_info`) and with the local Claude reading
(`claude_source`). Rows also carry `last_success_at` and `last_attempt_at`; a
failed attempt moves only the second. `cooldown_until` is the earliest time a
refresh will request that provider again. The usage popover shows the dashboard
link and, once a reading is stale, when it was last updated and when the next
check can run. If the cached rows cannot be read, `providers` is null and the
popover keeps the rows it already shows.

### Matrix

| Source id | Endpoint | Credential | Scope | Measures | Collection / minimum interval | Support label | Dashboard |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `anthropic_headers` | `anthropic-ratelimit-*` response headers | Anthropic API key | Organization | Request/token rate limits | Passive; **not wired yet** | Response metadata | [Limits](https://console.anthropic.com/settings/limits) |
| `openai_headers` | `x-ratelimit-*` response headers | OpenAI API key | Project | Request/token rate limits | Passive; stored, hidden in the popover | Response metadata | [Limits](https://platform.openai.com/settings/organization/limits) |
| `compatible_headers` | `x-ratelimit-*` from xAI and custom OpenAI-compatible hosts | Provider API key | API key | Request/token rate limits | Passive; stored, hidden | Response metadata | [xAI console](https://console.x.ai/) |
| `codex_headers` | `x-codex-*` headers on Codex inference responses | ChatGPT sign-in | Subscription | Subscription allowance | Passive; stored, hidden in the popover | Unofficial, subscription-specific | [Codex usage](https://chatgpt.com/codex/settings/usage) |
| `codex_usage` | `GET https://chatgpt.com/backend-api/wham/usage` | ChatGPT sign-in used for Codex inference | Subscription | Subscription allowance and plan | Polled on demand, 300 s | Unofficial, subscription-specific | [Codex usage](https://chatgpt.com/codex/settings/usage) |
| `xai_management` | `GET /v1/api-key` on api.x.ai; `prepaid/balance` and `postpaid/invoice/preview` on management-api.x.ai | Inference key for team resolution; network-synced, encrypted management key for billing | Team | Prepaid remaining USD, cycle usage, spending limit | Polled on demand, 300 s | Documented API | [xAI console](https://console.x.ai/) |
| `openrouter_key` | `GET {provider host}/api/v1/key` | OpenRouter model key | API key | Provider-reported spend and limit of that key | Polled on demand, 300 s | Documented API | [Keys](https://openrouter.ai/settings/keys) |
| `openrouter_credits` | `GET https://openrouter.ai/api/v1/credits` | Existing model key; an already-saved legacy management key is preserved | Account | Provider-reported credit balance | Polled on demand, 300 s | Documented API | [Credits](https://openrouter.ai/settings/credits) |
| `fal_billing` | `GET https://rest.alpha.fal.ai/billing/user_balance` | fal.ai API key (the media tools key: saved, or `FAL_KEY` / `FAL_API_KEY`) | Account | Provider-reported credit balance | Polled on demand, 300 s | Undocumented endpoint | [Billing](https://fal.ai/dashboard/billing) |
| `claude_rate_limit_events` | Rate-limit events from the running Claude Code session | None beyond the session | Subscription | Subscription allowance (one window at a time) | Passive | Response metadata | [Usage](https://claude.ai/settings/usage) |
| `grok_subscription` | `GET https://cli-chat-proxy.grok.com/v1/billing?format=credits` and `/v1/settings` | SuperGrok sign-in (Grok CLI OAuth) | Subscription | Subscription allowance and plan | Polled on demand, 300 s per endpoint | Unofficial, subscription-specific | [Grok](https://grok.com/) |
| `antigravity_usage` | The agent's own `agy -p /usage --output-format json` (no HTTP request by the app) | The Antigravity agent's sign-in or Gemini key on this worker; the app never reads it | Subscription | Subscription allowance (model quota windows) | On demand only (usage popover refresh), never on the background poll | Undocumented endpoint (the JSON shape is not documented) | [Antigravity FAQ](https://antigravity.google/docs/faq) |
| `kimi_balance` | `GET https://api.moonshot.ai/v1/users/me/balance` | Kimi API platform key (the inference key) | Account | Available balance in USD (cash plus vouchers) | Polled on demand, 300 s | Documented API | [Account](https://platform.kimi.ai/console/account) |
| `minimax_plan` | `GET https://www.minimax.io/v1/token_plan/remains` | MiniMax M Plan key (the inference key) | Subscription | 5-hour and weekly text-model windows, as percent remaining | Polled on demand, 300 s | Documented API | [Usage](https://platform.minimax.io/console/usage) |

`antigravity_usage` runs Google's own binary in the row's private home, only when
the usage popover refreshes, at most once every 30 s. A background pass (a plain
read, a sync arrival) never reads it and does not hold back the popover's read:
a popover refresh that finds one running gets its own pass right after it. The
signed-in reply reported in #1752 groups model quotas under
`command.data.groups[].buckets[]`. Each valid weekly or 5-hour bucket supplies
its own ID, remaining fraction and reset time. An unrecognized reply, a timeout
or a signed-out agent records `unavailable` with the dashboard link. Per-turn tokens and cost come only from what ACP reports in a
turn; nothing is estimated.

What each source cannot report is listed with it in the registry (for example,
the OpenRouter key endpoint has no account balance). The popover shows these as "Not reported by
this source" next to the dashboard link.

Intervals are application limits, not provider-approved rate guarantees.

Google Gemini API-key rows have no source: Google documents no rate-limit
response headers and no key usage or balance endpoint for AI Studio keys
(checked 2026-11-11). Their turns still record tokens and estimated cost.

## Remaining-first panel and setup

The panel headlines remaining balances, never lifetime spending. OpenRouter
reads its account ledger using the already-configured model key on the pinned
HTTPS official host. A live read on the configured account returned HTTP 200
with that key on 2026-09-30; other keys may be refused. Refusals pause that
capability until its credential changes. Key spending limits remain a separately
labeled fallback ("left on this key"), not account credit. An account balance
suppresses the duplicate key-spend section. Credential rotation/removal or a
provider origin change hides an old model-key account snapshot and prevents
in-flight observations from publishing it.

ChatGPT shows weekly subscription allowance plus extra credits only when their
reported finite balance is greater than zero. Those credits are **not USD** and
are unrelated to OpenAI API prepaid billing. They appear in the ChatGPT row's
expanded details, not on its collapsed header.

OpenAI API credit and organization spend are not collected or displayed. No
Platform session, organization Admin key or entered balance is configured.
An OpenAI Platform key (provider type `openai` on `api.openai.com`) still gets
its own section among the API accounts, like the Claude API key: it says
"Credit balance is shown only on the OpenAI Platform" and links to the Platform
[Usage page](https://platform.openai.com/usage) (link kind `openai_api`).
ChatGPT/Codex subscription usage and banked resets are separate and unchanged.

The `xai_management` source resolves the team using the inference key and reads
prepaid balance and invoice preview using a separate management key. Billing
keys sync encrypted across the network. Trusted workers can fetch credit while
the network founder's usage budget is reachable; other workers defer new requests
while it is offline. The budget permits roughly one request per credential and
endpoint every 300–330 seconds. Inference rotation or disable invalidates readings
but preserves access. Explicit disconnect propagates removal; old peers' missing
fields do not clear newer peers' keys. Backup-only installation bindings are not
published or used until authenticated sync establishes local trust.
See [setup and endpoint details](content/api-reference/model-providers.md#provider-reported-api-balances).

The xAI balance headlines remaining credit, source and fetched time. Expired,
failed or stale readings expose no current amount. Ten-minute freshness covers
the five-minute polling interval plus jitter. Opening status or pressing Refresh
requests a poll (30-second forced-refresh cooldown; endpoint budgets still apply).
Optional invoice failures do not hide prepaid credit; deferred invoices retain
previous optional values and error states. An xAI key on api.x.ai with no balance
row (no management key saved) is listed instead as a link to the
[xAI console](https://console.x.ai/) (link kind `xai_api`), so a chat whose
media tools billed it can still name it. Any balance row, pending or read,
replaces the link.

fal.ai reads its balance with the ordinary fal.ai API key the media tools use.
fal's documented billing API (`api.fal.ai/v1/account/billing`) needs a separate
Admin key, so the registry lists the `rest.alpha.fal.ai/billing/user_balance`
endpoint that accepts the ordinary key, labeled "Undocumented endpoint". The
separate fal Admin billing key and its settings were removed; an upgrade
deletes a stored one. When no key is saved, the poller uses `FAL_KEY` or
`FAL_API_KEY` from the environment, the same fallback the media tools use. A
saved key always wins. The cached balance records a digest of the environment
key (never the key), so a changed or removed environment key hides it.

Claude usage is still read passively from Claude Code's own live usage
reports; refresh cannot fetch usage spent outside a running CLI session. The
reset controls described under [Claude resets](#claude-resets) are the one
place the app reads the CLI's sign-in, and they do not feed the usage meters.
Old readings are labeled "Last reported" with their age, on Claude and on every
provider row. A passed reset does not prove
100% remains: the panel retains the last reported percentage and says it awaits
a new report. Compare the provider dashboard for exact idle/external usage.
No browser scraping or challenge bypass is used.

The ChatGPT snapshot has both a passive and a polled writer. `codex_headers` and
`codex_usage` describe the same ChatGPT subscription windows, and the header
capture is free, so it keeps writing whenever a Codex turn runs. The polled
source is the one the row is labeled with, because only a poll bounds how stale
the reading can get: an allowance spent in the ChatGPT web client, in the Codex
CLI or on another worker, or a window that rolled over while the app sat idle,
reaches the panel on the next poll rather than on the next turn. A poll is
skipped when the snapshot was already refreshed inside the interval, so an
actively used account rarely costs a request. A poll that returns no usable
window leaves the previous windows in place instead of erasing them.

Banked reset-credit inventories for Codex and SuperGrok are read only when the
owner opens that settings panel. They are not usage readings and are not in the
registry.

### Four kinds of figures

The registry labels every reading with one of four measures, and the UI keeps
them apart:

- **Request/token rate limits**: short-term headroom from response headers.
- **Subscription allowance**: plan windows (Claude, ChatGPT/Codex, SuperGrok).
- **Provider-reported spend**: spend the provider reports for an organization
  or key.
- **Provider-reported credit balance**: remaining purchased credit.

App-local cost figures (token counts multiplied by catalog prices) are a fifth
measure, labeled "Estimated spend" and "app estimate" in Stats.

### Subscription-specific endpoints

`grok_subscription`, `codex_headers` and `codex_usage` are labeled
"Unofficial, subscription-specific" in the registry, the API and the popover.
They are used by the providers' own subscription clients and are not published
as third-party APIs. The app reads them only for the account the owner signed
in. The label describes the source; it is not a statement about support or
terms. The support review for these readers remains open in #1387.

## Failure policy and negative caching

Polled requests share the durable, cross-worker budget described in
[request budgets](network/usage-budgets.md). On top of that, a refused
capability is cached per credential revision:

- 401 and 403 are recorded as `billing_access_denied`; 405, 410 and 501 as
  `unsupported`. The snapshot stores a digest of the source, credential and
  credential revision (never the credential).
- While the digest matches, the poller skips that capability entirely: no
  budget claim, no peer round trip and no upstream request.
- Replacing or re-saving the credential changes the digest. The fal.ai API key
  and OpenRouter management keys use the stored setting revision (a fal.ai key
  from the environment uses a digest of that key); the OpenAI Admin
  key is re-encrypted on every save; OAuth tokens change on refresh or sign-in.
  The next poll probes again.
- 404, 429, 5xx and timeouts are not negative-cached. They back off
  exponentially to one hour and honor `Retry-After`. A timeout is recorded
  on the row as `timeout`, next to its last successful reading.

A refusal is remembered for as long as the credential revision lasts, not for a
fixed time. A timed expiry would re-probe a revoked key several times an hour.
To retry after granting access, re-save the credential.

### Refresh cooldown

Opening the popover asks for a forced refresh (`refresh=true`). A forced
refresh skips the monitor's 300 s spacing, but it cannot bypass any of these
limits:

- A worker starts at most one poll pass every 30 s. Inside that window the API
  returns the cached rows with `cooldown_until`. The popover's own refresh is
  timed from the last popover pass instead, because only that pass reads the
  on-demand sources (Antigravity); the per-snapshot rule below still keeps it
  from re-reading anything a background pass just read.
- A pass skips any provider whose snapshot was written or attempted in the last
  30 s. This applies to every worker that shares the database. It needs no
  budget claim and no round trip to the coordinator. The snapshot timestamp is
  the point where workers coordinate.
- The per-credential request budget still limits upstream requests to one per
  endpoint interval (300 s, or 900 s for OpenAI Admin). If several workers
  claim at the same moment, one request is made and the others are deferred.
- Refreshes started by saving a credential have no cooldown, so a new key is
  probed at once.

On the Claude side, `refresh=true` re-persists and re-broadcasts the in-memory
windows at most once per 30 s. It never makes a request.

The last successful reading is kept after a failure, and the API reports the
failure time separately from the last success.

### Banked resets

When a Codex or SuperGrok banked reset is consumed with outcome `reset`, the
windows it refilled are marked refilled in that provider's snapshot: 0% used,
no reset time. They are picked in one ordered rule:

1. Candidates: the snapshot's windows with a usage reading. For SuperGrok only
   the weekly window (a reset never refills a product meter). Never a 5-hour
   window whose reset has passed (retired on a plan without one). A weekly
   window whose cached reset has passed stays a candidate: the period after it
   may have been used up before the reset.
2. Rank them: 100% used and up, then shown as 100% (99.5 to 99.9), then the
   rest. Within each, live readings come before ones whose reset has passed
   (an expired weekly reading may have rolled over on its own).
3. Take whole ranks in that order while each fits in the response's
   `windows_reset` count, and stop at the first rank larger than what is left:
   the count cannot single out which of its windows was reset (two live
   windows at 100% with a count of 1 refill nothing). Without a count, every
   window shown as 100% is taken.

The snapshot is dated to the reset so an older reading cannot replace it, and
the Settings page that used the reset reloads usage for its panel and the usage
popover. For 15 minutes on that worker, a reading that still shows a refilled
window type full, whatever reset time it carries or lacks, is stored with the
refill instead (or with the provider's latest reading of the new window): a
response already in flight, or the provider repeating the old window for a
moment. A fresh window is not used up within that time. The new window's reset
time appears with the next observation: Codex headers on the next inference,
or the next budgeted poll. A snapshot holding windows the guard supplied is
flagged and is not shared with paired workers, which have no guard; the
provider's own reading of the new window is shared as usual. Paired workers
keep their own reading until then. Other outcomes leave usage as it is. The
reset does not shorten the SuperGrok request budget.

## Claude usage

AI Shuffle calls no Claude usage or profile endpoint for the meters. The only
Claude usage source is
`claude_rate_limit_events`: the rate-limit events the running CLI reports in
its own output stream. Each event refines one window, so the popover shows
only the windows the CLI has reported, and nothing before the first agent run.
Each window carries its own `observed_at`. A window the CLI last reported long
ago still counts as stale when a newer event has refreshed another window.
A 5-hour window is dropped when a newer report from AI Shuffle's Claude Code
mod has the weekly window without it: the plan no longer has one.
A report from a Claude Code process started before a sign-in switch is ignored:
it describes the previous account.
The popover links to the user's own usage page,
[claude.ai/settings/usage](https://claude.ai/settings/usage), for the full
picture. Snapshots carry no Claude account identity or plan.

### Claude plan

The plan comes from the CLI's own `claude auth status`, never from a token
or an Anthropic endpoint. Its JSON form reports `subscriptionType`, which is
`max` for both Max and Ultra (CLI 2.1.316), so for a claude.ai sign-in the
probe also runs `claude auth status --text` and takes the tier from its
`Login method: Claude <Tier> account` line (`ultra`, `max`, `pro`). A text
probe that fails or prints another shape leaves the JSON `subscriptionType`.
Both runs share the status cache (a minute while signed in). The usage panel
uses the plan to leave out the 5-hour row on Ultra
([usage-panel spec](specs/usage-panel.md)). GetUsage's cache-only host
payload carries it as `claude_plan` only when the status cache already holds
it (`claude_cli_status.peek()`); a tool read never starts a probe.

### Resets used by an agent

`UseUsageReset` (`app/core/agent_usage_reset.py`) lets an agent spend one
Claude, ChatGPT/Codex or SuperGrok reset through the same claims Settings uses.
The host enforces both owner rules: a limit the reset clears has less than 10%
left, and the owner's own message asked for it (else the owner is asked on a
prompt). Usage is read from the provider for that call, with the sign-in the
claim uses, outside the polling budget (`provider_usage.read_subscription_now`;
for Claude, the reset status response carries it). Stored readings do not count.

### Claude resets

Claude offers two reset programs, shown in the Claude subscription's section
of Settings > Usage for the owner while the CLI is signed in:

- **Banked resets** (program `cedar_ember`): grants, each with a count of
  resets left and a use-by date. A grant is one of four kinds: a weekly reset
  (clears the weekly limits), a 5-hour reset, a full reset (both), or a Fable
  reset, which refills the Fable allowance and gives back what Fable used on
  the weekly limit without resetting the whole week. The kind is the grant's
  `type`, except that a grant with `gives_back_weekly` is a Fable reset
  whatever type it declares, as the CLI groups them.
- **The 5-hour reset** (program `juniper_tide`): clears the current 5-hour
  window a set number of times a week, only at the 5-hour limit. It counts
  against the weekly limit.

The CLI's own `/limit-reset` command is interactive only: it has no headless
or control-request form (checked on CLI 2.1.337), so the app cannot ask the
CLI to list or use a reset. The app makes the CLI's two calls itself instead.

The worker routes are `GET /api/v1/usage/claude/resets` (both programs),
`POST /api/v1/usage/claude/resets/weekly` with `grant_id` and
`idempotency_key` (any banked grant, whatever its kind), and
`POST /api/v1/usage/claude/resets/session`. Upstream, status comes from
`GET https://api.anthropic.com/api/oauth/usage` and claims go to
`POST https://api.anthropic.com/api/organizations/{org}/reset_rate_limits`,
the same calls the Claude Code CLI makes. These endpoints are unofficial and
subscription-specific, like the Codex and SuperGrok reset readers.

Credential policy:

- The organization ID comes from `claude auth status` and stays on the worker.
- The access token is read from the CLI's own credentials file only when the
  owner opens Settings > Usage, presses refresh, or confirms a reset. It is never
  refreshed, written, cached, logged or returned to the browser, and it is
  sent only to `api.anthropic.com`.
- An agent preview (the browser tools' preview cookie) is refused on all three
  routes before the CLI is asked anything, so it cannot make the worker read
  the token.
- The token is read from the folder the status probe verified: the one the CLI
  names, else the one the probe ran against. With several saved sign-ins the
  worker's own folder may be another account's, so there is no fallback to it.
- Only the CLI's own stored Claude account sign-in counts. When the CLI is
  signed in another way (a `CLAUDE_CODE_OAUTH_TOKEN` in the worker's
  environment, an API key helper, a third-party provider, or an older CLI
  that does not say), the status names no folder and the routes answer 409:
  the file in the folder could belong to a different account.
- Every reset request asks the CLI for its sign-in afresh instead of using the
  cached status, so the account, the folder and the organization all describe
  the sign-in on disk at that moment.
- The status answer names the sign-in it was read with: its email, its
  organization's name, and an account key (the same opaque hash of the
  organization ID and the email that usage rows carry). The page names that
  account on Use and in the confirm, adding the organization when its name
  says more than the email, and closes an open confirm when a refresh lists
  another account's resets. A claim sends the key back; when the CLI is
  signed in to another account by then, or to another organization under the
  same email, the worker answers 409 before reading the token. Two accounts
  can hold a grant with the same id, so without this a claim could spend the
  other account's reset.
- After a reset the refilled windows are saved under the account that used
  it. While this device still holds readings from a previous sign-in (after a
  switch, until the CLI reports the new account's usage), the reset leaves
  the meters alone rather than save those readings under the new account.
- An expired or missing token answers 409 with "run a Claude turn", which lets
  the CLI refresh its own sign-in. On macOS the CLI keeps its token in the
  Keychain, which the app does not read, so resets are unavailable there.
- `tests/core/test_claude_cli_no_token_access.py` fails if any other module
  names the credentials file, the token or those endpoints, and if any module
  but the usage API module calls the token reader.

An earlier version of these controls was removed because Anthropic's terms
restrict third-party apps collecting or intermediating Claude.ai sign-in
tokens. They were restored on the owner's decision with the policy above;
whether Anthropic supports this use is not established (see
[Documentation and remaining acceptance](#documentation-and-remaining-acceptance)).

A claim's answer counts only when it says that a reset was used or that none
was. Any other answer (no reply, an unreadable body, a `result` the app does
not know, a refusal with a `reason` it does not know, `unavailable` without a
`reason`) is a 502 that says the reset may or may not have been used, and an
agent's claim keeps the owner's message spent. The ChatGPT and SuperGrok credit
claims follow the same rule, and so does Settings when its own connection to the
worker fails during a claim.

A banked claim reuses its idempotency key on retry, so an ambiguous failure
cannot spend a second reset. After a successful reset the app refills only the
windows the panel already shows, and the next CLI report replaces them.

### Claude API key

The saved Anthropic API key is its own provider ("Claude · API", the built-in
`claude-api` row), so the usage popover gives it its own section after the
subscription's, among the API accounts by name. It has no meter. Anthropic shows the
organization's prepaid credit balance only on the Claude Console
[Billing page](https://platform.claude.com/settings/billing). No API returns
it, and the Admin API cost report needs a separate `sk-ant-admin` key and
reports spend, not credit left. The section says "Credit balance is shown only
in the Claude Console" and links to that page (link kind `claude_api`). Per-turn
cost is still recorded from responses.

## Kimi, MiniMax and OpenCode keys

These native Messages rows record per-turn tokens (input, output, cache read
and cache write) from the vendor's `message_delta` usage, which carries the
whole block; MiniMax's `message_start` holds placeholder counts, so the final
delta replaces them. Cost is estimated from the vendor's list price where one
is published (Kimi API and MiniMax API keys) and stays unknown otherwise.
OpenCode Console keys record the dollars OpenCode reports charging in
`usage.cost`; a cost OpenCode marks as estimated (bring-your-own-key) is shown
as estimated. Subscription keys (Kimi Code, MiniMax M Plan, OpenCode Go) never
record cash spend.

| Row | Meter |
| --- | --- |
| Kimi API (pay as you go) | `kimi_balance`: the documented balance endpoint, on keys from the international platform (`api.moonshot.ai`). A key from another Kimi platform or a custom endpoint shows no meter. |
| Kimi Code membership | None: Kimi documents no quota API. Compare on [My Quota](https://www.kimi.com/membership/subscription?tab=quota) or the [Kimi Code console](https://www.kimi.com/code/console). |
| MiniMax M Plan | `minimax_plan`: the remaining-quota endpoint the M Plan FAQ documents. Only the stated remaining percentage is read; the usage counts change meaning between response versions and are ignored. |
| MiniMax API (pay as you go) | None: no documented balance API. Compare on [Balance](https://platform.minimax.io/user-center/payment/balance). |
| OpenCode Console and OpenCode Go | None: OpenCode documents no balance or Go usage API. Per-turn cost is recorded from responses; compare on the [OpenCode console](https://opencode.ai/console). |

The four rows marked None are never polled and store no snapshot. On their
default endpoint `usage_sources.USAGE_LINKS` names the kind, a one-line note
and the vendor page above (My Quota for Kimi Code); `/usage/limits` lists the
enabled ones in `usage_links`, and the usage popover shows each as a section
with that line and a Dashboard link. A custom endpoint gets no section.

A refused key (HTTP 401 or 403, or MiniMax business codes 1004 and 2049) is
not probed again until the key changes. Response bodies are never logged or
stored.

## OpenRouter setup and account separation

Under an enabled official OpenRouter provider, Account credits accepts a separate
management key. The key is encrypted, write-only through the API, and excluded
from worker-to-worker settings synchronization. Only the fixed official credits
URL receives it; model requests continue using the model key. Custom provider
hosts cannot configure this reader.

OpenRouter documents the management credential requirement for the
[credits endpoint](https://openrouter.ai/docs/api/api-reference/credits/get-remaining-credits).
Its [management-key documentation](https://openrouter.ai/docs/guides/overview/auth/management-api-keys)
also describes key creation, editing and deletion powers. The settings form
discloses these broader permissions; this integration only reads credits.
Management keys cannot be used for model completions.

The configured management key determines the observed account. The credits
response does not provide an account ID to compare against the model key, so the
app does not verify that the two keys belong to the same account. Configure the
intended account's key and compare the result with its official dashboard.
The usage popover keeps the model key's spend/limit and the management account's
credit ledger in separate rows with source and scope labels. Legacy combined
snapshots no longer expose account credit on the model-key row.

Replacing or removing a management key invalidates its cached account balance
in the same transaction. In-flight observations must still match the credential
revision and an enabled official provider before writing. Provider removal
deletes its local management credential and snapshot. A failed observation keeps
only the last successful reading for the same credential; it cannot carry a
previous account's balance into a replacement account. No app-local token-cost
estimate is presented as a provider-reported account balance.

## Documentation and remaining acceptance

The [OpenAI organization usage reference](https://developers.openai.com/api/reference/python/resources/admin/subresources/organization/subresources/usage)
covers its Admin-key reader. That reader has a different scope; a working
inference key does not establish access to the administration API. fal's
balance endpoint for the ordinary key is undocumented and may change without
notice; a refusal is shown as unavailable rather than as a zero balance.

The [Claude Code authentication guidance](https://code.claude.com/docs/en/legal-and-compliance)
distinguishes an end user's login in the unmodified native client from collecting
or intermediating subscription OAuth credentials in a third-party app, which is
why the app has no Claude usage reader of its own. The reset controls read the
CLI's token on the owner's own worker, on demand, and never store or refresh
it; whether that use is supported is part of the same open review (#1387). xAI's [documented management billing API](https://docs.x.ai/developers/rest-api-reference/management/billing)
does not establish support for the existing SuperGrok proxy endpoints. Those
readers are labeled unofficial and subscription-specific; deciding their
supported replacement or default behavior remains part of issue #1387.

Fixture tests cover the registry, credential isolation, denied access,
replacement, deletion, late responses and malformed ledgers, and count upstream
requests at the HTTP transport. Live acceptance still requires configuring the
owner's credentials through the private settings form, comparing each
capability with the dashboard linked above, and observing refresh and
revocation behavior across deployed workers. Do not paste credentials into an
issue or test fixture. This document does not claim that live acceptance or the
subscription support review is complete.
