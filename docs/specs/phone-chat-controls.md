# Phone chat controls: split by question

Status: built, then redesigned twice. "The composer" and "What waits on you" describe it as it is (owner's design, 2026-12-26): a status line over a slim box, and one tool button. The first version (#1816) had a quick bar and a context line, the second one row of icons with a **Setup** word. Where "The problem" and the sections after "The sheets" compare with "today" or "before", they mean the phone composer before #1816.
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

The composer is for writing. What you look at (the model, its effort, how full the chat is) is written on one line. What you do (browser, terminal, tasks, permission and the rest) is behind one tool button. Attach is used most, so it is always there.

| Question | You tap | What opens |
| --- | --- | --- |
| Which model, how hard does it think, how full is this chat? | Its word on the **status line** | The Model sheet, the effort bar, the Usage sheet |
| Add a file | **Attach** | The file picker |
| Do something beside the chat, or change how it runs | The **tool button**, then the tool | The panel or its sheet |

## The composer

From top to bottom: the status line, on the page itself; then one filled box, one line high at rest, without a border or divider.

### The status line

`phone/ComposerLine.svelte`. Three words, each a 44 px target, each one tap from what it names:

1. **The model.** Opens the Model sheet. A locked model has a small lock; its sheet says "The model is locked for this chat."
2. **The effort**, with the chat's speed drawn into it. The effort bar takes the line's place; see below.
3. **How full this chat's context is**: "Context 62%". It opens the Usage sheet. The word "Context" is always there, because a bare percent reads as the plan's usage.

The track under the words fills with the same reading: neutral, `--warning` from 70%, `--destructive` above 90% and over the limit. No number is ever invented:

| What is known | The line says | The track |
| --- | --- | --- |
| Nothing measured yet | Usage | Empty |
| Tokens, but not the model's window | Context 12k | Empty |
| Over the window | Context over limit | Full |

**A plan limit** is named only when 10% or less is left of a quota this chat's next message spends ("Plan 6% left", the lowest one), when it is gone ("Plan used up"), or when a prepaid balance is ("Credits used up"). A key with a limit of its own names its dollars from the same 10% ("Key $0.40 left"), and a key the provider refused says "Key refused". The account and its quotas are the ones the Usage sheet leads with ([usage-panel.md](usage-panel.md)): the worker picked in **Runs on**, the account that is switched on, the model's own Antigravity group. When that account or its figure is not known, the line says nothing about it. On a narrow phone it takes the context's words' place; the track and the accessible name keep the reading.

The line never says that the agent works: the transcript has its own working line. With very large text the reading goes on a second line and is not cut.

### The effort bar and the bolt

A tap on the effort word turns the line into a bar: the level's name, the bar (one button for a model with a single level) and, for a model that has Fast, the bolt at the right end, where the thumb finds it (owner, 2026-12-27). Letting go of the thumb picks the level, and the line comes back by itself after a short rest.

**The bolt** is the desktop effort card's, from the same component (`SpeedBolt.svelte`): the same steps, states, motion and accessible names, on a 44 px target. A tap goes Standard, Fast, Standard. Where the route carries Ultrafast it goes Standard, Fast (one bolt), Ultrafast (two bolts), Standard. While the chat's own setting loads, the bolt pulses and takes no tap. A tap on the bolt never closes the bar, also not one that comes while a picked level rests, so several steps are possible and each result is seen. A drag that starts on the bar never presses the bolt, and one that starts on the bolt never moves the bar. A tap elsewhere, Escape and Android Back close the bar.

**The word** shows the speed as the desktop's label does (`SpeedLabel.svelte`): a slow sheen for Fast, a quicker double one for Ultrafast; with reduced motion a tint and one or two bolts, in a slot that is always there. Nothing on the line moves when the speed changes. Its accessible name says it: "Effort: High, Fast".

**What it costs and when it counts** is a note that floats over the bar, only while the bar is open and only when there is something to say. It takes no room and no taps:

| When | The note says |
| --- | --- |
| Fast or Ultrafast is on and the route carries Ultrafast | What Ultrafast costs here: "Ultrafast uses about 8x the plan allowance", or "Ultrafast costs several times the Standard price" on an API key. So it is read before the tap that picks Ultrafast. |
| Fast is on and the route has no Ultrafast | "Fast costs more" |
| The running turn keeps its speed | That the change applies from the next message, as on the desktop |

| The model | The word | The bar holds |
| --- | --- | --- |
| Levels and Fast | The level | Name, bar, bolt |
| Levels, no Fast | The level | Name, bar |
| Fast, no levels to pick | "Speed" (or the level the chat is pinned to), always the same word so nothing moves; its name says "Speed: Fast" | The speed's name and the bolt |
| Fast, on a new chat whose model has no sign-in on this worker (the model reads "Select model"; another worker may run it) | "Speed", as above: what a send carries is always said and can be turned off | Name, bar, bolt |
| Neither | No word (a pinned level whose choices are not known opens Setup, which says so) | |
| Locked | The level and its speed, or the speed alone ("Fast") without a level; not a button to press | |

### The box

Left to right, always on one row, every target 44 px, in a chat under way and in a new one:

1. **Attach**, always visible, at the left edge (owner, 2026-12-26). It never moves and is not repeated among the tools.
2. **The tool button** (`phone/ComposerToolButton.svelte`).
3. **The text.** One line shares the row with the buttons. Text that needs more takes lines of its own above them, across the box.
4. **The mic**, always.
5. **One circle**, the only filled button. While work runs and something is typed, a quiet Stop stands left of the mic ([The circle](#the-circle)).

### The tools

A tap on the tool button plays the tools out of it, one after another, into one row that takes the status line's place. The row scrolls sideways and its edge fades while there is more. The button becomes a cross; another tap plays the tools back into it. Choosing a tool runs it and closes the row. Escape, Android Back, a tap elsewhere and opening another chat close it too. The box, Attach, the circle and the keyboard do not move.

Every tool has its icon and its name. In this order, and each only when it has something to open:

- **Browser** and **Terminal** open or close their panel; the tool of an open panel is lit (`aria-pressed`). When the terminal cannot open on this worker the tool is muted, still answers a tap, and a screen reader hears why (`disabledReason`).
- **Vault**, for a chat under way whose Vault has a request, access or a saved sign-in. While a request waits (with its count) or the Vault is unavailable, it comes first in the row, so what the button's mark is about is on screen.
- **Tasks**, with the count of running tasks, opens the task and watch list.
- **The permission mode**, by its name ("Ask first"). Opens the Permission sheet. Bypass is in the danger colour.
- **Setup**, for the rest. A moon says Away is on.

The closed button carries at most one mark, for the most pressing thing the person must know: a waiting Vault request, an unavailable Vault, then Away (`toolMarks` in `phone/composer-tools.ts`). Its accessible name says all of them: "Tools: the Vault is waiting for you, Away mode is on". Running tasks are not a mark, and neither is Bypass (owner decision, December 2026): the permission tool in the row shows it, and never while the chat's own setting is still loading.

A swipe along the row never opens the drawer (`data-no-drawer-swipe`). Opened by keyboard, focus goes to the first tool, the arrows move along the row, and closing returns it to the button. The tools pass under Attach and the tool button, so a quick tap on either is always that button's and never starts a tool. The motion is transform and opacity only, each tool turns round from where it is when the button is tapped midway, and with reduced motion the row appears and disappears.

### The circle

The last seat always holds one action, and the mic is always beside it (`phoneRow` in `composer-wrap.ts`):

| The chat | The row's end, left to right |
| --- | --- |
| Nothing typed | Mic, then Call (or Send where calls are off) |
| Something to send | Mic, Send |
| Work running, nothing typed | Mic, Stop |
| Work running, something typed | Stop, mic, Send |

The mic is there whatever is typed or attached, because people type a part of a message and speak the rest (owner, 2026-12-27; before, Stop took its seat while a draft waited behind running work). The spoken words go in at the caret and what was typed stays. While dictating the row is the same: the mic, now a check, ends the recording, Stop is where it was, and Send waits for the words. Enter waits too, and says so, so no half of a message is sent. A file that is still uploading keeps a new recording from starting, never a running one from ending.

The icon turns inside the circle. The circle and the mic do not move. Only Stop steps aside for Send, to the left of the mic, and is quiet there: the circle is the one filled button.

A tap aimed at what was in a place a moment ago does not reach what is there now (`createArrivalGuard`, #1632). For 400 ms a button that took another's place ignores a tap: Stop where the text or Send was, Send where Stop or Call was. Only a Send that the person's own typing brought answers at once, because the hand is on the keyboard. Words from a dictation, and a file (also one made from a large paste), are not typing.

### Growing

The bottom edge of the box never moves. Text grows it upwards, a line at a time, up to six lines; after that the text scrolls. The status line rides on its top edge. The layout takes its new size at once and only the box's edge glides to it (`phone/card-motion.ts`), so the transcript is laid out once. With reduced motion nothing glides.

The text shares the row with the buttons only while it has at least 100 px there. With Stop, mic and Send that is so at 360 px and not at 320 px, where a draft goes above the buttons from its first letter while work runs. Once a draft has lines of its own, because it is long, has a new line or holds a file, it keeps them until it is sent or cleared. So neither a letter more or less at the edge, nor a line or file taken out again, nor work that starts and ends moves the text up and down.

### The slash and @ menus

They open above the composer, as wide as the box, and stand on the status line. With the keyboard up, a long draft or large text there can be too little room, so the room is measured (`phone/menu-room.ts`): the menu then takes the status line's place, or on a new chat opens under the words. It is never taller than what is free, never leaves the chat's own area, and keeps at least two rows, over the first words of a draft if it must. Short of room it leaves out the hints about a keyboard's keys.

### A new chat

A new chat has no hero and no second composer. The question ("What should change in Storefront?") is the empty text field's own placeholder, set large on the page, on a line that ripples from the caret as you type. Recent projects are plain words under the line. A long message goes down to the normal text size (`writtenLarge`).

There is no box: what is at the bottom must not look like a place to type. The status line (without a track, nothing has been read yet) and the buttons stand on the page. The words, the line, the projects and the controls are one group at the thumb, and the free room is above them. The words grow upwards, so the line they are written on, and everything under it, stays where it is.

One quiet note appears under the projects when the chat will not run in the usual place (another worker, another branch), or when Send waits for an agent ("Choose an agent to send"). A tap on it opens that choice.

On send, the words fly from the page into their message bubble, the line they were written on comes down and becomes the status line's track, and the box forms around the buttons, which do not move.

## What waits on you

An approval, a Vault request or a question does not open a second card. The composer's own box grows upwards, behind the status line, to hold it (`mobile/src/shell/MobilePromptDock.svelte`), and the state line above it opens a gap in the warning colour until it is answered. The status line, the tools and the buttons stay where they were and keep working. With large text or a long draft the prompt takes only the height the composer leaves, and scrolls. Under an approval the text field stays too. An open question has its own answers, so it takes the empty text field's place; a draft stays in view, and folding the question brings the field back.

- **An approval** says what will run, with the exact command or code open under it. **Deny** is a word: one tap. Approving is a slide, or a tap by keyboard and screen reader. Releasing the knob early sends it back.
- **How long** ("Once") is one word that opens the other choices. A choice wider than once says what it covers and changes both labels ("Slide to allow in this chat").
- **A question** lists its answers as plain rows. Its own text field and Skip are under them. It folds down to one line, and keeps what was typed.
- When several things wait, a count steps through them.

## The sheets

Rewritten 2026-12-25, after the owner called the first version's submenus too cluttered. The rule is the same for every phone sheet, in the composer and elsewhere (chat actions, Git, notifications, the browser menu, places, the worker sheet), and one component draws it (`ui/PhoneMenu.svelte` inside `ui/PhoneSheet.svelte`):

> **A sheet opens with one large thing and at most three more. The rest is behind "More".**

A menu of plain actions has no large line, because none of them is the likely one: Chat actions shows every action at one size with its icon (Rename, Fork, Copy chat ID, then More). Settle and Snooze are swipes on the chat's row in the list and are not repeated there (owner, 2026-12-26).

Setup is an exception since 2026-12-26: it is a plain list with no large line and no More. The large things it had (model, effort, permission, usage) are on the status line and among the tools.

The menu of places is another exception: it has no More. Every place is one tap, the four used most large on the left and the rest small beside them. A place says one short fact only when there is something to know, and the connected worker's name is the title. Pressing the menu button, sliding up to a place and letting go is one movement (`mobile/src/shell/menu-slide.ts`).

- **One large line** (28 px) is what the person most likely wants. The rows under it are 52 px high with 17 px text, no icons (a menu of plain actions has them), no dividers and no section headings.
- **One value per row**, at the right, and no sentence under it. A row that can do nothing now is not shown.
- **More** opens in place: the sheet grows and the word becomes "Less". More, Android Back and Escape each close it before they close the sheet. A swipe up anywhere on the sheet opens it too, and a swipe down over the rows closes it.
- **A page** (a list, a form) slides in with a Back button and replaces the menu. Back returns to the menu as it was, with focus on the row that opened the page.
- The sheet floats 8 px off the screen's edges, is as tall as its content and scrolls past 72 px under the top. Dragging the handle down (the line the title is on), a tap outside, Close, Escape and Android Back close it; a drag that starts on the rows never does. Focus is trapped while it is open and returns to the control that opened it, and a second tap never lands on what was under the sheet. The composer's sheet takes focus itself when it opens, not its Close button: the keyboard may just have been in the message, and the browser would then ring Close under a finger. The first key press moves on to a control, with a ring that is never cut off.

A pick from a page takes the person back one step: to the composer when the page was opened straight from there, otherwise to the menu. What is on the menu itself (Away) stays put, because the sheet is where its result shows.

### Setup

One list, opened by the Setup tool (`setMobileSheetOpen(open, row, kind)`). In this order, and only when it applies: Agent, Runs on, Project, Branch, Worktree, Context window, Away. Speed is not here: it is the bolt on the effort bar. When the model's effort levels are not known yet, the sentence that says so is last.

`setMobileSheetOpen` opens the same sheet at a place: kind `model`, `permissions` or `usage` opens that page and `tasks` opens the task list, all without a way back to Setup. A row (the reason Send waits for) opens Setup with that row's page or menu already open.

The rows are the ones `ContextPillBar` hosts, and its gates are unchanged:

| Row | New chat | Chat under way |
| --- | --- | --- |
| **Agent** | Opens the Agent page | Opens the Agent page |
| **Runs on** | Opens the Runs on page | Opens "Move to another worker", with a confirmation before a move that commits and pushes. Fixed when the chat cannot move. |
| **Project** | No project yet: opens the Project page. Project chosen: opens Workspace folders in place. | Opens Workspace folders in place |
| **Branch** | Opens its menu in place, with "New branch" | In the main checkout: opens its menu in place. In a worktree: fixed (`branchChangeable`). |
| **Worktree** | A switch | On or Off, fixed |

A fixed row shows its value alone. Its accessible name ends in "fixed for this chat".

### Permission page

One row per mode by the rules of `accessModes()`: its name and, under it, what it does. A pick closes the sheet. Bypass does not run on the first tap: its row turns to the danger colour and "Turn on Bypass" appears under it. A double tap on the row does not turn it on.

### Model page

A search field, a "Context limit" jump and the models: Favorites first, then each provider under its name. A row is the model's name and its star, and the model in use is bold with a tick right after its name. The stars, the jump and "Adjust" share one right edge. The provider's name stays in the row's accessible name. A row is 44 px high, and a heading stands closer to its own models than to the group above. A long name takes a second line; it never runs under its star. The sheet opens with the model in use in view.

Context limit follows the last model, under a heading that names the model in use, with three shapes (two windows, one window with an editor, one window set in Settings). Of two windows the chosen one is filled and has its tick beside the size, inside the card; when the words need more room (a narrow phone, large text) the two stand one above the other. One line under them says where the chat compacts: "Compacts near 400K · was 200K", without the default ("was") while it is not raised, and "Compacts near the full 1M" for Extended. Nothing there is in the accent colour. A pick goes back one step; a star and a context limit stay.

While a search is typed, the row Enter will choose is outlined and is the box's `aria-activedescendant`: the row the arrows last moved to, otherwise the model in use when it is among the results, otherwise the first result. Escape clears a search before it goes back.

### Usage page

What is left of the plan or key that pays for the chat's next message, large, with its window, reset and a bar; then the other short window and **All accounts**. The chat's own context is apart from it, on its own surface at the bottom of the sheet. The context, the accounts and one account are pages of this page: the header shows their name and a Back arrow, and Android Back and Escape go back one at a time. It is the desktop's usage panel in a sheet; its content and states are in [usage-panel.md](usage-panel.md). The page and the composer show one reading (`stores/context-reading.ts`).

### Tasks

The task and watch list (`RunningTasksList`), one tap from the composer while something runs. Its title is "Running tasks", or "Watches" where the list holds watches only.

## Wording

Every label is one the app already uses, with these exceptions: "Tools", the tool button's name; "Speed", the word for a model with Fast and no levels; "Fast costs more" over the effort bar; "Context 62%", "Plan 6% left" and "Key $0.40 left" on the status line; the Permission line "Asks before every tool", and the sheet title "Watches" where the list holds watches only. The tools keep the desktop composer's accessible names ("Toggle live browser view", "Toggle terminal", "Vault: 1 waiting for you"). The jump in the Model sheet's search row reuses the heading it leads to, "Context limit", with a down arrow; its accessible name names the model, "Go to Context limit for Opus 5.5". The section's heading is "Context limit for" and the model's name, where today it is "Context limit"; in the one-window shapes the sentence under it is as short as the two windows' line: "Compacts near 262K", or "No known limit, so no usage percentage". The label over the first card is the model's name alone.

"Setup" is the tool and the sheet's title. "Fixed for this chat" is in a fixed row's accessible name. The setting that was "Tool access" is named "Permission". "Edits" is short for "Accept edits" on the tool; the page and the accessible names say it in full.

Removed wording: "Chat controls", "Controls", "All chat controls", "Quick controls. Pull up for all controls." (the bar's accessible name becomes "Quick controls").

Accessible names carry the value: "Model: Opus 5.5", "Effort: High, Fast", "Speed: Fast", "Context and usage: this chat's context is 62% full, Plan 6% left", "Permission mode: Bypass", "Setup: Engineer, runs on Dev sandbox, storefront, branch main, Away mode on", "3 tasks running: 2 agents · 1 shell. Open the list".

## Tokens

The design uses the app's theme tokens and no new colour: `--primary` for a selected effort level, the Fast and Away marks and a switch that is on; `--destructive` for Bypass; `--warning` and `--warning-foreground` for the Vault count and its mark on the tool button; `--warning` for the mark that leads the reason Send waits, whose words are `--foreground`; `--border-strong` for the hairline between the chips, the token the composer's own border uses; `--ring` for the marked row. The status line's track and reading keep the desktop ring's colours: neutral foreground while usage is healthy, `--warning` from 70%, `--destructive` above 90% and when over.

## Taps

Counted from the composer to the change being made. What a person reads or changes often is one tap away; what is behind the tool button costs one tap more than an icon on the row did.

| Task | Icon row and Setup (before) | Status line and tools |
| --- | --- | --- |
| Attach a file | 1 | 1 |
| Change reasoning effort | 2 | 2 |
| Change the model | 3 | 2 |
| Read usage | 3 (2 from 80% full) | 1 |
| Change the permission | 2 (Bypass 3) | 3 (Bypass 4) |
| Open the browser, terminal, Vault or task list | 1 | 2 |
| Turn Fast on or off | 3 | 2 |
| Go to Ultrafast (from Standard) | 3 | 3 |
| Turn Away on | 3 | 3 |
| Change the agent, worker, project or branch | 4 | 4 |
| Change the context limit | 4 | 2 to 3, from the Model sheet |

## Trade-offs

- **A tool costs one tap more.** The gain is a composer that is calm at rest, and tools with names: a person new to the app does not have to learn icons.
- **The permission mode is not written on the composer.** Bypass shows on the permission tool once the tools are out; only Away is marked on the closed button.
- **The status line takes a row above the box.** The box is slimmer by the same amount, so the composer is about as tall as the one before.

## Rejected alternatives

- **One sheet with tabs.** It keeps the bucket and adds a second level of choice.
- **Tabs inside Setup.** The phone sheets open pages; tabs would be a new pattern for one sheet.
- **A fifth sheet, "Panels", for Tasks, Browser, Terminal and Vault.** Built first and dropped: the tools are one tap on the desktop composer, and a sheet made each of them two.
- **Attach among the tools.** It is used most, so it keeps its own button (owner, 2026-12-26).
- **The tools as a panel inside the box, or a scrolling row that is always there.** Drawn as mockups. The first moves the box; the second fills it with controls while nobody needs them.
- **The tools in the header.** The Vault moved from the header into the composer area in #1954; this would reverse it.

## Implementation shape

- `phone/MobileComposerControlsSheet.svelte` draws the Setup sheet (`PhoneMenu`) and its pages: Model (`ModelPickerPanel` in `sheet` mode), Permission, Usage (`ContextUsageBar inline`, which shows `UsagePanel`), Agent, Runs on and Project (`ContextPillBar sheetMode` with `menuHosts`), and the task list (`RunningTasksList`). Layers that Back closes first are kept in `ui/sheet-layers.ts`.
- `ModelPickerPanel`'s `sheet` mode lifts its height limit, makes its search row sticky with the "Context limit" jump, puts Context limit after the list under a heading that names the model, scrolls the sheet (not a list of its own) to the checked row as it opens, and outlines the Enter target while a search is typed. The desktop picker does not use the mode and is as it was.
- `phone/ComposerLine.svelte` draws the status line, the effort bar and the tools. `SpeedBolt.svelte` (the bolt, its steps and names), `speed-energy.css` (the glow and sweep behind it) and `SpeedLabel.svelte` are shared with the desktop's effort card. `phone/ComposerToolButton.svelte` is the button, and `phone/composer-tools.ts` holds its marks and the motion. `phone/phone-composer.css` places the parts. `phone/NewChatStart.svelte` is what sits under the words of a new chat, with its rules in `phone/context-line.ts`.
- `composer-shell.ts` names the sheets (`ComposerSheetKind`: model, permissions, usage, setup, tasks) and what the composer is told about tasks (`ComposerTasksState`), the chat's run (`ComposerSetupState`, with its speed in `ComposerSpeedState`) and its reading (`ComposerUsageState`, from the sheet's own `ContextUsageBar`, so the line and the Usage page show one number). `ControlsDock` opens a sheet by kind, or Setup on a row (`setMobileSheetOpen`).
- `phone/quick-controls.ts` keeps the slide's end point (`slideAnswer`), the labels and `taskSummary`.

The desktop composer does not change.

## Acceptance

- Every phone sheet opens with one large thing and at most three more, then More; a menu of plain actions, and Setup, open with rows of one size. Nothing is dropped.
- Android Back and Escape close one layer at a time: a page, a pane of the Usage page or a waiting Bypass, then More, then the sheet.
- Bypass needs a second, separate tap. A double tap on "Bypass" does not turn it on.
- With 390 px of height left by the keyboard, every row of the slash and @ menus can be reached, in a new chat and in one under way, with a long draft and with 200% text.
- A double tap on the tool button, however quick, opens and closes the tools and starts none. A tap on Attach while they come out or go back opens the file picker.
- The line shows a number only when there is a reading, and calls it context. A plan or key is named only when it is nearly used up or refused, and the Usage sheet leads with the same account and figure.
- Attach is visible and in the same place with the tools in, out and on their way, and in a new chat. It is not among the tools.
- Tasks is among the tools without any sheet having been opened: the watches load when the composer mounts.
- Each tool is in the row exactly when it has something to open: Tasks with a task, a watch or a saved watch worker (a new chat included), Browser in a chat under way, Terminal where this viewer can open one, Vault under the desktop chip's rule. Browser, Terminal and Vault open their panel in one tap on the tool; no sheet lists them.
- At 320, 360, 390 and 412 px, in both themes, in a new chat and in a running chat, with the tools in and out, every target is 44 px and no two targets overlap. The text field keeps at least 100 px at 320 px. With 200% text nothing is cut off or covered.
- The tool button, a tool, Escape, Android Back, a tap elsewhere and another chat all put the tools back. A sideways swipe scrolls them and opens no drawer.
- The bottom edge of the box does not move when the keyboard opens, when text wraps, when the circle changes, when the tools come out or when a sheet opens.
- Nothing on a new chat's page has the shape of a text box.
- Typing the first letter changes the circle and moves nothing else. While work runs it also moves Stop to the left of the mic, and at 320 px the text goes above the buttons.
- The mic is on the row and usable with a draft, with only a file attached, in a new chat, while work runs and right after a dictation. It and Send are in the same place in all of them.
- While work runs, Stop is always on the row, with or without a draft and while dictating.
- Every model that offers Fast on the desktop has the bolt on the phone, two taps from the composer, also without effort levels. Setup has no Fast or Speed.
- With the bar open, the bolt can be tapped through every speed on one spot. The bar stays open, the bolt does not move and the bar's level does not change.
- An idle composer runs no animation, except the sheen on the effort word of a chat on Fast or Ultrafast. With reduced motion, a send, an approval and a new chat change with no movement.
- A chat in Bypass says so on the permission tool, in the danger colour; the closed tool button carries no mark for it.
- An approval cannot be given by one stray tap, and Deny is one tap.
- A locked model's page shows "The model is locked for this chat." and nothing to pick.
- No surface is named "Chat controls" or "Controls".
- In the Model sheet's search box, Space types a space, the arrows move the outline without moving focus, and Escape clears a search before it closes the sheet. Enter chooses the row the outline was last moved to, by the arrows or by a pointer resting on a row; before anything has moved it, the model in use when it is among the results, otherwise the first result; with no results it does nothing. The outlined row, the announced row and the row Enter chooses are the same row. The outlined result is fully visible below the search row.
- With text in the search box, the row Enter will choose is outlined before any arrow key is pressed and is the box's `aria-activedescendant`. On Opus 5.5, typing "gpt" outlines the first GPT result.
- The list starts with Favorites. A favorite is listed once and not again under its provider.
- The Model sheet opens with the model in use in view. Opened by a finger while the message field had focus, no page of the sheet shows a focus ring; the first Tab does, whole.
- At 320, 360 and 390 px and with 200% text, the tick of the chosen context limit is inside its card and clear of its words, each quick size is whole inside its own button (the buttons take a second line), and no model name reaches its star.
- Once the list is scrolled, the search row stays at the top of the sheet. Context limit follows the last model. Whenever the picker shows a Context limit section, the search row has a 44 px "Context limit" jump; a tap brings the section fully into view and puts focus on the chosen limit, or on the editor's button where the model has one window (whether it reads "Adjust", "Set limit" or "Done"), or on the section where the window is set in Settings.
- With the keyboard up, the search box is at the top of the sheet with results under it, and the custom cap field is fully visible above the keyboard.
- The Tasks sheet is titled "Watches" when its list holds watches only, and has no back button. If its last watch stops in a new chat, the watch reads "Stopped" until the sheet closes. Focus then lands on the tool button.
- In the light theme the reason Send waits meets 4.5:1, and it is whole at 320 px.
- Setup opens its list. A new chat's note opens the choice it names.
- Every sheet has a visible Close button, closes on Escape and Android Back, and returns focus to the control that opened it.
- Every control is reachable by keyboard and has an accessible name that includes its current value.
