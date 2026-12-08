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

Tap a value to change it. Each sheet answers one question. There is no catch-all.

| Question | You tap | Sheet | Holds |
| --- | --- | --- | --- |
| How does it think? | Model chip | **Model** | The model picker, Speed or Fast mode, Reasoning effort |
| What may it do? | Permission chip | **Permissions** | Tool access, Away mode |
| How full is it? | Usage ring | **Context and usage** | Unchanged |
| Where does it work? | **Setup**, or a name beside it | **Setup** | Agent, Runs on, Project, Branch, Worktree |
| What is running? | The Tasks button | **Running tasks** or **Watches** | The task and watch list |
| What is open beside the chat? | Browser, Terminal or Vault, each its own button | None: the panel opens | |

Nothing is lost: every row, state and rule of today's sheet moves into one of the sheets or onto the context line. The **Chat controls** sheet, its name, the word "Controls" on the context line, the small effort and tool access popover, and the bar's pull-up gesture are removed.

## The composer

The composer keeps its three rows and its height: the input row (56 px), the quick bar (44 px) and the context line (32 px). The input row does not change: its buttons stay 40 px circles, each inside a 44 px tap area, as today. Every target on the bar and the line is at least 44 by 44 px, as today.

### Quick bar

Three cells, the same three in every chat, before and after the first message:

