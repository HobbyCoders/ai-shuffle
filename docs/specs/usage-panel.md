# Usage panel: behavior spec

The usage panel is the popover behind the composer's context ring on the
desktop (`frontend/src/lib/components/chat/UsagePopover.svelte`) and the
**Context and usage** page on the phone (in `ContextUsageBar.svelte`, which owns
the ring and builds the accounts both of them draw). About 12 past
sessions changed it one detail at a time with no written target. This file is
that target. **Where each figure comes from** (endpoints, credentials, polling
intervals, failure caching) is specified in
[`docs/provider-usage-sources.md`](../provider-usage-sources.md) and not
repeated here.

Change this spec first, then the code. A section marked **Known gap** is a
place where the code currently differs.

## Owner rules (apply to every row)

| Rule | Why |
| --- | --- |
| Headline numbers are **remaining** ("62% left", "$14.20 left"), never used or spent. | A used figure next to remaining figures was read wrong (Fable at 83% used looked like 83% left). |
| Usage stays visible in the app; the owner should never need a provider dashboard to know what is left. | Explicit owner requirement. Unofficial ChatGPT/Codex and SuperGrok polling stays on. |
| One account per provider. No multi-account switching UI. | The owner runs one account each. |
| An account's details show the windows/balances, one line saying when they were checked (or what to do) and a link to the provider's dashboard, no explanatory text blocks. | Long explanations were removed on request (2026-09-24). |
| On the desktop, a chat's context is never drawn as part of a provider's plan: its own surface, its own name ("This chat"), in every state. | An earlier design was rejected because the context looked like the provider's usage (2026-12-26). |
| Every reading says when it was checked ("Checked <age>"), so an old one is never silently current. | Prevents trusting an old number. |
| Nothing is estimated from this app's token costs. | Estimates live on the Stats card as "Estimated spend". |
| A plan without a 5-hour window (Claude Ultra, every ChatGPT Pro tier: `pro`, `prolite`) shows **no 5-hour row**: no "not reported yet" placeholder, and a reported 5-hour window whose reset has passed is hidden too. A **live** 5-hour window (reset still ahead) is still shown, because provider data beats the plan rule. It goes as soon as Claude Code reports the weekly window without a 5-hour one (Max upgraded to Ultra), on every device of the account. | Anthropic's Ultra has "No 5-hour limit for verified accounts" (newer accounts keep a temporary one until verified) and OpenAI says "Pro plans currently have no five-hour limit" ([claude.com/pricing](https://claude.com/pricing), [learn.chatgpt.com/docs/pricing](https://learn.chatgpt.com/docs/pricing), 2026-11-01). A permanent empty or stale 5-hour row was wrong for those plans. The provider sections in Settings > Usage (whose clock ticks while open, so a window that resets drops out) and the GetUsage tool follow the same rule; the tool applies the Claude plan only when the CLI status cache already holds it (no probe), and never deletes the cached reading. |

## Desktop layout

The answer comes first. The main screen has two parts, each on its own surface,
and everything else is one or two panes in.

| Part of the main screen | Shows | Opens |
| --- | --- | --- |
| The plan or key this chat runs on, under the provider's name | The figure left, large, with its window and reset. The 5-hour window leads (weekly on a plan without one), unless the weekly one is running lower. An API key shows its balance | That account's details |
| The other short window ("Week") | Its bar and figure | The same details |
| All accounts | The other account that is almost out ("Grok 8%, +1 more"), else one that needs sign-in, else how many there are | The account list |
| Context, "This chat", below on its own surface | How full it is and the tokens used of the window. When the next turn gets another window, a line says so | The parts of the window and the model |

The account that leads is the one that pays for the chat's next message, or the
panel says that is not known. It never shows another account's figure. The
phone's page and the warning on its status line follow the same rule:

- **Worker**: the one the chat runs on; for an unsent chat, the one picked in
  **Runs on**.
