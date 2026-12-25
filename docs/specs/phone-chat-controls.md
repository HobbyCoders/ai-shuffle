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

The composer is for writing. Everything about how the chat runs is one tap away, behind the name of the model.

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
3. **Setup**, a word at the right: the model that runs. It opens the Setup sheet, where every other setting is. Bypass and Away mode are said on it as well, because they change what the chat may do; Bypass is never shown while the chat's own setting is still loading. When the row runs out of room the word becomes the sliders icon. Its accessible name always carries every value.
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

### Tasks

**Tasks** is the one tool with a list, so its button opens a sheet: the task and watch list (`RunningTasksList`), with no back button, because the person came from the composer. Its title says what the button promised: "Running tasks" while tasks are running and "Watches" where the list holds watches only. The button's accessible name carries the counts: "3 tasks running: 2 agents · 1 shell. Open the list", "2 watches: 1 paused. Open the list".

If the last watch is stopped while its list is open in a new chat, the list stays and the watch reads "Stopped" until the sheet closes. If no task, watch or saved watch worker is left then, the Tasks button is gone when the sheet closes, and focus lands on Setup.

## Wording

Every label is one the app already uses, with two exceptions: the Tool access line "Asks before every tool", and the sheet title "Watches" where the list holds watches only. The tool buttons keep the desktop composer's accessible names ("Toggle live browser view", "Toggle terminal", "Vault: 1 waiting for you"). The jump in the Model sheet's search row reuses the heading it leads to, "Context limit", with a down arrow; its accessible name names the model, "Go to Context limit for Opus 5.5". The section's heading is "Context limit for" and the model's name, where today it is "Context limit"; in the one-window shapes the heading takes the words "Context limit" from the start of today's sentence and the rest of the sentence is unchanged. The label over the first card is the model's name alone.

"Setup" is today's group heading, promoted to a button and a sheet title. "Fixed for this chat" is today's accessible wording for a fixed row, now visible on the row. "Permissions" is the sheet title; "Tool access" stays the name of the setting inside it, next to Away mode.