1. **Model chip**: the model name, a dot, the effort level, a chevron ("Opus 5.5 · High"). A bolt marks Fast, two bolts mark Ultrafast. Tap: the Model sheet.
   - The level shown is the level that runs. A level the person pinned is in the full text colour. When effort is on Auto, the chip shows the level Auto picks (the level inside today's "Auto (High)") in the muted text colour and a lighter weight, and the accessible name says "reasoning effort Auto (High)". The word "Auto" never appears on this chip, so it cannot be read as the permission mode beside it.
   - When a model has no adjustable effort, or Auto's level is not known, the chip shows the model name alone.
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

Every sheet uses the bottom sheet the app has now: grab handle, title, a visible 44 px Close button, drag down or tap outside to close, Escape and Android Back, inset grouped rows, focus trapped while open and returned to the control that opened it. Each is as tall as its content, up to the limit today's fitted sheet has (85% of the screen, `.mcp.fit`). The Model sheet is the exception: it is today's full-height sheet, whose top edge sits 56 px under the status bar as Chat controls' does, so it does not change height while a person searches. A locked model's sheet has nothing to search and fits its content like the others.

One rule covers what happens after a tap inside a sheet:

> **A pick takes you back one step. A switch stays put.**

A pick is a choice from a list. Where "one step back" lands depends on where the list was opened, and it is what each of these does today:

| The pick | Where it lands |
| --- | --- |
| A model, an effort level or a tool access mode, on a sheet opened from a chip | The composer, with the new value on the chip |
| An agent, a worker or a project, on a page opened from a name on the line | The composer, with the new name on the line |
| The same, on a page opened from the Setup list | The Setup list |
| A branch or a workspace folder, in a menu that opens in place | The menu closes and the Setup list stays, whether Setup was opened by its button or by a name |

A switch is on or off: Fast mode, Away mode and Worktree. The sheet stays open, so the person sees the result.

Two picks also stay put, because they do today and because a person tries more than one position before leaving:

- **Speed** (Standard, Fast, Ultrafast). The notice that a change waits for the next message needs the sheet open to show.
- **Context limit** inside the model picker, whose "Adjust" editor opens under it.

The top of the Model sheet holds one of each kind, always in the same order: Speed or Fast mode first, which stays; Reasoning effort under it, which closes. Effort closes because changing it is two taps today (the bar's effort popover closes on a pick) and the chip shows the result at once. The Auto pill is an effort pick like the levels: a tap on it closes the sheet too. A tap on the level or the pill that is already chosen changes nothing and closes the sheet, as it does in today's popover (`pickEffort`).

**With a keyboard**, wherever a pick closes the sheet or its page (effort levels, tool access modes, the Setup pages), the arrow keys move focus without choosing. Enter, Space or a tap chooses. A person can read every option before the sheet closes. The two picks that stay put keep the keys they have today, because nothing closes under the person: in Context limit the arrow keys choose, as a radio group's do (`ModelPickerPanel`), and the Speed segments are reached with Tab and chosen with Enter or Space.

The search box in the Model sheet keeps the picker's keys as they are today (`onSearchKeydown`), because a person typing must not lose the box. Space types a space. The Up and Down arrows move an outline through the results without moving focus out of the box; nothing is chosen. Enter, or the phone keyboard's Go key, chooses one row and closes the sheet (`effectiveHighlighted`):

- the row the outline was last moved to, by the arrows or by a mouse or trackpad pointer resting on a row (`onmouseenter`, as today);
- before anything has moved it, the model in use when it is among the results;
- otherwise the first result;
- with no results ("No models found"), nothing, and the sheet stays open.

Escape clears the search when there is one; with an empty box it closes the sheet. The outlined result scrolls into view below the search row, never under it (the row's own height is its scroll margin).

One thing is new here. Today the outline is drawn only after an arrow key has moved it, so a person who types "gpt" while on Opus 5.5 cannot see that Enter will switch to the first GPT result. In this sheet, while there is text in the search box, the row Enter will choose carries the outline from the first letter and is the box's `aria-activedescendant`, so a screen reader announces it too. The outline, the announced row and the row Enter chooses are always the same row. The outline is the app's focus ring (2 px, `--ring`), not the picker's 1 px desktop outline. With an empty box nothing is outlined until an arrow or a pointer moves it, as today. The desktop picker is not changed.

Back, Escape and Android Back follow today's `back()`: on a page opened from a list they return to the list; anywhere else they close the sheet.

### Model

Everything under the sheet's title scrolls as one, on every phone. Nothing scrolls inside anything else, and the one thing that holds its place is the search row, once the list is scrolled under it. Top to bottom:

1. **How the model in use runs**, in view when the sheet opens. A label over the card names that model: its provider glyph and its name ("Opus 5.5"), in the size and colour of the list's provider headings. The sheet covers the chip, so this label is what says whose Speed, effort and Context limit these are, whether or not the model's row is in view.
   - **When the chat was rerouted**, two models are in play and nothing about that changes. Today the chip names the model that answered, and the picker shows "Running B instead of A" (`modelNotice`); Speed and Context limit belong to the chosen model A (`modelValue`), and the effort levels can come from the model that answered (`resolveEffortModel`). The label over the card names the chosen model A, the one the list checks and the Context limit heading names. The notice stays in the picker, under the search box. When the effort levels come from B, the Reasoning effort row is named "Reasoning effort for B", so no row is read as belonging to the wrong model.
   - **Speed** or **Fast mode**, by today's rules. Where a model has three speeds it is today's stacked Speed row: the name, one line under it, then Standard, Fast and Ultrafast at full width. The line is the price the app shows today (`ultrafastCost`: "Ultrafast uses about 8x the plan allowance" on a plan, "Ultrafast costs several times the Standard price" on an API key). It never leaves: Speed stays open so a person can try a second speed, and the price is there for that try too. Otherwise it is the Fast mode switch with "Higher price", which stays as well.
   - When a change made during a turn waits for the next message, today's notice shows under the control it is about, inside the same row: under the three speeds ("Fast speed applies from your next message. This turn finishes at its current speed.", `speedAppliesNotice`) or under the Fast mode switch ("Fast mode turns on with your next message. This turn finishes at its current speed.", `fastAppliesNotice`). Today it is a note under the whole group; price and notice both show, as they do today.
   - **Reasoning effort**: the Auto pill and the level segments, as today. While Auto is on, the outlined segment is the model's default, the level Auto runs.
2. **The model picker** the app has now (`ModelPickerPanel`), at its full height and in its own order: the search box, the model notice when there is one, Favorites, then every other model under its provider heading (two-line rows with their stars), then Context limit in the shape the model has today (below). A favorite is listed once, under Favorites, and not again under its provider, as today; its second line still names the provider. Six things change in the picker:
   - Its height limit (`--mpp-height`) is lifted, so its list no longer scrolls by itself.
   - **It no longer opens on the model in use.** Today the list scrolls itself to the checked row. Here the sheet opens on Speed and effort, and the list starts at Favorites; a model that is not a favorite can be below the fold. The label over the first card takes that cue's place, and the checked row is where it always was in the list.
   - The search row holds to the top of the sheet once the list is scrolled under it.
   - **Context limit moves.** Today it is fixed under the list and in view the moment the picker opens. Here it follows the last model, because a fixed block under one scrolling sheet was measured and left three models in view. So that it is never a hunt, the search row carries a **"Context limit" jump** at its right edge whenever the picker shows that section: a 44 px target that scrolls the sheet to Context limit and puts focus there. With a short list or a search, Context limit is in view without it; the jump keeps its place in the row then too, and still moves focus.
   - **Context limit says whose it is.** Its heading reads "Context limit for Opus 5.5". A search can leave only other models' rows in view, and the limit still belongs to the model in use.
   - **While a search is typed, the row Enter will choose is outlined** (see "With a keyboard").

**Context limit, three shapes.** The picker shows one of three sections under the list, by today's rules (`contextControl`, `modelWindow`). The sheet keeps all three, and the jump has a place to put focus in each:

| The model has | The section shows | The jump puts focus on |
|---|---|---|
| Two windows (Standard and Extended) | The two choices; "Adjust" opens the cap editor under them | The chosen limit |
| One window that can be set here, known or not | "200k. The chat compacts near this limit." with "Adjust", or "Opus has no known context limit, so no usage percentage." (the sentence names the model in use) with "Set limit" | The editor's button, whatever it reads: "Adjust", "Set limit", or "Done" while the editor is open |
| One window set in Settings | The same sentence, ending "Change it in Settings → Providers." or "Set one in Settings → Providers.", and no button | The section itself, which is read out |

**Room for the list.** Measured in the mockup on a 760 px phone, before any scrolling: six models with a Fast mode model, five with a three-speed model, and four and part of a fifth while the speed notice shows. On a 560 px screen it shows two and part of a third, and one flick brings the list up under the search row. (Today's model page is the picker alone and shows about eight.)

**The keyboard.** A tap on the search box scrolls it to the top of the sheet. The picker is never shorter than the sheet's body, so this works with one result as well as with thirty. The sheet ends at the keyboard's top edge, its own top edge does not move, and the results and Context limit are under the search box. The custom cap field is scrolled into view above the keyboard the same way.

When effort cannot be changed, the segments give way to the sentence the app shows today, in the same place:

- "Reasoning effort capabilities are not known yet. Refresh models in provider settings to try again."
- "Adjustable reasoning effort is not available for this model in AI Shuffle."

When the model is locked, the sheet shows the model's row with a lock, the sentence "The model is locked for this chat." and nothing to pick: no list, no effort, no speed. This is what the catch-all sheet shows today.

Picking a model closes the sheet, as the model page does today. If the new model has different effort levels, the chip shows the level that will run. A tap on a star adds or removes a favorite and leaves the sheet open, as today.

### Permissions

1. **Tool access**: a radio list, one row per mode, in the order and under the rules of `accessModes()` (Auto appears only when the model supports it). Each row has the mode's icon, its name (`ACCESS_LABEL`) and one line that says what it does, shown before the tap. The four lines read in one voice, each saying what the mode does. Auto and Accept edits use the descriptions the app has in `session-scope.ts`, and Bypass uses the phone's own line (`ACCESS_LINE`). "Asks before every tool" is new: the app's line, "Confirm before tools", is an instruction where the other three are descriptions. Auto does not use the phone's "Model checks each call", because the provider does the checking and the line should say what happens to a safe call:

   | Mode | Line |
   | --- | --- |
   | Ask first | Asks before every tool |
   | Auto | The provider checks each tool call and approves safe ones |
   | Accept edits | File edits run without asking; every other tool asks |
   | Bypass | Runs every tool unasked |

   The Bypass row is in the danger colour, so it reads as the risky one before it is chosen, not after. A pick closes the sheet at once, as the popover does today. While the change is being saved the chip on the bar shows a spinner; if the sheet is opened in that moment its rows are disabled and it says "Saving", as today. If the change fails, the chip keeps the old mode and the app shows the message it shows today ("Permission change failed"). Nothing new is added for errors. Each line is its row's description for screen readers, and the arrow keys move between rows without choosing one.
2. **Away mode**: the switch, with a sub-line that says what it takes over ("Answers questions for you. Approval requests are declined.", or "Available after the first message", or "On for all chats"). It stands apart from the list with a wider gap, because it is the one control on this sheet that stays.

### Context and usage

The content is unchanged: the context window, the plan limits and the provider usage, drawn by the component that draws them today (`ContextUsageBar inline`, which Chat controls' own Context and usage page uses).

The ring and the sheet show one reading. The sheet opens on the numbers the ring already has (`stores/context-reading.ts`) and does not read the chat a second time, so the two cannot disagree and the sheet has no loading step of its own. A count pushed during a turn lands in that reading once, whichever copy sees it first: the last one a turn pushed stays on the chat after the turn-end read replaced it, and a sheet opened later must not put it back. A chat that is left gives up its reading, so coming back to it shows the estimate until the new read lands, not the count from before.

What changes is the sheet round it and where it opens from. Today the ring in a running chat opens a floating panel of its own (`ContextUsageBar bottomSheet`, `.usage-popover`), which has no title, no Close button and no Android Back. The phone stops using that panel. The ring opens the same fitted sheet as Permissions and Setup: up to 85% of the screen, titled "Context and usage", with the 44 px Close button, Escape and Android Back, and focus returned to the ring. The ring is on the bar before the first message too, so one sheet replaces both the floating panel and the page inside Chat controls.

### Setup

Setup hosts the same component the sheet's Setup group hosts today (`ContextPillBar` in sheet mode), so its rows, states and rules are today's:

| Row | New chat | Chat under way |
| --- | --- | --- |
| **Agent** | Opens the Agent page | Opens the Agent page |
| **Runs on** | Opens the Runs on page | "Move to another worker": opens that page, with today's confirm before a move that commits and pushes. When the chat cannot move: fixed, with a lock. |
| **Project** | No project yet: opens the Project page. Project chosen: opens Workspace folders in place. | Opens Workspace folders in place ("Add project"; "Folders apply to this chat. Changes take effect on the next turn."). |
| **Branch** | Opens its menu in place, with "New branch". | In the main checkout: opens its menu in place, as in a new chat. In a worktree: fixed, with a lock (`branchChangeable`). |
| **Worktree** | A switch. | Fixed On or Off, with a lock. |

Branch and Worktree show only for a project that is a git repository. A running chat with no project shows Agent and Runs on; a new chat also shows Project, to choose one. Every gate the app has today stays as it is: the branch is also read-only in a remote chat, a degraded chat and a subagent's chat (`showBranch`), and this design changes none of them.

A fixed row (Branch, Worktree, or Runs on in a chat that cannot move) says "Fixed for this chat" under its name. Those are the words a fixed branch's accessible name uses today ("Branch main, fixed for this chat"). The sentence a mouse user sees today, "Checkout is fixed for this chat", is a hover title, which a phone never shows; Setup puts the reason on the row instead. There is no line under the whole list, so nothing says the checkout is fixed in a chat whose branch can still change.

A Setup row with a line under its name (a fixed Branch, Worktree or Runs on, and a Runs on that can move) puts the name and its value on the first line and runs the line under both. So "Fixed for this chat" and "Move to another worker" are whole at every width and take no room from the value. Today the Runs on caption sits in the name's column and is cut short on a narrow phone ("Move to anoth…"). The value shortens with an ellipsis when it has to: a worktree's branch name is often long ("chore/task-4f2a9c1e-postcode-check"), and the row's accessible name still carries it in full.

A row that opens a page has a right chevron. A row whose menu opens in place has a down chevron. A fixed row has a lock. A page opened from the list has today's icon-only back button, labelled "Back to Setup" for screen readers.

### Tools and tasks

There is no sheet for the tools. Browser, Terminal and Vault are buttons on the context line (above), and each opens its own panel, as the desktop composer's buttons do. An earlier draft of this design put them in a fifth sheet, "Panels"; it was dropped because it hid three one-tap tools behind a second tap and a word that named nothing.

**Tasks** is the one tool with a list, so its button opens a sheet: the task and watch list the old sheet opened (`RunningTasksList`), now a sheet of its own with no back button, because the person came from the composer. Its groups (tasks, watches, finished) are inset cards on the sheet's surface, like the rows of Setup and Permissions. A task's title takes the row's width, with the time and the worker on one line under it ("4m 15s · DesktopWorker"), as a watch row is laid out; a swarm keeps one line, because its name is the button that opens its tasks. The filter (All, Agents, Shell, Watches) is drawn as the sheets' segmented control, flush with the search field. Its title says what the button promised: "Running tasks" while tasks are running, as today, and "Watches" where the list holds watches only (today that page is titled "Running tasks" too, over a list with no task in it; this is a wording change). The button's accessible name carries today's row text: "3 tasks running: 2 agents · 1 shell. Open the list", "2 watches: 1 paused. Open the list".

If the last watch is stopped while its list is open in a new chat, the list stays and the watch reads "Stopped" until the sheet closes, as it does today. If no task, watch or saved watch worker is left then, the Tasks button is gone from the line when the sheet closes, and focus lands on "Setup", the nearest control still there.

## Wording

Every label is one the app already uses, with two exceptions: the Tool access line "Asks before every tool", and the sheet title "Watches" where the list holds watches only. The tool buttons keep the desktop composer's accessible names ("Toggle live browser view", "Toggle terminal", "Vault: 1 waiting for you"). The jump in the Model sheet's search row reuses the heading it leads to, "Context limit", with a down arrow; its accessible name names the model, "Go to Context limit for Opus 5.5". The section's heading is "Context limit for" and the model's name, where today it is "Context limit"; in the one-window shapes the heading takes the words "Context limit" from the start of today's sentence and the rest of the sentence is unchanged. The label over the first card is the model's name alone.

"Setup" is today's group heading, promoted to a button and a sheet title. "Fixed for this chat" is today's accessible wording for a fixed row, now visible on the row. "Permissions" is the sheet title; "Tool access" stays the name of the setting inside it, next to Away mode.

Removed wording: "Chat controls", "Controls", "All chat controls", "Quick controls. Pull up for all controls." (the bar's accessible name becomes "Quick controls").

Accessible names carry the value: "Model: Opus 5.5, reasoning effort Auto (High)", "Permission mode: Bypass, Away mode on", "Context and usage — 52% of context window used", "Setup: Engineer, runs on Dev sandbox, storefront, branch main", "3 tasks running: 2 agents · 1 shell. Open the list".

## Tokens

The design uses the app's theme tokens and no new colour: `--primary` for a selected effort level, the Fast and Away marks and a switch that is on; `--muted-foreground` (and regular weight) for a level Auto picked; `--destructive` for Bypass; `--warning` and `--warning-foreground` for the Vault count on the line; `--warning` for the mark that leads the reason Send waits, whose words are `--foreground`; `--border-strong` for the hairline between the chips, the token the composer's own border uses; `--ring` for the marked row. The usage ring keeps today's colours: neutral foreground while usage is healthy, `--warning` from 70%, `--destructive` above 90% and when over.

## Taps, before and after

Counted from the composer to the change being made. "+ close" means the sheet stays open and has to be dismissed.

| Task | Today | This design |
| --- | --- | --- |
| Change the model | 2 | 2 |
| Change reasoning effort | 2 | 2 |
| Turn Fast mode on, or change speed | 2 + close | 2 + close |
| Change the context limit | 2 + close | 2 + close when it is in view; 3 + close with a long list (the jump, then the limit) |
| See the permission mode in a running chat | 1 | 0 |
| Change tool access, new chat | 2 | 2 |
| Change tool access, running chat | 2 + close | 2 |
| Check usage and plan limits before the first message | 2 | 1 |
| Change the agent or the project, new chat | 2 | 2 |
| Change the branch, new chat | 3 + close | 3 + close |
| Change the branch, running chat in the main checkout | 2 + close | 2 + close |
| Change the agent in a running project chat | 3 + close | 3 + close |
| Move a project chat to another worker | 3 + close | 3 + close |
| Open the terminal or the browser | 2 | 1 |
| Open the Vault when it waits for you | 2 | 1 |
| Open the task list | 2 | 1 |
| Open the watch list from a new chat | 2 | 1 |

Seven tasks take fewer taps than today. One can take one more: the context limit, when the model list is long enough to push it out of view (see Trade-offs). Every other task takes the same.

## Trade-offs

- **Changing both the model and its effort means opening the Model sheet twice.** A pick closes the sheet. The common case, one change, is fastest that way, and one rule for every pick is easier to learn than a sheet that sometimes stays.
- **Speed and effort come before the model list, so fewer models show at first.** The sheet opens on the two settings of the model in use, and four to six models show under them on an ordinary phone where today's model page shows about eight. Favorites come first, so the models a person switches between are the ones in view. The rest is one flick away and the search row holds to the top once it is scrolled. Putting the list first would bury Speed and effort under every model the person has.
- **Context limit is no longer always in view.** Today it is fixed under the model list. Here it follows the last model: in view at once with a short list or a search, and one tap on the search row's "Context limit" jump away with a long one, which is one tap more than today. It is the least used control on the sheet, and keeping it fixed was measured and dropped: it left three models in view on an ordinary phone and none on a short one.
- **The list no longer opens on the model in use.** Today the model page scrolls to the checked row. Here it opens on Speed and effort, and a model that is not a favorite can be below the fold. The label over the first card names the model, and making it a favorite puts its row in view.
- **Speed and effort scroll away with the list.** Nothing on the sheet is pinned except the search row, so there is one scroll and no list inside a list. A person who scrolled down to find a model scrolls back up to change effort.
- **The top of the sheet holds one control that stays and one that closes.** Speed stays; an effort level closes the sheet. The two rows look alike, and that is a real cost. The order is always the same (stays on top, closes under it) and each matches the fastest way to do that job today. Making effort stay would turn today's two-tap change into two taps and a close.
- **The chip shows the level Auto picked, not the word "Auto".** The muted colour and lighter weight mark a level the person did not pin. Someone who misses the colour finds the lit Auto pill in the Model sheet, and a screen reader hears "Auto (High)". Today's cell says "Auto" and never says which level runs.
- **Speed and effort are at the top of a tall sheet, not under the thumb.** They are in view the moment the sheet opens, which was judged to matter more than reach: a strip pinned at the bottom left the list three models on an ordinary phone.
- **The tool buttons are icons with no words.** Four buttons with words do not fit beside the names. They are the desktop composer's icons, in the same order, and each has its accessible name. The cost is that a person new to the app learns four icons.
- **The tool buttons take room from the names.** With all four showing, a long branch is cut sooner than on a line with names alone, and on the narrowest phone only the first name may stay. "Setup" shows every name in full.
- **The permission chip's sideways step works only in a new chat, as today.** In a running chat the chip is new, and a swipe on it does nothing. Changing the mode mid-chat stays a deliberate two taps.
- **The left side of the line changes with the chat.** A tool button shows only when it has something to open: Browser and Vault arrive with the first message, Tasks with a task or a watch. "Setup" on the right and the names in the centre do not move when they do.
- **Agent and worker are not named on the line in a project chat.** They are behind "Setup", in the same number of taps as today. The line cannot hold four names at 360 px.
- **On a 320 px phone with a long model name and every badge on, the chevrons, the usage number and the permission icon hide and the model name shortens,** and "Setup" is its icon once the branch has shortened as far as it goes and the line is still too wide. In Bypass, which keeps its shield, and over the limit, which keeps "Over", the effort level leaves the chip as well. The ring still shows the fill and its colour, each control keeps its accessible name, and the permission word is whole.
- **The names are centred in the room that is left, not on the screen.** With tool buttons on the left and "Setup" on the right, the names sit between them; with no tool showing they are centred on the line as today.

## Declined

- **A confirm step before Bypass.** Today Bypass is one tap with no confirmation. Adding one is a product change outside this split. The design already improves on today: the row says what Bypass does before the tap, in the danger colour, and the composer shows Bypass for as long as it is on.

## Rejected alternatives

- **One sheet with tabs.** It keeps the bucket and adds a second level of choice.
- **Tabs inside Setup.** The phone sheets use a list that opens pages; tabs would be a new pattern for one sheet.
- **A fifth sheet, "Panels", for Tasks, Browser, Terminal and Vault.** Built first and dropped: the tools are one tap on the desktop composer, and a sheet made each of them two.
- **The tools in the attach (+) menu.** Attaching a file would become two taps.
- **The tools in the header.** The Vault moved from the header into the composer area in #1954; this would reverse it.
- **"Setup" on the left.** Tried first; the tool buttons are the ones a thumb reaches for most, and the left edge is where the desktop composer has them.
- **Four bar cells.** They do not fit 360 px with real model names.
- **A swipe on the model chip to step effort.** It would be a new gesture with no visible hint. Effort by tap is two taps, as today.

## Implementation shape

- `phone/MobileComposerControlsSheet.svelte` draws the quick bar (the three cells, the fit measurement, the permission step) and one sheet shell (scrim, grab handle, title, Close, drag to close, focus trap, page history and back) with a body per sheet: Model (speed, effort, then `ModelPickerPanel` in its `sheet` mode), Permissions, Context and usage (`ContextUsageBar inline`; the floating `bottomSheet` mode is removed, and the ring and the inline copy share one reading through `stores/context-reading.ts`), Setup (`ContextPillBar sheetMode` with `menuHosts`, and its Agent, Runs on and Project pages) and the task list (`RunningTasksList`). `openSetupRow` keeps its three cases.
- `ModelPickerPanel`'s `sheet` mode lifts its height limit, makes its search row sticky with the "Context limit" jump, puts Context limit after the list under a heading that names the model, drops the scroll to the checked row, and outlines the Enter target while a search is typed. The desktop picker does not use the mode and is as it was.
- `phone/ComposerContextLine.svelte` draws the line: the tool buttons, the names and "Setup", and measures its own fit. `phone/context-line.ts` keeps its rules for the names.
- `composer-shell.ts` names the sheets (`ComposerSheetKind`: model, permissions, usage, setup, tasks) and what the sheet tells the line about tasks (`ComposerTasksState`). `ControlsDock` opens a sheet by kind, or Setup on a row (`setMobileSheetOpen`).
- `phone/quick-controls.ts` keeps `stepValue`, the labels and `taskSummary`. The pull-up gesture and its module (`mobile-panel-gesture.ts`) are gone.

The desktop composer does not change.

## Acceptance

- At 320, 360 and 390 px, in both themes, in a new chat and in a running chat, with the longest model, effort and permission words, Ultrafast, Away mode, a long branch and a Vault count: the composer is the same height as today, and every target on the bar and the line is at least 44 by 44 px, measured as the target's own bounds. No two targets' bounds intersect, between the bar and the line included. The input row's buttons keep today's 44 px tap area round a 40 px circle.
- The same holds at 320 px for a new chat with three names on the line, "Create an agent to start" and a live watch: the reason is whole on no more than two lines, "Setup" is its icon before the reason wraps, and the Tasks button stays.
- Over the limit, "Over" is on the bar at every width.
- The permission word is whole at every width. A running chat in Bypass shows "Bypass" with the crossed shield in the danger colour.
- The usage ring is on the bar before the first message, with an unknown window, and over the limit, in today's colours at each level.
- The Tasks button is there without any sheet having been opened: the watches load when the composer mounts.
- Each tool button is on the line exactly when it has something to open: Tasks with a task, a watch or a saved watch worker (a new chat included), Browser in a chat under way, Terminal where this viewer can open one, Vault under the desktop chip's rule. Browser, Terminal and Vault open their panel in one tap; no sheet lists them.
- The tool buttons are on the left, the names are centred between the sides, and "Setup" is on the right, in every chat. On a screen 480 px wide or less, a chat under way shows no names, only the tool buttons and the icon of "Setup".
- A locked model's chip opens the Model sheet with "The model is locked for this chat." and nothing to pick.
- No surface is named "Chat controls" or "Controls".
- Each setting has one sheet. No setting appears in two sheets, and none has a popover.
- Every row, state and string of today's sheet is present in a sheet or on the line: Worktree, Workspace folders, the in-place Branch menu, the watches-only and preference-only task states, the Vault's states, the terminal's reason, the usage ring's four states and three colours, the saving state of tool access, the effort sentences, the locked-model sentence, the Ultrafast price line, the context cap editor, the notice that a speed change waits for the next message.
- A pick returns one step and a switch stays, in every sheet, as the table in "The sheets" says. A pick in an in-place menu leaves the Setup list open. Speed and Context limit stay open; an effort level and the Auto pill close, also when the tap changes nothing.
- Where a pick closes the sheet or its page, arrow keys move focus and choose nothing; Enter, Space or a tap chooses. Context limit and Speed keep today's keys.
- In the Model sheet's search box, Space types a space, the arrows move the outline without moving focus, and Escape clears a search before it closes the sheet. Enter chooses the row the outline was last moved to, by the arrows or by a pointer resting on a row; before anything has moved it, the model in use when it is among the results, otherwise the first result; with no results it does nothing. The outlined row, the announced row and the row Enter chooses are the same row. The outlined result is fully visible below the search row.
- With text in the search box, the row Enter will choose is outlined before any arrow key is pressed and is the box's `aria-activedescendant`. On Opus 5.5, typing "gpt" outlines the first GPT result.
- When the sheet opens, the label over the first card names the model in use, and the Context limit heading names it too.
- In a rerouted chat the label and the Context limit heading name the chosen model, the picker shows "Running B instead of A", and the Reasoning effort row names the model its levels come from when that is the other one.
- The Model sheet's top edge does not move while a person searches. Everything under its title scrolls as one, and no part scrolls inside another. Speed or Fast mode and Reasoning effort are fully in view when it opens.
- On a 760 px viewport, with a three-speed model and the speed notice showing, at least four models and part of a fifth are in view before any scrolling.
- The list starts with Favorites. A favorite is listed once and not again under its provider.
- Once the list is scrolled, the search row stays at the top of the sheet. Context limit follows the last model. Whenever the picker shows a Context limit section, the search row has a 44 px "Context limit" jump; a tap brings the section fully into view and puts focus on the chosen limit, or on the editor's button where the model has one window (whether it reads "Adjust", "Set limit" or "Done"), or on the section where the window is set in Settings.
- With the keyboard up, the search box is at the top of the sheet with results under it, and the custom cap field is fully visible above the keyboard.
- Speed shows today's price line for the way the route is billed, before and after a change. While a speed change waits for the next message, the notice shows under the speeds, or under the Fast mode switch, with the price line still showing.
- A Setup row's line under its name ("Fixed for this chat", "Move to another worker") is whole on one line at 320 px, under a branch or worker name of any length. A chat in the main checkout shows that on Worktree only, unless one of today's gates makes the branch read-only too.
- The ring opens "Context and usage" in the shared sheet, with a title, a Close button and Android Back, before and after the first message. The phone has no floating usage panel.
- The Tasks sheet is titled "Watches" when its list holds watches only, and has no back button. If its last watch stops in a new chat, the watch reads "Stopped" until the sheet closes. If the Tasks button is gone by then, focus lands on "Setup".
- In the light theme the reason Send waits meets 4.5:1. Its warning mark shows at every width and step, and the reason is on no more than two lines at 320 px.
- "Setup" opens the list. Each name does what its Setup row does: a page with no back button, or the list with the row in view.
- Every sheet has a visible Close button, closes on Escape and Android Back, and returns focus to the control that opened it.
- Every control is reachable by keyboard and has an accessible name that includes its current value.