- **Model**: the one the request names (`modelToSend`, which the sender uses
  too). When it names none, another worker runs its own default, so the panel
  leads with that worker's name: "Not reported. Depends on <worker>'s default
  model".
- **Account**: the one the chat is pinned to. When that one is switched off, the
  active account of the same slot, as the worker runs it
  (`resolve_model_provider`; the model list names it in `account_ids`).
- **Antigravity quota**: the group named after the chat's model, else its
  family's (Gemini, or Claude and GPT). "No limit reported for <model>" when
  neither is clear. Elsewhere the account shows its Gemini weekly quota.

No two accounts read the same, also on **Hide** and **Show**. Two of one brand
and kind go by the names given to them in Settings ("Antigravity Work"). Where
that still matches another account, the key says so ("Antigravity Personal (API
key)").

When there is no figure to lead with because the chat's model belongs to no
listed account (or that account is hidden), the context leads and **All
accounts** takes the lower surface, so the two still never share one.

| Pane | Shows |
| --- | --- |
| Context | One segmented bar, a row per category with tokens and %, the model. An unknown window has tokens only and says where to set it |
| All accounts | Subscriptions, a rule, then API keys, this chat's own first in each, with each account's headline figure. "In this chat" marks the accounts this chat uses. Hidden accounts are at the end, as "Show <name>" |
| One account | Every reported window with its reset, the balance or extra credits, "Checked <age>", the dashboard link and **Hide** |

The panel always opens on its main screen. It is at most 308px wide and 330px
tall, and scrolls inside when the window leaves less.

## Phone layout

| Part | Collapsed | Expanded |
| --- | --- | --- |
| Context window (top) | One severity-colored bar with the total % | Segmented bar per category, rows with tokens and %, trailing model row |
| Another worker whose model is not known | "<worker>, Not reported. Depends on <worker>'s default model" in place of a chat's account | - |
| Claude subscription row | The 5-hour window's **remaining %** (weekly on a plan without a 5-hour window) | Every reported window (5-hour, weekly, weekly Opus/Sonnet, Fable) as "<n>% left" with reset countdowns |
| ChatGPT row | Weekly subscription window remaining | Windows plus extra credits only when the reported balance is > 0 (credits are not USD) |
| SuperGrok row | Subscription window remaining | Windows and plan |
| OpenRouter row | Account credit left. The key's own row instead when there is no account balance, the key was refused or its limit is lower: one row for the two | Same, plus the dashboard link |
| fal.ai row | Credit balance left | Same, plus the dashboard link |
| OpenAI API key | "—" (no meter: credit needs a Platform session or Admin key) | "Credit balance is shown only on the OpenAI Platform" and the link to its Usage page |

### Subscriptions and API keys groups

On the phone, below the context window, the rows sit in two collapsible groups,
**Subscriptions** (plans: Claude, ChatGPT, SuperGrok, Kimi Code, ...) then
**API keys** (pay as you go: Claude API, OpenAI, OpenRouter, fal.ai, ...).
A group
starts collapsed, and its open state is remembered like a row's.

A collapsed group shows only what **the current chat** uses, so the panel stays
short:

| Group | Collapsed shows | Empty when |
| --- | --- | --- |
| Subscriptions | The plan the chat runs on, named, with the figure the desktop leads with and its window ("Claude · 5-hour 72% left") | The chat runs on an API key, or its account is not known |
| API keys | The API key the chat runs on; otherwise the paid API its tools last billed (fal.ai after generating an image, an OpenAI or xAI key after an image on that key), named, with that row's headline | The chat used no paid API |

Once 10% or less is left (before rounding) of a quota this chat's model spends, that quota leads,
in the group and in the row: the lowest one, so the page says what the status
line said ("Plan 6% left"). These are the 5-hour and weekly windows, Claude's
weekly limit for the chat's own model (Opus, Sonnet or Fable), and the model's
own group in an Antigravity account. `lowQuota` and `planWarning` in
`usage-account.ts` are the one rule for both.

