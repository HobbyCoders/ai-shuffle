# Phone chat controls: split by question

Status: built, then redesigned. The composer now has one control row; "The composer" and "What waits on you" describe it as it is. The first version (#1816) had a quick bar and a context line, and the sections after those two still explain the sheets it introduced. There, "today" means the phone composer before #1816, and "the chip", "the bar" and "the line" are now the Setup button.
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

The composer is for writing. Everything about how the chat runs is one tap away, behind the name of the model: one **Setup** button opens one sheet, with the model large, effort and permission under it, and everything else behind "More".

| Question | You tap | What opens |
| --- | --- | --- |
| How does it run, what may it do, how full is it, where does it work? | **Setup** | One sheet, one choice at a time |
| What is running? | The Tasks button | **Running tasks** or **Watches** |
| What is open beside the chat? | Browser, Terminal or Vault, each its own button | The panel |

## The composer

Text first. The composer is one filled card: the text on top, one row of controls under it. It has no border, no divider and no second line of settings.

### The row

Left to right, always on one line, every target 44 px tall:

1. **Attach**.
2. **The chat's tools**, icon only, each there only when it has something to open:
   - **Browser** and **Terminal** open or close their panel. The button of an open panel is lit (`aria-pressed`). When the terminal cannot open on this worker the button is muted, still answers a tap, and a screen reader hears why (`disabledReason`).
   - **Vault** shows for a chat under way whose Vault has a request, access or a saved sign-in. Waiting requests show as a count in the warning colour; otherwise a dot marks active access or an error.
   - **Tasks** opens the task and watch list and carries the count of running tasks.
3. **Setup**, words at the right: the model that runs and its effort ("Sonnet 5.5 · Medium"), or the model alone when it has no effort levels. It opens the Setup sheet, where every other setting is. Bypass and Away mode are said on it as well, because they change what the chat may do; Bypass is never shown while the chat's own setting is still loading. When the row runs out of room the effort goes first, then the model becomes the sliders icon. Its accessible name always carries every value.
4. **The mic**.
5. **One circle**, the only filled button.

### The circle

The last seat always holds one action (`phoneRow` in `composer-wrap.ts`):

| The chat | The circle | The seat beside it |
| --- | --- | --- |
| Nothing typed | Call, or Send where calls are off | Mic |
| Something to send | Send | Mic |
| Work running, nothing typed | Stop | Mic |
| Work running, something typed | Send | Stop, in the mic's seat |

The icon turns inside the circle. The circle does not move, and neither does anything beside it.

### Growing

The bottom edge of the card never moves. Text grows it upwards, a line at a time, up to six lines; after that the text scrolls. The layout takes its new size at once and only the card's edge glides to it (`phone/card-motion.ts`), so the transcript is laid out once. With reduced motion nothing glides.

### A new chat

A new chat has no hero and no second composer. The question ("What should change in Storefront?") is the empty text field's own placeholder, set large on the page, on a line that ripples from the caret as you type. Recent projects are plain words under the line. A long message goes down to the normal text size (`writtenLarge`). The card is only the control row, at the bottom.

One quiet note appears under the projects when the chat will not run in the usual place (another worker, another branch), or when Send waits for an agent ("Choose an agent to send"). A tap on it opens that choice.

On send, the words fly from the page into their message bubble, and the line settles into the composer's top edge.

## What waits on you

An approval, a Vault request or a question does not open a second card. The composer's own card grows upwards to hold it (`mobile/src/shell/MobilePromptDock.svelte`), and the state line above it opens a gap in the warning colour until it is answered. The control row stays where it was. Under an approval the text field stays too. An open question has its own answers, so it takes the empty text field's place; a draft stays in view, and folding the question brings the field back.

- **An approval** says what will run, with the exact command or code open under it. **Deny** is a word: one tap. Approving is a slide, or a tap by keyboard and screen reader. Releasing the knob early sends it back.
- **How long** ("Once") is one word that opens the other choices. A choice wider than once says what it covers and changes both labels ("Slide to allow in this chat").
- **A question** lists its answers as plain rows. Its own text field and Skip are under them. It folds down to one line, and keeps what was typed.
- When several things wait, a count steps through them.

## The sheets

Rewritten 2026-12-25, after the owner called the first version's submenus too cluttered. The rule is the same for every phone sheet, in the composer and elsewhere (chat actions, Git, notifications, the browser menu, places, the worker sheet), and one component draws it (`ui/PhoneMenu.svelte` inside `ui/PhoneSheet.svelte`):

> **A sheet opens with one large thing and at most three more. The rest is behind "More".**

A menu of plain actions has no large line, because none of them is the likely one: Chat actions shows every action at one size with its icon (Rename, Fork, Copy chat ID, then More). Settle and Snooze are swipes on the chat's row in the list and are not repeated there (owner, 2026-12-26).

The menu of places is another exception: it has no More. Every place is one tap, the four used most large on the left and the rest small beside them. A place says one short fact only when there is something to know, and the connected worker's name is the title. Pressing the menu button, sliding up to a place and letting go is one movement (`mobile/src/shell/menu-slide.ts`).

- **One large line** (28 px) is what the person most likely wants. The rows under it are 52 px high with 17 px text, no icons (a menu of plain actions has them), no dividers and no section headings.
- **One value per row**, at the right, and no sentence under it. A row that can do nothing now is not shown.
- **More** opens in place: the sheet grows and the word becomes "Less". More, Android Back and Escape each close it before they close the sheet. A swipe up anywhere on the sheet opens it too, and a swipe down over the rows closes it.
- **A page** (a list, a form) slides in with a Back button and replaces the menu. Back returns to the menu as it was, with focus on the row that opened the page.
- The sheet floats 8 px off the screen's edges, is as tall as its content and scrolls past 72 px under the top. Dragging the handle down (the line the title is on), a tap outside, Close, Escape and Android Back close it; a drag that starts on the rows never does. Focus is trapped while it is open and returns to the control that opened it, and a second tap never lands on what was under the sheet.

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

Accessible names carry the value: "Model: Opus 5.5, reasoning effort High", "Permission mode: Bypass, Away mode on", "Context and usage — 52% of context window used", "Setup: Sonnet 5.5, Medium effort, Engineer, runs on Dev sandbox, storefront, branch main", "3 tasks running: 2 agents · 1 shell. Open the list".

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
- **The tool buttons are icons with no words.** Four buttons with words do not fit the row. They are the desktop composer's icons, in the same order, and each has its accessible name. The cost is that a person new to the app learns four icons.
- **Permissions and usage are one tap further away.** They were on the bar; they are in Setup now. The row shows only what changes what the chat may do (Bypass, Away). The gain is a composer that is calm at rest.

## Rejected alternatives

- **One sheet with tabs.** It keeps the bucket and adds a second level of choice.
- **Tabs inside Setup.** The phone sheets open pages; tabs would be a new pattern for one sheet.
- **A fifth sheet, "Panels", for Tasks, Browser, Terminal and Vault.** Built first and dropped: the tools are one tap on the desktop composer, and a sheet made each of them two.
- **The tools in the attach (+) menu.** Attaching a file would become two taps.
- **The tools in the header.** The Vault moved from the header into the composer area in #1954; this would reverse it.

## Implementation shape

- `phone/MobileComposerControlsSheet.svelte` draws the Setup sheet (`PhoneMenu`) and its pages: Model (`ModelPickerPanel` in `sheet` mode), Usage (`ContextUsageBar inline`), Agent, Runs on and Project (`ContextPillBar sheetMode` with `menuHosts`), and the task list (`RunningTasksList`). Layers that Back closes first are kept in `ui/sheet-layers.ts`.
- `ModelPickerPanel`'s `sheet` mode lifts its height limit, makes its search row sticky with the "Context limit" jump, puts Context limit after the list under a heading that names the model, drops the scroll to the checked row, and outlines the Enter target while a search is typed. The desktop picker does not use the mode and is as it was.
- `phone/ComposerContextLine.svelte` draws the tools and Setup, and `phone/phone-composer.css` places the row. `phone/NewChatStart.svelte` is what sits under the words of a new chat, with its rules in `phone/context-line.ts`.
- `composer-shell.ts` names the sheets (`ComposerSheetKind`: model, permissions, usage, setup, tasks) and what the row is told about tasks (`ComposerTasksState`) and the chat's run (`ComposerSetupState`). `ControlsDock` opens a sheet by kind, or Setup on a row (`setMobileSheetOpen`).
- `phone/quick-controls.ts` keeps the slide's end point (`slideAnswer`), the labels and `taskSummary`.

The desktop composer does not change.

## Acceptance

- Every phone sheet opens with one large thing and at most three more, then More; a menu of plain actions opens with rows of one size. Everything else is under More or on a page, and nothing is dropped.
- Android Back and Escape close one layer at a time: a page or a waiting Bypass, then More, then the sheet.
- Bypass needs a second, separate tap. A double tap on "Bypass" does not turn it on.
- Usage is on the first level from 80% full, and under More below that.
- The Tasks button is there without any sheet having been opened: the watches load when the composer mounts.
- Each tool button is on the line exactly when it has something to open: Tasks with a task, a watch or a saved watch worker (a new chat included), Browser in a chat under way, Terminal where this viewer can open one, Vault under the desktop chip's rule. Browser, Terminal and Vault open their panel in one tap; no sheet lists them.
- At 320, 360, 390 and 412 px, in both themes, in a new chat and in a running chat, with every tool showing, the row is one line, every target is 44 px tall and no two targets overlap.
- The bottom edge of the card does not move when the keyboard opens, when text wraps, when the circle changes or when a sheet opens.
- Typing the first letter changes the circle and moves nothing else.
- While work runs, Stop is always on the row, with or without a draft.
- An idle composer runs no animation. With reduced motion, a send, an approval and a new chat change with no movement.
- A running chat in Bypass says so on Setup.
- Browser, Terminal and Vault open their panel in one tap; no sheet lists them.
- An approval cannot be given by one stray tap, and Deny is one tap.
- A locked model's page shows "The model is locked for this chat." and nothing to pick.
- No surface is named "Chat controls" or "Controls".
- In the Model sheet's search box, Space types a space, the arrows move the outline without moving focus, and Escape clears a search before it closes the sheet. Enter chooses the row the outline was last moved to, by the arrows or by a pointer resting on a row; before anything has moved it, the model in use when it is among the results, otherwise the first result; with no results it does nothing. The outlined row, the announced row and the row Enter chooses are the same row. The outlined result is fully visible below the search row.
- With text in the search box, the row Enter will choose is outlined before any arrow key is pressed and is the box's `aria-activedescendant`. On Opus 5.5, typing "gpt" outlines the first GPT result.
- The list starts with Favorites. A favorite is listed once and not again under its provider.
- Once the list is scrolled, the search row stays at the top of the sheet. Context limit follows the last model. Whenever the picker shows a Context limit section, the search row has a 44 px "Context limit" jump; a tap brings the section fully into view and puts focus on the chosen limit, or on the editor's button where the model has one window (whether it reads "Adjust", "Set limit" or "Done"), or on the section where the window is set in Settings.
- With the keyboard up, the search box is at the top of the sheet with results under it, and the custom cap field is fully visible above the keyboard.
- The Tasks sheet is titled "Watches" when its list holds watches only, and has no back button. If its last watch stops in a new chat, the watch reads "Stopped" until the sheet closes. If the Tasks button is gone by then, focus lands on "Setup".
- In the light theme the reason Send waits meets 4.5:1, and it is whole at 320 px.
- Setup opens the list. A new chat's note opens the choice it names.
- Every sheet has a visible Close button, closes on Escape and Android Back, and returns focus to the control that opened it.
- Every control is reachable by keyboard and has an accessible name that includes its current value.
