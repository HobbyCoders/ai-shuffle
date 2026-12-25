# Phone chat controls: split by question

Status: built. This is the design as it shipped. "Today" below means the phone composer before this change.
The design was first drawn as a tappable mockup; where a number below says it was measured in the mockup, it was measured there and not again on the build. The mockup is not in the repo: the app is the reference now, and `mobile/tests/chat-controls.html` renders the real components in every state for review.

## The problem

On a phone, the composer has a quick bar and a context line, and both lead to one full-height sheet called **Chat controls** (`MobileComposerControlsSheet.svelte`). That sheet holds five unrelated jobs:

| Job | Rows in the sheet today |
| --- | --- |
| How the model thinks | Model, Reasoning effort, Speed or Fast mode |
| What it may do | Tool access, Away mode |
| How full the chat is | Context and usage |
| Where it works | Agent, Runs on, Project (or Workspace folders), Branch, Worktree |
| What is running or open beside the chat | Tasks and watches, Browser, Terminal, Vault |

This causes four problems:

1. **"Controls" names nothing.** A person who wants the terminal, or wants to move the chat to another worker, has to open the bucket and read all of it.
2. **The same setting lives in up to three places.** Reasoning effort is a bar cell, a small popover and a sheet row. Tool access is the same three. A project is a name on the context line and a row in the sheet.
3. **The bar changes shape.** Before the first message it shows model, effort and tool access. After it, tool access leaves the bar to make room for the usage ring, because four cells do not fit a 360 px phone.
4. **The permission mode goes out of sight in a running chat.** A chat running in Bypass shows no sign of it on the composer. This is the setting with the most consequence, and it is the one that disappears.

## The design in one line

One **Setup** button opens one sheet: the model large, effort and permission under it, and everything else behind "More". The task list is its own sheet, one tap away while something runs. Browser, Terminal and Vault are buttons that open their panel. There is no "Chat controls" sheet and no floating popover.

## The composer

The composer keeps its three rows and its height: the input row (56 px), the quick bar (44 px) and the context line (32 px). The input row does not change: its buttons stay 40 px circles, each inside a 44 px tap area, as today. Every target on the bar and the line is at least 44 by 44 px, as today.

### Quick bar

Three cells, the same three in every chat, before and after the first message:

1. **Model chip**: the model name, a dot, the effort level, a chevron ("Opus 5.5 · High"). A bolt marks Fast, two bolts mark Ultrafast. Tap: the Model sheet.
   - The level shown is the level that runs. Before the person picks one, that is the model's own default, shown the same way. There is no Auto choice (owner, 2026-12-25).
   - When a model has no adjustable effort, or its default level is not known, the chip shows the model name alone.
   - When the model is locked for the chat (today: a voice chat on a fixed engine, `modelLocked`), the chip keeps today's locked look: the subtle colour, a lock in place of the chevron, no effort level and no bolt, and ", locked" in its accessible name. One thing differs. Today the locked chip opens nothing and the reason sits in the catch-all sheet. With that sheet gone, a tap opens the Model sheet, which shows the reason and nothing to pick (see "Model").
2. **Permission chip**: the mode's icon, its short name (`ACCESS_SHORT`: Ask first, Auto, Edits, Bypass), a chevron. Bypass uses the danger colour and a crossed shield. A moon marks Away mode. Tap: the Permissions sheet.
   - While the chat's permission mode is still loading, the chip reads "Access" with a spinner, as the cell does today.
   - While a change is being saved, a spinner takes the chevron's place and the accessible name ends ", saving", as today.
   - A chat with no tool access shows no permission chip, as today.
3. **Usage ring**, at the right edge, always present. Tap: the Context and usage sheet. It keeps today's states:
   - nothing used yet: the empty ring with no number (new: this lets a person check plan limits before the first message, which today takes the catch-all sheet);
   - known window: the ring and the percent;
   - unknown window: a dashed ring and the tokens used ("48k");
   - over the limit: a full ring and "Over".

   It keeps today's colours too (`usageSeverity`): neutral below 70%, the warning colour from 70%, the danger colour above 90% and when over. Neutral, not the theme's primary colour, is the rule for healthy usage.