The paid API a chat's tools billed is read from the chat's own tool results:
the generation tools' result names the source and account it ran on; plan
sources (ChatGPT, SuperGrok) are not paid APIs. Inside an open group the
chat's own account carries a neutral "in use" tag.

The collapsed value of a multi-window row is the window a session most often
hits first (5-hour for Claude), **not** the minimum of all windows (fixed in
#1688). On a plan without a 5-hour window (above) the collapsed value never
uses a hidden 5-hour window: Claude falls back to the weekly (all models)
window, then the smallest remaining one; ChatGPT to its least remaining
window (the weekly one).

Which plan an install is on: Claude's comes from this install's own CLI
sign-in (`claude auth status`, see the sources doc), so the plan rule applies
to the self install's Claude section and to another device's section when that
device reports the same Claude account key (the same subscription, whose
windows the panel merges). A device on another account, or one with no account
key, keeps every row. ChatGPT's comes from the provider's own `plan_type`. An
unknown plan keeps every row.

Settings > Usage draws the same Claude windows as the panel's row for this
install: the newest reading from any device on the account, updated live. The
two never read different sources; Settings shows them as used, the panel as
remaining.

## Interaction

| Control | Desktop | Mobile |
| --- | --- | --- |
| Open panel | Click the ring | Tap the ring |
| Move around | Click a line to open its pane, the pane's title to go back. Focus follows, and returns to the line | Tap a group or row header to expand it |
| Close | Escape (focus returns to the ring), or click outside | Leave the page |
| Hide an account | **Hide** in its details | Eye-off icon on its row |
| Restore a hidden account | "Show <name>" at the end of All accounts | "Hidden providers (n)" at the bottom |
| Refresh | Opening the panel requests a refresh, rate-limited by the cooldowns in the sources doc. While it is open, the end of a turn reads the worker's saved figures again | Same. On the phone the end of each turn on a provider's account reads them once, open or not, for the status line |
| Motion | The panel grows from the ring, a pane slides in and the height follows; none with reduced motion | Bars move to a new value; none with reduced motion |

Hidden accounts, and what the phone's page has expanded, are account-synced
preferences (`expansion-preferences`), so every device shows the same set.

## States

| State | What the account shows |
| --- | --- |
| Any reading | Values + "Checked <age>" |
| Reset time has passed without a new report | The window as full again (100% left), with "reset, waiting for a new report" (phone: "reset · awaiting next report") in place of a countdown. A limited key's old dollars go with it, in the figure and the details |
| Source refused the credential | "Key refused" for a saved key ("Access refused" for a sign-in) in place of the figure, even after good readings; retried only after the credential changes. An older figure stays in the details only, as "Last reading 3d ago: $14.20 left" |
| OpenRouter refused the chat's key, but a management key still reads the account | The key leads with "Key refused". The desktop lists the balance as its own account ("OpenRouter Account"); the phone drops it. Both also lead with the key when its own limit is lower than the balance, in dollars; once that limit has started over, with its percentage |
| The chat runs on another worker and no model is known for it | "Not reported. Depends on <worker>'s default model" |
| The chat runs on another worker that has reported nothing | Claude: "No reading yet. Not reported from <worker> yet". An Antigravity Google sign-in: "Not reported", because each worker keeps its own; a key is the same account on every worker and keeps its reading |
| No data yet (Claude before the first run) | "No reading yet. Appears after the next Claude turn"; its windows as "not reported yet" |
| Provider not configured | Row absent |

## Known gaps

- **Claude usage between sessions**: Claude figures update only from a running
  CLI's rate-limit events, so usage spent in claude.ai or another tool shows up
  after the next agent turn. There is no polled Claude source by design.
- **Anthropic API key headers** are not collected yet
  (`anthropic_headers` in the sources doc).
- **Visual regression coverage**: `frontend/tests/visual-regression.mjs
  usage-rows` renders the provider rows fixture at desktop, phone and Z Fold 6
  widths; run it before and after any change to this panel.