Removed wording: "Chat controls", "Controls", "All chat controls", "Quick controls. Pull up for all controls." (the bar's accessible name becomes "Quick controls").

Accessible names carry the value: "Model: Opus 5.5, reasoning effort Auto (High)", "Permission mode: Bypass, Away mode on", "Context and usage — 52% of context window used", "Setup: Engineer, runs on Dev sandbox, storefront, branch main", "3 tasks running: 2 agents · 1 shell. Open the list".

## Tokens

The design uses the app's theme tokens and no new colour: `--primary` for a selected effort level, the Fast and Away marks and a switch that is on; `--muted-foreground` (and regular weight) for a level Auto picked; `--destructive` for Bypass; `--warning` and `--warning-foreground` for the Vault count on the line; `--warning` for the mark that leads the reason Send waits, whose words are `--foreground`; `--border-strong` for the hairline between the chips, the token the composer's own border uses; `--ring` for the marked row. The usage ring keeps today's colours: neutral foreground while usage is healthy, `--warning` from 70%, `--destructive` above 90% and when over.

## Trade-offs

- **Permissions and usage are one tap further away.** They were on the bar; they are in Setup now. The row shows only what changes what the chat may do (Bypass, Away). The gain is a composer that is calm at rest.
- **Changing both the model and its effort means opening the Model sheet twice.** A pick closes the sheet. The common case, one change, is fastest that way, and one rule for every pick is easier to learn than a sheet that sometimes stays.
- **Speed and effort come before the model list, so fewer models show at first.** The sheet opens on the two settings of the model in use, and four to six models show under them on an ordinary phone where today's model page shows about eight. Favorites come first, so the models a person switches between are the ones in view. The rest is one flick away and the search row holds to the top once it is scrolled. Putting the list first would bury Speed and effort under every model the person has.
- **Context limit is no longer always in view.** Today it is fixed under the model list. Here it follows the last model: in view at once with a short list or a search, and one tap on the search row's "Context limit" jump away with a long one, which is one tap more than today. It is the least used control on the sheet, and keeping it fixed was measured and dropped: it left three models in view on an ordinary phone and none on a short one.
- **The list no longer opens on the model in use.** Today the model page scrolls to the checked row. Here it opens on Speed and effort, and a model that is not a favorite can be below the fold. The label over the first card names the model, and making it a favorite puts its row in view.
- **Speed and effort scroll away with the list.** Nothing on the sheet is pinned except the search row, so there is one scroll and no list inside a list. A person who scrolled down to find a model scrolls back up to change effort.
- **The top of the sheet holds one control that stays and one that closes.** Speed stays; an effort level closes the sheet. The two rows look alike, and that is a real cost. The order is always the same (stays on top, closes under it) and each matches the fastest way to do that job today. Making effort stay would turn today's two-tap change into two taps and a close.
- **Speed and effort are at the top of a tall sheet, not under the thumb.** They are in view the moment the sheet opens, which was judged to matter more than reach: a strip pinned at the bottom left the list three models on an ordinary phone.
- **The tool buttons are icons with no words.** Four buttons with words do not fit the row. They are the desktop composer's icons, in the same order, and each has its accessible name. The cost is that a person new to the app learns four icons.

## Declined

- **A confirm step before Bypass.** Today Bypass is one tap with no confirmation. Adding one is a product change outside this split. The design already improves on today: the row says what Bypass does before the tap, in the danger colour, and the composer shows Bypass for as long as it is on.

## Rejected alternatives

- **One sheet with tabs.** It keeps the bucket and adds a second level of choice.
- **Tabs inside Setup.** The phone sheets use a list that opens pages; tabs would be a new pattern for one sheet.
- **A fifth sheet, "Panels", for Tasks, Browser, Terminal and Vault.** Built first and dropped: the tools are one tap on the desktop composer, and a sheet made each of them two.
- **The tools in the attach (+) menu.** Attaching a file would become two taps.
- **The tools in the header.** The Vault moved from the header into the composer area in #1954; this would reverse it.

## Implementation shape

- `phone/MobileComposerControlsSheet.svelte` draws one sheet shell (scrim, grab handle, title, Close, drag to close, focus trap, page history and back) with a body per sheet: Model (speed, effort, then `ModelPickerPanel` in its `sheet` mode), Permissions, Context and usage (`ContextUsageBar inline`; the floating `bottomSheet` mode is removed, and the ring and the inline copy share one reading through `stores/context-reading.ts`), Setup (`ContextPillBar sheetMode` with `menuHosts`, and its Agent, Runs on and Project pages) and the task list (`RunningTasksList`). `openSetupRow` keeps its three cases.
- `ModelPickerPanel`'s `sheet` mode lifts its height limit, makes its search row sticky with the "Context limit" jump, puts Context limit after the list under a heading that names the model, drops the scroll to the checked row, and outlines the Enter target while a search is typed. The desktop picker does not use the mode and is as it was.
- `phone/ComposerContextLine.svelte` draws the tools and Setup, and `phone/phone-composer.css` places the row. `phone/NewChatStart.svelte` is what sits under the words of a new chat, with its rules in `phone/context-line.ts`.
- `composer-shell.ts` names the sheets (`ComposerSheetKind`: model, permissions, usage, setup, tasks) and what the row is told about tasks (`ComposerTasksState`) and the chat's run (`ComposerSetupState`). `ControlsDock` opens a sheet by kind, or Setup on a row (`setMobileSheetOpen`).
- `phone/quick-controls.ts` keeps the slide's end point (`slideAnswer`), the labels and `taskSummary`.

The desktop composer does not change.

## Acceptance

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
- The Tasks sheet is titled "Watches" when its list holds watches only, and has no back button. If its last watch stops in a new chat, the watch reads "Stopped" until the sheet closes. If the Tasks button is gone by then, focus lands on "Setup".
- In the light theme the reason Send waits meets 4.5:1, and it is whole at 320 px.
- Setup opens the list. A new chat's note opens the choice it names.
- Every sheet has a visible Close button, closes on Escape and Android Back, and returns focus to the control that opened it.
- Every control is reachable by keyboard and has an accessible name that includes its current value.