Model and effort share one chip because that is what lets the permission chip stay. Four cells do not fit 360 px; three do.

**When the bar runs out of room**, parts give way in this order, and only as far as needed:

1. the chevrons (a hairline in the border colour then stands between the two chips, so they still read as two buttons);
2. the usage number (the ring keeps its full track and its colour, so it still reads as a meter; the number stays in its accessible name). "Over" is a warning, not a number, and never hides;
3. the permission icon, except in Bypass, which keeps its crossed shield;
4. the model name shortens with an ellipsis, down to eight characters;
5. only if that is still too wide, the effort level leaves the chip.

Decoration goes before information. The permission word never shortens and never hides. The implementation measures the fit; it does not use fixed widths. In the mockup's worst case, measured before the build ("GPT 6.2 Sol · XHigh", Ultrafast, Away mode) step 5 is not reached at 320 px, with two exceptions, each of which keeps something the other states let go: in Bypass the shield stays, and over the limit "Over" stays. In both, the effort level leaves the chip and the model name is whole again. The level stays in the chip's accessible name and in the Model sheet.

**Gestures.** No gesture is added. The permission chip keeps today's sideways step, with today's limits: in a new chat only, one mode per swipe, never onto Bypass (`stepValue` is unchanged). The pull-up gesture goes away because there is no sheet for it to pull up.

### Context line

Today the line is the names, then the word "Controls". In this design it has three parts, and each keeps its place in every chat:

- **Left: the chat's tool buttons**, the ones the desktop composer has, one tap each, icon only:
  - **Tasks** opens the task and watch list. It shows under today's rule for the tasks and watches row (`showRunChip`: a running task, a live watch, or a saved worker for new watches). While tasks are running it carries their count; watches alone show no count, as today.
  - **Browser** and **Terminal** open or close their panel. The button of an open panel is lit (`aria-pressed`). When the terminal cannot open on this worker the button is muted and still answers a tap, as today, and a screen reader hears the reason (`disabledReason`).
  - **Vault** opens the Vault panel. It shows under the desktop chip's rule: a chat under way whose Vault has a request, access or a saved sign-in. Requests waiting for you show as a count in the warning colour; otherwise a dot marks active access or an error.

  A new chat before its first message has no browser or Vault button; it has Terminal where this viewer can open one, and Tasks when the account has a watch.
