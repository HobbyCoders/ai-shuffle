# Phone chat controls: split by question

Status: built, then redesigned three times. "The composer" and "What waits on you" describe it as it is (owner's designs, 2026-12-26 and 2026-12-27): a status line over a slim box, one tool button with a panel behind it, and a New chat page with one line. The first version (#1816) had a quick bar and a context line, the second one row of icons with a **Setup** word, the third a scrolling row of tools with a Setup sheet behind it. Where "The problem" and the sections after "The sheets" compare with "today" or "before", they mean the phone composer before #1816.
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

The composer is for writing. What you look at (the model, its effort, how full the chat is) is written on one line. What you do and how the chat is set (browser, terminal, tasks, permission, agent, worker and the rest) is in one panel behind the tool button. Attach is used most, so it is always there. A new chat is a quick start: its page has the words, the project and the branch, and everything else is in the panel.

| Question | You tap | What opens |
| --- | --- | --- |
| Which model, how hard does it think, how full is this chat? | Its word on the **status line** | The Model sheet, the effort bar, the Usage sheet |
| Add a file | **Attach** | The file picker |
| Do something beside the chat, or change how it runs | The **tool button**, then the tool or the setting | The tool, or the setting's own list |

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

**When it counts** is a note that floats over the bar, only while the bar is open and only when there is something to say. It takes no room and no taps. What a speed costs is not said (owner, 2026-12-27):

| When | The note says |
| --- | --- |
| The running turn keeps its speed | That the change applies from the next message, as on the desktop |

| The model | The word | The bar holds |
| --- | --- | --- |
| Levels and Fast | The level | Name, bar, bolt |
| Levels, no Fast | The level | Name, bar |
| Fast, no levels to pick | "Speed" (or the level the chat is pinned to), always the same word so nothing moves; its name says "Speed: Fast" | The speed's name and the bolt |
| Fast, on a new chat whose model has no sign-in on this worker (the model reads "Select model"; another worker may run it) | No status line there: the panel has the bolt, as what a send carries is always said and can be turned off. The chat's line then says "Speed". | Name, bar, bolt |
| Neither | No word (a pinned level whose choices are not known is a word you cannot press; the panel says why) | |
| Locked | The level and its speed, or the speed alone ("Fast") without a level; not a button to press | |

### The box

Left to right, always on one row, every target 44 px, in a chat under way and in a new one:

1. **Attach**, always visible, at the left edge (owner, 2026-12-26). It never moves and is not repeated in the panel.
2. **The tool button** (`phone/ComposerToolButton.svelte`).
3. **The text.** One line shares the row with the buttons. Text that needs more takes lines of its own above them, across the box.
4. **The mic**, always.
5. **One circle**, the only filled button. While work runs and something is typed, a quiet Stop stands left of the mic ([The circle](#the-circle)).

### The panel

`phone/ComposerPanel.svelte`. A tap on the tool button springs a panel out of the button, over the page and above the box; the button becomes a cross, and another tap sends the panel back into it. Escape, Android Back, a tap elsewhere, running a tool and opening another chat close it too. The box, Attach, the circle and the keyboard do not move. The panel is as tall as what it holds and scrolls when the screen is low.

**In a chat under way** the tools are on top, each only when it has something to open:

- **Browser** and **Terminal** open or close their panel; the tool of an open panel is lit (`aria-pressed`). When the terminal cannot open on this worker the tool is muted, still answers a tap, and a screen reader hears why (`disabledReason`).
- **Vault**, for a chat under way whose Vault has a request, access or a saved sign-in. While a request waits (with its count) or the Vault is unavailable, it comes first, so what the button's mark is about is on screen.
- **Tasks**, with the count of running tasks, opens the task and watch list.

Under them are the settings, one tile each: the name small, the current value under it. In this order, and only when it applies: Permission, Agent, Runs on, Project, Branch, Worktree, Compact, Away. A tile opens the setting's own list; Away is a switch in place, and while it is on a line says what it does. Compact (owner, December 2026) stands where the context window was, which the model's own list has: its small line is the context reading, one press asks ("Compact this chat?", for five seconds) and a second one compacts and closes the panel; a double click counts as one press. While a turn runs or nothing has been measured it is dimmed and says why, and a voice chat has none. A setting that cannot change has a lock and no filled background. The model, the effort and usage are on the status line and not repeated here. When the model's effort levels are not known yet, the sentence that says so stands between the tools and the settings.

**In a new chat** the panel leads with the model and what is left of its plan, over the effort bar with its bolt (the same bar and bolt as in the status line, `phone/EffortControl.svelte`). Then Permission, Agent, Away and, with a project, Folders. Of the tools only Tasks can be there (a saved watch worker): a chat that does not exist yet has no browser, terminal or Vault. The project, worker, branch and worktree are on the page itself.

The agent, worker, project and branch tiles are the ones `ContextPillBar` hosts, and its gates are unchanged:

| Tile | New chat | Chat under way |
| --- | --- | --- |
| **Agent** | Opens the Agent sheet | Opens the Agent sheet |
| **Runs on** | On the page | Opens "Move to another worker", with a confirmation before a move that commits and pushes. Fixed when the chat cannot move. |
| **Project** / **Folders** | The project is on the page; Folders opens Workspace folders in place | Opens Workspace folders in place, or the Project sheet without a project |
| **Branch** | On the page | In the main checkout: opens its menu in place. In a worktree: fixed (`branchChangeable`). |
| **Worktree** | On the page | On or Off, fixed |

A fixed tile's accessible name ends in "fixed for this chat".

Away can be turned on before a new chat exists. It belongs to one draft (`newChatAway` in the active session, next to its words and project): it is there again when the draft is, also after a reload and after a visit to another worker, and never on another one, so the copy a fresh tab starts from does not have it. The request that creates the chat takes it along (`away_mode`), for a typed message, a worktree and a call alike, so the chat has it before its first turn, wherever the person is by then, and what is typed after that is a new draft without it. It comes back only when the worker says that it made no chat (`not_created` in its answer); without that, or with an answer that got lost, the chat may exist and have it. The words come back either way. A worker too old to take it says so in its answer, and a notice tells the person that Away is off and why.

The closed button carries at most one mark, for the most pressing thing the person must know: a waiting Vault request, an unavailable Vault, then Away (`toolMarks` in `phone/composer-tools.ts`). Its accessible name says all of them: "Tools: the Vault is waiting for you, Away mode is on". Running tasks are not a mark, and neither is Bypass (owner decision, December 2026): the Permission tile shows it, and never while the chat's own setting is still loading.

A swipe on the panel never opens the drawer (`data-no-drawer-swipe`). Opened by keyboard, focus goes to its first control, and closing returns it to the button. The motion is transform and opacity only, and with reduced motion the panel appears and disappears.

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

One line, and nothing that looks like a box. From top to bottom:

1. **The projects**, as plain words along the top: the recent ones, "No project" and "More" (every project, and adding one). A tap picks one; so does a swipe left or right anywhere on the page, one name at a time (`phone/new-chat-projects.svelte.ts`). At either end the line gives a little and nothing changes. In the phone app the names are in the top bar; in a web window at phone width they are under it.
2. **The words**, large, in the real editor. "Ask anything" is the empty field's placeholder. They grow upwards from the line. From about 90 characters they take a smaller size (`writtenLarge`), and past the room there is they scroll in their own space with the end in view. No scrollbar is drawn beside them, and a last line that misses by a pixel or two does not make them scroll. They never go under the project names.
3. **The line** (`phone/ForkLine.svelte`), which is also the branch. It ripples from the caret as you type and moves with the voice while you dictate. In a new worktree it forks: one line stays on the branch, the other leaves it.
4. **Where it works** (owner, 2026-12-27): the worker's name alone, the switch "Worktree", and "On main" or "From main" last, all on one row (owner, 2026-12-28). A name too long for it ends in an ellipsis; its list and its title say it in full. Only large text gives the branch a row of its own. The worker's name opens the Runs on list and nothing else, and it is there without a project too. The branch opens a plain list under it. The switch is the app's own (`.ctl-switch`), and its word never changes; what it will do ("Use its worktree") is its title. Pulling the line up forks it, pushing it down undoes that; a tap does either, and a sideways move is the page's project swipe. The words, the Git status read for the page and the request that creates the chat take the checkout from one place (`draftCheckout` in `stores/session/draft-checkout.ts`), and every pick is saved with the draft as it is made. A pick is one value (`CheckoutPick`: off, automatic, a branch, a worktree picked by its row, or a saved one that is not here) and only `checkoutFields` in the same file writes it, so a new pick replaces all of the last one. `activeSession.setCheckout` is what a menu calls. Turning the worktree off drops the checkout that was picked for it, for good. A worktree picked by its row is of this worker alone: for another worker it becomes the branch it is on, also when it is read back from a saved choice. Whether a picked branch's title reads "Use its worktree" or "Use a new worktree" is what the chosen worker itself says it has on disk (`worktree_branches`), asked again when the worker or project changes; until it has answered, or when it cannot, it reads "Use a worktree". The branch named is the chosen worker's, also for a project only that worker has. On a worker the project is still to be set up on, the branch is "the default branch", because setting up clones it. These are `BranchSelector` and `ExecutionModeBar` with their own rules, in plain words (`variant="line"`). Without a project, or without a Git repository, they are not shown.
5. **Notes**, only when there is something to say: Send waits for an agent ("Choose an agent to send"), or the plan or key that pays is nearly used up ("Plan 6% left", by the status line's own rule and words). A tap opens what the note is about.
6. **The buttons**, at the bottom: attach, the tool button, the mic and the circle. The mic stays while there is text.

The words, the line and the branch are one group in the middle of the room between the names and the buttons. The group moves up when the keyboard, the branch list or the panel needs the room, and is never under any of them. Where a low split screen or large text leaves too little under them, the panel covers the words while it is open. On a phone on its side (560 px or wider) it takes the left half and the words the right; with the keyboard up there, only the words, the line and the buttons stay. The model, effort and usage are not on the page (owner, 2026-12-27).

**Opening.** From "Ask anything" on the phone's home, the words grow out of that bar into the page (`mobile/src/shell/ThumbBar.svelte`), and the field takes focus inside the tap itself, so the phone shows its keyboard. Back sends them into the bar again. Back closes the panel first, then the branch list, then the page.

**Sending.** The message goes out at once. While it does, a dot runs down the line, the words fly from the page into their message bubble, the line comes down and becomes the status line's track, and the box forms around the buttons, which do not move.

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

The menu of places is another exception: it has no More. The phone and the desktop show the same one (owner, 2026-12-27; `PlacesNav`): every page in one list of 26px words, each one tap. It opens out of the bar, and the bar's place becomes the way out and a field that finds a page by its first letters. One page stands out: the one under the finger, the mouse or the arrow keys, else the first match. A page can say one short fact after its name, in the warning colour when something waits for the owner. On the phone the connected worker's name is the title. Pressing the menu button, sliding up to a place and letting go is one movement (`mobile/src/shell/menu-slide.ts`).

- **One large line** (28 px) is what the person most likely wants. The rows under it are 52 px high with 17 px text, no icons (a menu of plain actions has them), no dividers and no section headings.
- **One value per row**, at the right, and no sentence under it. A row that can do nothing now is not shown.
- **More** opens in place: the sheet grows and the word becomes "Less". More, Android Back and Escape each close it before they close the sheet. A swipe up anywhere on the sheet opens it too, and a swipe down over the rows closes it.
- **A page** (a list, a form) slides in with a Back button and replaces the menu. Back returns to the menu as it was, with focus on the row that opened the page.
- The sheet floats 8 px off the screen's edges, is as tall as its content and scrolls past 72 px under the top. Dragging the handle down (the line the title is on), a tap outside, Close, Escape and Android Back close it; a drag that starts on the rows never does. Focus is trapped while it is open and returns to the control that opened it, and a second tap never lands on what was under the sheet. The composer's sheet takes focus itself when it opens, not its Close button: the keyboard may just have been in the message, and the browser would then ring Close under a finger. The first key press moves on to a control, with a ring that is never cut off.

The composer's sheets each hold one question, with no menu in front of them: `setMobileSheet(kind)` opens Model, Permission, Usage, Agent, Runs on, Project or Tasks. A pick closes the sheet; the panel under it stays open and shows the new value.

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

Every label is one the app already uses, with these exceptions: "Tools", the tool button's name; "Speed", the word for a model with Fast and no levels; "Context 62%", "Plan 6% left" and "Key $0.40 left" on the status line; the Permission line "Asks before every tool", and the sheet title "Watches" where the list holds watches only. The tools keep the desktop composer's accessible names ("Toggle live browser view", "Toggle terminal", "Vault: 1 waiting for you"). The jump in the Model sheet's search row reuses the heading it leads to, "Context limit", with a down arrow; its accessible name names the model, "Go to Context limit for Opus 5.5". The section's heading is "Context limit for" and the model's name, where today it is "Context limit"; in the one-window shapes the sentence under it is as short as the two windows' line: "Compacts near 262K", or "No known limit, so no usage percentage". The label over the first card is the model's name alone.

"Fixed for this chat" is in a fixed tile's accessible name. The setting that was "Tool access" is named "Permission". "Edits" is short for "Accept edits" on the tile; the page and the accessible names say it in full.

Removed wording: "Chat controls", "Controls", "All chat controls", "Setup", "Quick controls. Pull up for all controls." (the bar's accessible name becomes "Quick controls").

Accessible names carry the value: "Model: Opus 5.5", "Effort: High, Fast", "Speed: Fast", "Context and usage: this chat's context is 62% full, Plan 6% left", "Permission mode: Bypass", "Agent: Engineer", "Runner: Dev sandbox", "Worktree branch: a new branch from main", "3 tasks running: 2 agents · 1 shell. Open the list".

## Tokens

The design uses the app's theme tokens and no new colour: `--primary` for a selected effort level, the Fast and Away marks and a switch that is on; `--destructive` for Bypass; `--warning` and `--warning-foreground` for the Vault count and its mark on the tool button; `--warning` for the mark that leads the reason Send waits, whose words are `--foreground`; `--border-strong` for the hairline between the chips, the token the composer's own border uses; `--ring` for the marked row. The status line's track and reading keep the desktop ring's colours: neutral foreground while usage is healthy, `--warning` from 70%, `--destructive` above 90% and when over.

## Taps

Counted from the composer to the change being made. What a person reads or changes often is one tap away; what is behind the tool button costs one tap more than an icon on the row did.

| Task | Icon row and Setup (before) | Status line and panel |
| --- | --- | --- |
| Attach a file | 1 | 1 |
| Change reasoning effort | 2 | 2 |
| Change the model | 3 | 2 |
| Read usage | 3 (2 from 80% full) | 1 |
| Change the permission | 2 (Bypass 3) | 3 (Bypass 4) |
| Open the browser, terminal, Vault or task list | 1 | 2 |
| Turn Fast on or off | 3 | 2 |
| Go to Ultrafast (from Standard) | 3 | 3 |
| Turn Away on | 3 | 2 |
| Change the agent, worker, project or branch | 4 | 3 |
| Pick a new chat's project | 3 | 1, or a swipe |
| Start a new chat in a worktree | 3 | 1, or a pull |
| Change the context limit | 4 | 2 to 3, from the Model sheet |

## Trade-offs

- **A tool costs one tap more.** The gain is a composer that is calm at rest, and tools with names: a person new to the app does not have to learn icons.
- **The permission mode is not written on the composer.** Bypass shows on the Permission tile once the panel is open; only Away is marked on the closed button.
- **The status line takes a row above the box.** The box is slimmer by the same amount, so the composer is about as tall as the one before.

## Rejected alternatives

- **One sheet with tabs.** It keeps the bucket and adds a second level of choice.
- **A Setup sheet behind the tools.** Built, then dropped (owner, 2026-12-27): it put a third surface between the button and a setting.
- **A fifth sheet, "Panels", for Tasks, Browser, Terminal and Vault.** Built first and dropped: the tools are one tap on the desktop composer, and a sheet made each of them two.
- **Attach among the tools.** It is used most, so it keeps its own button (owner, 2026-12-26).
- **The tools as a scrolling row.** Built, then replaced by the panel: names beyond the edge were out of sight, and the settings needed a second surface. A panel inside the box was drawn too; it moves the box.
- **The model, effort and usage on the New chat page.** A new chat is a quick start (owner, 2026-12-27).
- **The tools in the header.** The Vault moved from the header into the composer area in #1954; this would reverse it.

## Implementation shape

- `phone/MobileComposerControlsSheet.svelte` draws one question at a time: Model (`ModelPickerPanel` in `sheet` mode), Permission, Usage (`ContextUsageBar inline`, which shows `UsagePanel`), Agent, Runs on, Project, and the task list (`RunningTasksList`). For Agent, Runs on and Project it is the host of the shared selector's own menu: the selector is in the panel or on the page, and opening its menu opens the sheet (`phone/picker-hosts.svelte.ts`). Layers that Back closes first are kept in `ui/sheet-layers.ts`.
- `ModelPickerPanel`'s `sheet` mode lifts its height limit, makes its search row sticky with the "Context limit" jump, puts Context limit after the list under a heading that names the model, scrolls the sheet (not a list of its own) to the checked row as it opens, and outlines the Enter target while a search is typed. The desktop's floating picker does not use the mode.
- `phone/ComposerLine.svelte` draws the status line, and the effort bar in its place. `phone/EffortControl.svelte` is that bar with its bolt and notes, used there and in a new chat's panel. `phone/ComposerPanel.svelte` is the panel. `SpeedBolt.svelte` (the bolt, its steps and names), `speed-energy.css` (the streaks behind the bar while Fast or Ultrafast is on) and `SpeedLabel.svelte` are its parts. `phone/ComposerToolButton.svelte` is the button, and `phone/composer-tools.ts` holds its marks and the motion. `phone/phone-composer.css` places the parts. `phone/NewChatStart.svelte` is what sits under the words of a new chat, with its rules in `phone/context-line.ts`; `phone/ProjectNames.svelte` is the names along the top.
- `composer-shell.ts` names the sheets (`ComposerSheetKind`: model, permissions, usage, agent, runner, project, tasks) and what the composer is told about tasks (`ComposerTasksState`), the chat's run (`ComposerSetupState`, with its speed in `ComposerSpeedState`) and its reading (`ComposerUsageState`, from the sheet's own `ContextUsageBar`, so the line and the Usage page show one number). `ControlsDock` opens a sheet by kind (`setMobileSheet`).
- `phone/quick-controls.ts` keeps the slide's end point (`slideAnswer`), the labels and `taskSummary`.

## On the desktop

The desktop has the same composer since 2026-12-27 (owner's design), from the same components. `phoneLayout.active` now decides touch or mouse, not which composer: `phone/desktop-composer.css` fits the parts to a large screen, and these things differ.

- **The lists float.** What rises as a sheet on the phone stands next to the word or tile that opened it (`MobileComposerControlsSheet`'s `floating`): no scrim, no handle and no Back step. Escape, a press elsewhere or the opener again closes it, and focus returns to the opener. Branch and Folders float beside their tiles too.
- **Bypass** is one click. The phone asks again because of double taps.
- **The panel** is four tiles wide in a chat under way. In a new chat the model, usage and effort are one card beside the tiles, under the page's buttons.
- **A running chat without a project** has a Project tile that attaches one. The phone keeps that in its top bar.
- **A new chat** has the picker with its search on "More" and Ctrl+P (⌘P). A sideways swipe is the phone's alone.
- **What waits on you** stands on the composer's card, and the status line stays above both. The cards are the desktop's own, with their keys: Enter approves, Escape denies, only while the focus is on the card. A card takes the focus only while the message box is empty and nothing was typed for a second; a character typed on a card goes into the message box (`chat/prompt-focus.ts`). Vault requests keep their own card above the line.
- **Keys** in the text are as they were: Enter sends, Shift+Enter breaks the line.

## Acceptance

- Every phone sheet opens with one large thing and at most three more, then More; a menu of plain actions opens with rows of one size. Nothing is dropped.
- Android Back and Escape close one layer at a time: a page, a pane of the Usage page or a waiting Bypass, then More, then the sheet, then the panel, then a new chat's branch list, then the page.
- Bypass needs a second, separate tap. A double tap on "Bypass" does not turn it on.
- With 390 px of height left by the keyboard, every row of the slash and @ menus can be reached, in a new chat and in one under way, with a long draft and with 200% text.
- A double tap on the tool button, however quick, opens and closes the panel and starts nothing. A tap on Attach while it comes out or goes back opens the file picker.
- The line shows a number only when there is a reading, and calls it context. A plan or key is named only when it is nearly used up or refused, and the Usage sheet leads with the same account and figure.
- Attach is visible and in the same place with the panel open, closed and on its way, and in a new chat. It is not in the panel.
- Tasks is in the panel without any sheet having been opened: the watches load when the composer mounts.
- Each tool is in the panel exactly when it has something to open: Tasks with a task, a watch or a saved watch worker (a new chat included), Browser in a chat under way, Terminal where this viewer can open one, Vault under the desktop chip's rule. Browser, Terminal and Vault open their panel in one tap on the tool; no sheet lists them.
- At 320, 360, 390 and 412 px, in both themes, in a new chat and in a running chat, with the panel open and closed, every target is 44 px and no two targets overlap. The text field keeps at least 100 px at 320 px. With 200% text nothing is cut off or covered.
- The tool button, a tool, Escape, Android Back, a tap elsewhere and another chat all put the panel away. Everything the Setup sheet held is in it, except speed, which is the bolt.
- The bottom edge of the box does not move when the keyboard opens, when text wraps, when the circle changes, when the panel comes out or when a sheet opens.
- Nothing on a new chat's page has the shape of a text box, and it names no model, effort or usage unless the plan or key is nearly used up.
- At 320, 360 and 390 px, on its side, at foldable widths and with 200% text, a new chat's words, line and branch are clear of the project names, the keyboard, the branch list and the panel.
- At 320 to 440 px, and beside the panel on a phone on its side, a new chat's worker, worktree and branch are on one row. A branch name that is cut there is whole in the list. From 360 px a ten-letter worker and "From main" are whole. With 200% text the branch goes on a row of its own.
- No scrollbar comes or goes beside a new chat's words as they grow, also in a browser that does not know `scrollbar-width`.
- The line stops drawing when it is at rest.
- A chat started from the page has the picked project, branch, worktree, model, effort, permission, agent and Away, also when the person leaves the page before the chat is made. If the message cannot go out, its text goes back to the draft it came from, also when another chat is open by then: leaving does not count as sent. A refusal says "Message not sent". If the answer got lost and the person has left the page, or leaves while it still checks, the text goes back too, and a warning says that it may already have been sent and to check the chats first. The notice comes when the outcome is known, and for text kept in New chat it also says to check the worker and branch before sending again. The text itself waits for the new chat page: it goes in once that page is open and not waiting for a chat of its own, from the tap on Send or Call until that chat is there or was refused, and never into that chat. It comes back in front of what was typed since, with its files, and with its Away if the worker said that no chat was made. The worker, project, branch and worktree stay as New chat has them. The focus stays where it is and the keyboard stays down. The order of two messages that both failed is not guaranteed. A reload or, in the phone app, a switch to another worker and back keeps them. None of it reaches another account. A refusal on a page that is still open brings everything back there, its picks too. A worktree picked by its row belongs to its message once that is sent, so the next New chat does not reopen in it, also when it was refused after the page was left. Picking the same project again still offers the worktree last picked there, and the page shows it.
- A note under the line that opens a setting's list is two layers: Back closes the list, then the panel.
- The notes and a worker's setup scroll in their own space where the page is too low for them (landscape, 200% text), and never cover the bottom buttons.
- Typing the first letter changes the circle and moves nothing else. While work runs it also moves Stop to the left of the mic, and at 320 px the text goes above the buttons.
- The mic is on the row and usable with a draft, with only a file attached, in a new chat, while work runs and right after a dictation. It and Send are in the same place in all of them.
- While work runs, Stop is always on the row, with or without a draft and while dictating.
- Every model that offers Fast on the desktop has the bolt on the phone, two taps from the composer, also without effort levels. The panel has no tile for it.
- With the bar open, the bolt can be tapped through every speed on one spot. The bar stays open, the bolt does not move and the bar's level does not change.
- An idle composer runs no animation, except the sheen on the effort word of a chat on Fast or Ultrafast. With reduced motion, a send, an approval and a new chat change with no movement.
- A chat in Bypass says so on the Permission tile, in the danger colour; the closed tool button carries no mark for it.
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
- A new chat's note opens the choice it names.
- Every sheet has a visible Close button, closes on Escape and Android Back, and returns focus to the control that opened it.
- Every control is reachable by keyboard and has an accessible name that includes its current value.