- **Centre: the names**, the ones `composerContextLine` returns today, centred in the room between the two sides:
  - new chat: agent, project (and the worker, when one other than the header's was picked);
  - chat with a project: project, branch;
  - chat with no project: agent, worker.
- **Right: "Setup"**, a labelled button with the sliders icon. It opens the Setup sheet. It is always there, so there is always a visible way to the agent, worker, project, branch and worktree, including the ones the line has no room to name.

**On a small phone screen a chat under way is icons only.** At 480 px wide or less (the width at which the web UI switches to the phone composer), a chat that has started shows no names: the line is the tool buttons on the left and the icon of "Setup" on the right. "Setup" still names every value in its accessible name, and its sheet lists them. A new chat keeps its names, because they are how it gets set up, and so does any chat with a reason Send waits for. A wider screen in the phone app (a tablet, a Fold's inner screen) keeps the names.

**A name does what its Setup row does today** (`openSetupRow`, issue #1888):

- A row with a picker page (Agent, Runs on, and Project in a new chat that has none) opens that page straight away. The page has no back button, because the person came from the composer: a pick, Close, Escape or Android Back all return there.
- A row whose menu opens in place (Workspace folders, and Branch wherever the branch can change) opens the Setup list with that row in view and its menu open.
- A row that is fixed for this chat (the branch of a chat that runs in a worktree, the worker of a chat that cannot move) opens the Setup list with that row in view and marked with the app's focus ring, where the lock and "Fixed for this chat" under the row's name explain it.

**When the line runs out of room**, parts give way in this order, and only as far as needed (`data-fit` on the line):

1. the names lose their chevrons (the warning mark on a reason Send waits for is not a chevron and stays), and the first name in the order below shortens with an ellipsis, down to six characters;
2. only the icon of "Setup" remains (its accessible name is unchanged);
3. beside a reason Send waits for, the other names go from six characters down to their 44 px target;
4. the second name in the order shortens, down to six characters;
5. the rest shorten the same way (a reason Send waits for wraps here, never sooner);
6. only the first name stays. "Setup" still names every value in its accessible name, and its sheet lists them.

The names shorten in this order: the branch, then the project, a picked worker, the agent. One name shortens at a time, and a name whose turn has not come keeps its full width, so the project is never cut while the branch still has room to give.

Marks go before words, and the end of a branch name goes before the word "Setup", which is the line's one labelled way in. The tool buttons and the reason Send waits never give way: a tool that is one tap away is worth more than the end of a branch name, which Setup shows in full.

**Touch targets.** Every button on the line is at least 44 px wide and 44 px tall in every step above, including a short name that has lost its chevron. The line is 32 px tall, so each target reaches the extra 12 px downward, into the composer's bottom padding (16 px or the safe area, whichever is larger). It never reaches up into the quick bar. No two targets overlap.

**When Send waits for an agent** ("Choose an agent to send", "Create an agent to start"), the reason takes the agent's place, as today. A warning mark in the warning colour leads it and the words are in the text colour. The mark sits in the text, at the start of the first line, so a second line wraps under it and the mark costs no line of its own; it shows in every step above. (Today the words themselves are in the warning colour, which on the light theme's white is too faint to read, about 3.6:1.) It is never cut short. Everything else gives way first, through the steps above. Only then does it wrap, to two lines, which fit the 32 px line, so the composer is no taller. If a larger system text size forces a third line, the line grows downward, as its buttons do today, and never up into the bar.

## The sheets

Rewritten 2026-12-25, after the owner called the first version's submenus too cluttered. The rule is the same for every phone sheet, in the composer and elsewhere (chat actions, Git, notifications, the browser menu, places, the worker sheet), and one component draws it (`ui/PhoneMenu.svelte` inside `ui/PhoneSheet.svelte`):

> **A sheet opens with one large thing and at most three more. The rest is behind "More".**

- **One large line** (28 px) is what the person most likely wants. The rows under it are 52 px high with 17 px text, no icons, no dividers and no section headings.
- **One value per row**, at the right, and no sentence under it. A row that can do nothing now is not shown.
- **More** opens in place: the sheet grows and the word becomes "Less". More, Android Back and Escape each close it before they close the sheet.
- **A page** (a list, a form) slides in with a Back button and replaces the menu. Back returns to the menu as it was, with focus on the row that opened the page.
- The sheet floats 8 px off the screen's edges, is as tall as its content and scrolls past 72 px under the top. Drag down, tap outside, Close, Escape and Android Back close it. Focus is trapped while it is open and returns to the control that opened it, and a second tap never lands on what was under the sheet.

A pick from a page takes the person back one step: to the composer when the page was opened straight from there, otherwise to the menu. Everything on the menu itself (effort, permission, speed, Away) stays put, because the sheet is where its result shows.

### Setup

One sheet, opened by the composer's Setup button (`setMobileSheetOpen(open, row, kind)`).

1. **The model's name, large.** A tap opens the Model page. When the chat was rerouted, this is the chosen model.
2. **Effort**, one bar under the name. Moving shows a level; letting go picks it. In a rerouted chat whose levels come from another model, "Effort for B" stands over the bar. No bar for a model whose effort cannot be changed.
3. **Permission**, one row of words: Ask first, Auto, Edits, Bypass, by the rules of `accessModes()`. After a pick, one line says what the mode does. Bypass does not run on the first tap: the line turns to the danger colour and "Turn on Bypass" appears under it.
4. **Usage**, only from 80% full. Below that it is under More.

Under **More**, in this order and only when it applies: Agent, Runs on, Project, Branch, Worktree, Context window, Speed (or the Fast switch), Away, Usage. When the model's effort levels are not known yet, the sentence that says so is last.

A locked model shows its name without a tap and "The model is locked for this chat."

`setMobileSheetOpen` opens the same sheet at a place: kind `model` or `usage` opens that page, `tasks` opens the task list, and a row (the reason Send waits for) opens More with that row's page or menu already open.

The rows are the ones `ContextPillBar` hosts, and its gates are unchanged:

| Row | New chat | Chat under way |
| --- | --- | --- |
| **Agent** | Opens the Agent page | Opens the Agent page |
| **Runs on** | Opens the Runs on page | Opens "Move to another worker", with a confirmation before a move that commits and pushes. Fixed when the chat cannot move. |
| **Project** | No project yet: opens the Project page. Project chosen: opens Workspace folders in place. | Opens Workspace folders in place |
| **Branch** | Opens its menu in place, with "New branch" | In the main checkout: opens its menu in place. In a worktree: fixed (`branchChangeable`). |
| **Worktree** | A switch | On or Off, fixed |

A fixed row shows its value alone. Its accessible name ends in "fixed for this chat".

### Model page

A search field, a "Context limit" jump and the models: Favorites first, then each provider under its name. A row is the model's name and its star, and the model in use has a tick. The provider's name stays in the row's accessible name. Context limit follows the last model, under a heading that names the model in use, with today's three shapes (two windows, one window with an editor, one window set in Settings). A pick goes back one step; a star and a context limit stay.

While a search is typed, the row Enter will choose is outlined and is the box's `aria-activedescendant`: the row the arrows last moved to, otherwise the model in use when it is among the results, otherwise the first result. Escape clears a search before it goes back.

### Usage page

How full the context window is, large, with the numbers beside it. A tap opens the breakdown. Subscriptions and provider usage are folded under it. The page and the composer show one reading (`stores/context-reading.ts`).

### Tasks

The task and watch list (`RunningTasksList`), one tap from the composer while something runs. Its title is "Running tasks", or "Watches" where the list holds watches only.

## Wording

Every label is one the app already uses, with two exceptions: the Tool access line "Asks before every tool", and the sheet title "Watches" where the list holds watches only. The tool buttons keep the desktop composer's accessible names ("Toggle live browser view", "Toggle terminal", "Vault: 1 waiting for you"). The jump in the Model sheet's search row reuses the heading it leads to, "Context limit", with a down arrow; its accessible name names the model, "Go to Context limit for Opus 5.5". The section's heading is "Context limit for" and the model's name, where today it is "Context limit"; in the one-window shapes the heading takes the words "Context limit" from the start of today's sentence and the rest of the sentence is unchanged. The label over the first card is the model's name alone.

"Setup" is the button and the sheet's title. "Fixed for this chat" is in a fixed row's accessible name. The setting that was "Tool access" is named "Permission". "Edits" is short for "Accept edits", which stays its accessible name.

Removed wording: "Chat controls", "Controls", "All chat controls", "Quick controls. Pull up for all controls." (the bar's accessible name becomes "Quick controls").

Accessible names carry the value: "Model: Opus 5.5, reasoning effort High", "Permission mode: Bypass, Away mode on", "Context and usage — 52% of context window used", "Setup: Engineer, runs on Dev sandbox, storefront, branch main", "3 tasks running: 2 agents · 1 shell. Open the list".

## Tokens

The design uses the app's theme tokens and no new colour: `--primary` for a selected effort level, the Fast and Away marks and a switch that is on; `--destructive` for Bypass; `--warning` and `--warning-foreground` for the Vault count on the line; `--warning` for the mark that leads the reason Send waits, whose words are `--foreground`; `--border-strong` for the hairline between the chips, the token the composer's own border uses; `--ring` for the marked row. The usage ring keeps today's colours: neutral foreground while usage is healthy, `--warning` from 70%, `--destructive` above 90% and when over.

## Taps

Counted from the composer to the change being made. Settings a person changes often are on the sheet's first level; the rest cost one tap more than they did, which is the price of a sheet that can be read at a glance.

| Task | Separate sheets (before) | One Setup sheet |
| --- | --- | --- |
| Change reasoning effort | 2 | 2 |
| Change the permission | 2 | 2 (Bypass 3) |
| Change the model | 2 | 3 |
| Change speed or Fast | 2 | 3 |
| Turn Away on | 2 | 3 |
| Read usage | 1 | 3 (2 from 80% full) |
| Change the agent, worker, project or branch | 3 | 4 |
| Change the context limit | 2, or 3 with a long list | 4 |
| Open the task list | 1 | 1 |

## Trade-offs

- **Less used settings are one tap further away.** Agent, worker, project, branch, speed, Away and usage are under More. Usage comes forward by itself from 80% full.
- **The tool buttons are icons with no words.** Four buttons with words do not fit beside the names. They are the desktop composer's icons, in the same order, and each has its accessible name. The cost is that a person new to the app learns four icons.
- **The tool buttons take room from the names.** With all four showing, a long branch is cut sooner than on a line with names alone, and on the narrowest phone only the first name may stay. "Setup" shows every name in full.
- **The permission chip's sideways step works only in a new chat, as today.** In a running chat the chip is new, and a swipe on it does nothing. Changing the mode mid-chat stays a deliberate two taps.
- **The left side of the line changes with the chat.** A tool button shows only when it has something to open: Browser and Vault arrive with the first message, Tasks with a task or a watch. "Setup" on the right and the names in the centre do not move when they do.
- **Agent and worker are not named on the line in a project chat.** They are behind "Setup", in the same number of taps as today. The line cannot hold four names at 360 px.
- **On a 320 px phone with a long model name and every badge on, the chevrons, the usage number and the permission icon hide and the model name shortens,** and "Setup" is its icon once the branch has shortened as far as it goes and the line is still too wide. In Bypass, which keeps its shield, and over the limit, which keeps "Over", the effort level leaves the chip as well. The ring still shows the fill and its colour, each control keeps its accessible name, and the permission word is whole.
- **The names are centred in the room that is left, not on the screen.** With tool buttons on the left and "Setup" on the right, the names sit between them; with no tool showing they are centred on the line as today.

## Rejected alternatives

- **One sheet with tabs.** It keeps the bucket and adds a second level of choice.
- **Tabs inside Setup.** The phone sheets open pages; tabs would be a new pattern for one sheet.
- **A fifth sheet, "Panels", for Tasks, Browser, Terminal and Vault.** Built first and dropped: the tools are one tap on the desktop composer, and a sheet made each of them two.
- **The tools in the attach (+) menu.** Attaching a file would become two taps.
- **The tools in the header.** The Vault moved from the header into the composer area in #1954; this would reverse it.
- **"Setup" on the left.** Tried first; the tool buttons are the ones a thumb reaches for most, and the left edge is where the desktop composer has them.
- **Four bar cells.** They do not fit 360 px with real model names.
- **A swipe on the model chip to step effort.** It would be a new gesture with no visible hint. Effort by tap is two taps, as today.

## Implementation shape

- `phone/MobileComposerControlsSheet.svelte` draws the Setup sheet (`PhoneMenu`) and its pages: Model (`ModelPickerPanel` in `sheet` mode), Usage (`ContextUsageBar inline`), Agent, Runs on and Project (`ContextPillBar sheetMode` with `menuHosts`), and the task list (`RunningTasksList`). Layers that Back closes first are kept in `ui/sheet-layers.ts`.
- `ModelPickerPanel`'s `sheet` mode lifts its height limit, makes its search row sticky with the "Context limit" jump, puts Context limit after the list under a heading that names the model, drops the scroll to the checked row, and outlines the Enter target while a search is typed. The desktop picker does not use the mode and is as it was.
- `phone/ComposerContextLine.svelte` draws the line: the tool buttons, the names and "Setup", and measures its own fit. `phone/context-line.ts` keeps its rules for the names.
- `composer-shell.ts` names the sheets (`ComposerSheetKind`: model, permissions, usage, setup, tasks) and what the sheet tells the line about tasks (`ComposerTasksState`). `ControlsDock` opens a sheet by kind, or Setup on a row (`setMobileSheetOpen`).
- `phone/quick-controls.ts` keeps `stepValue`, the labels and `taskSummary`. The pull-up gesture and its module (`mobile-panel-gesture.ts`) are gone.

The desktop composer does not change.

## Acceptance

- Every phone sheet opens with one large thing and at most three more, then More. Everything else is under More or on a page, and nothing is dropped.
- Android Back and Escape close one layer at a time: a page or a waiting Bypass, then More, then the sheet.
- Bypass needs a second, separate tap. A double tap on "Bypass" does not turn it on.
- Usage is on the first level from 80% full, and under More below that.
- At 320, 360 and 390 px, in both themes, in a new chat and in a running chat, with the longest model, effort and permission words, Ultrafast, Away mode, a long branch and a Vault count: the composer is the same height as today, and every target on the bar and the line is at least 44 by 44 px, measured as the target's own bounds. No two targets' bounds intersect, between the bar and the line included. The input row's buttons keep today's 44 px tap area round a 40 px circle.
- The same holds at 320 px for a new chat with three names on the line, "Create an agent to start" and a live watch: the reason is whole on no more than two lines, "Setup" is its icon before the reason wraps, and the Tasks button stays.
- Over the limit, "Over" is on the bar at every width.
- The permission word is whole at every width. A running chat in Bypass shows "Bypass" with the crossed shield in the danger colour.
- The usage ring is on the bar before the first message, with an unknown window, and over the limit, in today's colours at each level.
- The Tasks button is there without any sheet having been opened: the watches load when the composer mounts.
- Each tool button is on the line exactly when it has something to open: Tasks with a task, a watch or a saved watch worker (a new chat included), Browser in a chat under way, Terminal where this viewer can open one, Vault under the desktop chip's rule. Browser, Terminal and Vault open their panel in one tap; no sheet lists them.
- The tool buttons are on the left, the names are centred between the sides, and "Setup" is on the right, in every chat. On a screen 480 px wide or less, a chat under way shows no names, only the tool buttons and the icon of "Setup".
- No surface is named "Chat controls" or "Controls".
- In the Model sheet's search box, Space types a space, the arrows move the outline without moving focus, and Escape clears a search before it closes the sheet. Enter chooses the row the outline was last moved to, by the arrows or by a pointer resting on a row; before anything has moved it, the model in use when it is among the results, otherwise the first result; with no results it does nothing. The outlined row, the announced row and the row Enter chooses are the same row. The outlined result is fully visible below the search row.
- With text in the search box, the row Enter will choose is outlined before any arrow key is pressed and is the box's `aria-activedescendant`. On Opus 5.5, typing "gpt" outlines the first GPT result.
- The list starts with Favorites. A favorite is listed once and not again under its provider.
- Once the list is scrolled, the search row stays at the top of the sheet. Context limit follows the last model. Whenever the picker shows a Context limit section, the search row has a 44 px "Context limit" jump; a tap brings the section fully into view and puts focus on the chosen limit, or on the editor's button where the model has one window (whether it reads "Adjust", "Set limit" or "Done"), or on the section where the window is set in Settings.
- With the keyboard up, the search box is at the top of the sheet with results under it, and the custom cap field is fully visible above the keyboard.
- The Tasks sheet is titled "Watches" when its list holds watches only, and has no back button. If its last watch stops in a new chat, the watch reads "Stopped" until the sheet closes. If the Tasks button is gone by then, focus lands on "Setup".
- In the light theme the reason Send waits meets 4.5:1. Its warning mark shows at every width and step, and the reason is on no more than two lines at 320 px.
- "Setup" opens the list. Each name does what its Setup row does: a page with no back button, or the list with the row in view.
- Every sheet has a visible Close button, closes on Escape and Android Back, and returns focus to the control that opened it.
- Every control is reachable by keyboard and has an accessible name that includes its current value.
