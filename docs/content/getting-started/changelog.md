<!--
title: Changelog
description: What changed in each AI Shuffle release
order: 14
-->

# Changelog

Newest release first. Each release lists what changes for you, grouped by area. The same notes appear next to the in-app update button. How to install a release: [Updates](/docs/getting-started/updates).

## Next release

### Chats and sessions

- A message you send while an agent works is read as soon as the running step finishes, before the agent starts anything else.
- **Send now** on a waiting message replaces **Interrupt**. It stops the current step and the agent carries on with your message in the same turn. Background work keeps running.
- Agents show charts, diagrams and mockups right in the chat, and more often answer numbers with a chart. The chat keeps its own copy, so a page still shows after its file or worktree is gone, and no file is left in your project.
- With Claude, a message sent just as the agent starts several steps at once reaches it unaltered. The agent could take such a message for a fake one and doubt it.
- A message sent from your phone or another worker to a chat that is already working shows at once on every screen that has the chat open. It used to appear only when the agent read it.
- Scrolling up with the scrollbar, the keyboard or a middle click while a reply streams keeps your place. The chat no longer pulls you back to the bottom.
- A chat you are watching stays at its newest line. It could stop following by itself when a run of tool calls folded, and then open far above the end the next time.
- A long chat opens on its newest messages and brings in the earlier ones a page at a time, before you reach them. Scrolling up no longer stops or jumps at the top of what is loaded. A page that cannot be read is tried again by itself, then **Try again** appears.
- While an agent thinks or works, the chat shows a small pill with an animated dot grid in your theme's colours. Thinking pulses outwards; working draws sparks inwards. It is one pill with one timer: while the agent thinks it says **Thinking for**, and pressing it opens the thought as it is written. A finished thought joins the turn's other steps.
- The running tasks list names each swarm agent as it finishes, without opening the swarm. An agent or swarm that has run for ten minutes shows its last activity, and a warning after 30 quiet minutes. One that waits for its own background work, such as a long test run, says so and gets no warning.
- Tool calls, agents, plans, swarms, git steps and chats share one set of state icons, and each draws itself in when its state changes.
- The usage panel starts with the answer: what is left of the plan this chat runs on, and when it resets. **All accounts** lists the rest. The chat's own context has a separate part below, so it no longer looks like part of the plan. Open it from **Context** on the line above the message box.
- The effort picker is one filled bar. **Auto** is gone: the picker shows the level that runs, which is the model's default until you pick one.
- Switches, checkboxes, choices, sliders and number fields have one new look and snap into place.
- The phone app opens on your chats: how many need you and how many work in large type, then every chat with what it is doing. A bar at your thumb holds the menu, **Ask anything** and search. Swipe right in a chat, or go back, to return.
- One line beside each chat says how it stands: it weaves while the agent works, opens when it needs you, breaks when it failed and lies flat when done. A chat that moves in the list glides to its new place.
- A chat that finished and only waits for a wake-up it scheduled says when, such as **Wakes 3:00 PM**, and rests with the other chats. It used to say **Background work** and count as working. It no longer shows **Stop** either: the wake-up is in the chat's running tasks, where you can cancel it.
- The time on a running chat in the side panel is the total it has worked. The timer inside the chat (**Working for**) is the time it has worked since your last message. Neither starts over when a background agent reports back, and time spent waiting for your answer does not count.
- On the phone, the worker you are connected to is named at the top of the menu. Tap the name, then a worker, to switch. The list says which worker needs you, how many chats each one works on, and which are offline. In the Android app its last row adds a worker.
- You can check for updates from the phone again: open the menu, tap the worker's name, then **Check for updates**. The same row downloads the update and restarts into it, and asks first when work is still running.
- What you typed in a new chat on the phone is still there after you switch workers and come back.
- The phone menu shows every place at once, and says when a pull request waits for you or an automation failed. Hold the menu button, slide up to a place and let go to open it in one movement.
- On the desktop, a new chat is one page: your projects across the top, your words in large type on a line, and the branch and worktree under it. The line splits in two when the chat gets a worktree.
- The desktop message box is slimmer. The model, the effort and how full the context is are on a line above it. The button with the wrench opens the browser, terminal, Vault and running tasks, and the settings that were in a row under the box: permission, agent, worker, project, branch, worktree, context window and Away.
- A desktop chat has no bar across its top: the title stands large at the start with its menu, and stays small at the edge once you scroll. Git is one pill in the corner that says what is next, such as changed lines, commits to push or the pull request, and grows into its panel.
- **Changes** beside a desktop chat follows along: it shows what the agent edits while it works, and what a commit, push, pull or discard leaves. The running tasks list can open beside the chat too, with the button in its header.
- A permission request or a question on the desktop is part of the message box, which stays in reach while you decide.
- The composer has a line above it with the model, its effort and how full the chat's context is. Tap one to change it or read more. It names your plan only when that is nearly used up, and always the plan or key this chat runs on, also when the chat runs on another worker. It says so when the provider refused the key.
- Fast and Ultrafast are the lightning bolt at the end of the effort bar: click or tap the effort, then the bolt. The effort word shimmers while they are on. A new chat has the same bar behind the tool button.
- On the phone, the tool button opens one panel: the browser, terminal, Vault and tasks on top, and the permission, agent, worker, project, branch and Away under them, each with its current value. Tap one to change it. It replaces the separate setup screen. Attach stays beside the button.
- On the phone, the microphone stays beside **Send** when you have typed something, also while the agent works. What you say goes in where the cursor is.
- The phone's running tasks list no longer shows a red strip under an agent's last activity.
- A new chat on the phone is one page with one line. Tap **Ask anything** and start typing: the keyboard is there at once. Your projects are along the top; tap one, or swipe left or right. The branch is under the line. Pull the line up, or turn on **Worktree**, to work in one of its own. The worker's name beside them opens the list of workers. The model, effort, permission and agent are behind the tool button, and the page warns you when your plan is nearly used up.
- The Android app opens straight on your chats, on the worker you used last. If that worker does not answer, it opens another one that does and says so. The old worker list and app settings screens are gone: signing in, linking a worker and **This phone** now look like the rest of the app.
- The Android app no longer shows a worker as **Status unavailable** while it is online.
- In the Android app, phone Settings has a **This phone** group for your account and devices, the workers on this phone and the phone tools.
- On the phone, every other menu opens with one large choice and at most three more. **More**, or a swipe up, shows the rest in place, and Back or a swipe down closes it.
- On the phone, **Bypass** asks once more before it turns on.
- Voice has one look away from its chat: a small pill at the top with the voice's dots, one word and the time, for dictation and calls alike. Tap it for the buttons, or drag it anywhere. **Stop** for a shared camera or screen is always on it.
- Words you dictate with the hotkey in one chat no longer land in another chat you open meanwhile. Words that can't be placed or copied stay on screen with **Copy**.
- Approvals wait while a chat is disconnected: the buttons are off and say **Reconnect to answer**, so an answer that never arrived is not shown as approved.
- A renamed chat keeps its new name. Renaming a chat that another worker runs now renames it on that worker, or says why it could not (both workers need this update), and an open or reopened chat no longer shows the old name at the top.
- The database grows more slowly. A chat you have not used for a week has its stored messages and tool details compressed in the background, starting a day after the update. Nothing is removed: the chat opens, searches, forks and continues as before. Before you go back to an older version, run `python -m app.maintenance.fluid_event_blocks --unpack`; older versions cannot read what was compressed.

### Agents and providers

- Model prices update by themselves, about every six hours, from the public list at models.dev. A new model no longer shows **Unpriced** until the next app update, and very long prompts are priced at the higher rate some models charge for them.
- GPT 6.3 Astra and GPT 6.1 Terra have prices, and Claude Opus 5.6, Sonnet 5.5 and Sonnet 5.6 use their own instead of an older version's.
- Your always-on agent says **Needs you**, and alerts your phone, only when it cannot go on without you: a question or permission card, an action to decide, or a duty that is stuck until you answer. Reports, the morning brief, finished tasks and questions it merely types no longer do. Deciding the last action clears it without a reply.
- You can rename your always-on agent: open its chat's menu and pick **Rename**. On the phone it has its own panel above your chats.
- A chat that waits over an hour on a swarm or a long command no longer marks it as stopped while it still works. A running command stays listed, its result still arrives, and the chat gets one reminder to check that it is not stuck.
- An agent or command that failed or was stopped between turns no longer shows as completed.
- Plugin hooks that call `jq` work again after an in-app update on Docker and in the Linux desktop app.
- An agent can have one model of its own as a subagent, whichever provider calls it: open its **Models** tab and pick **Use one model for this agent**. Other agents keep the subagent default.
- Voice calls that hand work to agents use the model you already set for each agent, so there is no second model to choose. **Voice calls** on an agent's **Models** tab can pick another model or keep the agent out of calls.
- Editing, animating, extending and transforming media now asks before a run above USD 0.10 and counts toward the daily spending limit, like generating it.
- A media run refused at the daily spending limit, or because its price is not known, now says why and which setting changes it.
- fal.ai models open at once: the whole catalog is kept on the worker with inputs and prices, and only new or changed models are read again.
- fal.ai prices follow fal's own estimate of the exact run, so resolution, sound and length are counted. Where fal cannot say in advance, you see what a run usually costs.
- fal.ai models that need no prompt (upscalers, background removal, lip sync) and models that answer with text now run. A refused option names the field and the rule.
- Editing, animating and image-to-3D work with many more fal.ai models (Kling 3 and 4, Seedance and other reference-to-video models, Hunyuan3D, Rodin, Ideogram remix), and always run the model you picked. A model that needs a second file, such as a mask or a sound, says which.
- A finished fal.ai run is never lost: a file that cannot be saved is given as fal's own link. A paired worker must be updated before it runs fal.ai models for another one.

### Sign-in and security

- Any browser can sign in as the owner at your worker's remote access address, Safari on an iPhone included. Choose **Sign in with HobbyCoders**, then allow that browser once under **Settings → Devices** where you are already signed in; both screens show the same code. The Vault works there, so a Docker worker no longer needs the desktop app or an Android phone for it. See [Remote access](/docs/getting-started/remote-access#use-a-browser-away-from-home).
- A phone that is new to a worker needs one approval there, like a browser. Sign in to the app, then allow the phone under **Settings → Devices** where you are already the owner. Phones already in use stay connected. Update every worker to get this. See [Remote access](/docs/getting-started/remote-access#set-it-up).
- Signing out of such a browser, or revoking it, ends its access at once, open chats and terminals included. Removing a paired phone now closes its open chats and terminals at once too.
- A browser that cannot sign in where it is now offers **Connect with a code** and says where it can sign in.
- Settings on a browser or phone paired with a code say that the device is not the owner, instead of asking for an approval that nothing can give.
- Deleting, disabling or rotating an API key ends its voice calls and live chat feeds. Work it already has running goes on, and requests and their follow-ups stay with whoever made them, with their agent, instructions and permission mode.
- In a chat an API key started, you and the key each have your own permission mode and Away mode. After the update, a mode saved there that asks, or is stricter than the agent's own, still applies to you too.
- A Task worker in such a chat works for whoever it was started for. Only you can write to or change the ones you started. One of the key's keeps the agent, instructions and tools it was started with, whoever writes to it. To use another agent, start a new chat.
- A voice call you take over on another device stays up when the first device hangs up, and so does a call there when you cancel one here before it connects.
- A chat where you never picked a permission mode shows the one it runs in: the agent's own.

### Updates

- The update button updates only the workers that are behind. A worker that is already up to date is not restarted, and you are no longer asked to stop the work running on it.
- A click on the update button reaches only the workers it showed you. If another one needs the update by then, nothing is sent and you see the new list.
- A restart that waited for work to finish shows on every worker from its start until the new version runs.
- **Check for updates** no longer calls a worker up to date when that worker gave no answer.
- When an update fails to download on a Docker worker, the update button says why instead of disappearing.
- Claude Code and Antigravity updates are part of the same button instead of a separate notice. One click updates AI Shuffle and the providers on every worker in scope, and the card shows what each worker still needs. The phone's Workers list works the same way.
- The update button no longer says **Status unavailable** for a worker it is still asking, or flips back to **Download update** for a moment after you click it.

### Memory

- AI Shuffle on Docker now keeps its memory use down by itself: it releases the memory used to cache database files and finished Claude Code transcripts that nobody is reading, and closes database connections it no longer needs. If you run with `AGENT_ISOLATION` turned on, pull the new image too; the in-app update alone does not limit the database files there.

### Files

- You can select several folders in the folder list and delete them together, and the arrow beside an open folder closes it again.
- While a large file or folder is being deleted, **Files** says so and greys it out until it is gone.

### Git

- Discarding a new folder in **Review changes** no longer deletes other checkouts inside it, such as the working copies of your chats, or files Git ignores. A folder that is itself another checkout is kept and the panel says so. To delete one on purpose, use **Files**.
- Removing a chat's working copy or listing a project's working copies uses far less memory in a project with thousands of chats, so AI Shuffle no longer stays large afterwards.

### Search

- An agent's search through past chats puts the right chat first more often, and no longer fails when a large history takes too long to search: it returns the best matches found so far and says they are partial.

## 1.3.10 (2026-11-26)

### Memory and learning

- Saved facts reach an agent just when they apply, instead of all at the start of a chat.
- One learner handles memories and learned behaviour rules on any provider, with a daily limit on learning calls and an off switch, and its model judges conflicting memories instead of matching words.
- Learning runs on each chat's own model and effort instead of the Text Generation model, and each chat's turns go only to that chat's provider.

### Projects

- A project page lists the project's checkouts worker by worker.
- **Clone from GitHub** is more reliable, and the New project dialog is clearer.
- Adding a repository from a supported Git host by its `git@` or HTTPS address now gives one project either way. Projects that were already duplicated this way stay separate. Switching a project's repository applies on every worker.
- New chats start from the repository's real default branch, not always `main`.
- Removing a project, deleting a group and the folder tree are safer, and a clone never reuses a stale folder.

### Chats and sessions

- Message all active chats at once.
- Fork a chat to another worker. A fork of a chat in a Git project gets its own working copy.
- **Watch** on a pull request has an agent follow its CI and reviews, within limits you set.
- Design mode in the Browser panel: mark UI changes on the live page and send them to the agent.
- Plugins installed from a shareable source sync between workers.

### Agents and providers

- Each Claude row has its own on/off switch, and a Claude API key runs beside the subscription.
- Fast and Ultrafast cycle from the corner bolt on the effort card.
- Stop and timeouts clean up what they started more reliably, including process trees, MCP calls and Swarms. They cannot undo work already sent to an outside service. Delegated Claude Code chats survive crashes and recovery.
- Known credentials and common secret formats are masked in more places, including provider errors, logs and learner evidence, and files save without being truncated.

### Desktop app

- **Settings → System → Updates** says when the latest installer brings a newer launcher than the one you run, with a link to the download; the update button points there.
- Once 1.3.10 is running, it checks the dependency cache faster on later updates, even with an older launcher.
- The 1.3.10 installer brings a newer launcher that checks the restore point faster and skips the database copy when the database format is unchanged. Updating from the installer's bundled build still takes a copy. An in-app update alone keeps your current launcher.
- The usage panel no longer flashes a terminal window on Windows.

### Interface

- **Export** is in the chat actions menu on desktop and phone.
- On the phone, Controls sit on the composer's context line and the Vault is under Chat controls; a question card folds away without losing your answers.
- Settings categories are reorganized, the sidebar keeps projects in name order with foldable groups, and the phone tab row follows the rail order.
- The app and container start faster.

### Fixed

- Many fixes to sync between workers, hand-offs, tasks and wakeups.

## 1.3.9 (2026-11-21)

1.3.9 contains everything in 1.3.8, plus a fix to how the Windows installer is built. 1.3.8 reached the in-app updater, the macOS download and Play internal testing, but its Windows installer could not be built, which also kept the Docker latest tag and the website's Windows, Linux and Android downloads on 1.3.1. 1.3.9 finishes that rollout.

### Desktop app

- The Windows installer builds again on GitHub's current Windows build machines.

## 1.3.8 (2026-11-21)

### Desktop app

- **Start AI Shuffle at sign-in** in **Settings > General > Desktop app** opens the desktop app when you sign in on that computer. It is off by default and set per computer. On Windows it appears after you run the 1.3.9 installer (or later) once, installed for your own Windows account (the installer's default, not "for all users"); an in-app update alone does not add it.
- AI Shuffle has a signed and notarized macOS download for Apple Silicon Macs.

### Vault

- Chat access is now called the Vault. **Settings > Vault** lists your saved sign-ins and lets you add, edit and remove them without a chat open.
- The Vault can hold a username and password for an HTTPS service that accepts HTTP Basic authentication; agents use the sign-in without ever seeing the secret.
- In a chat, the Vault opens from a chip in the composer instead of the chat header, and access requests appear as a card above the composer.

### Agents and providers

- A Claude API key runs on its own provider, separate from a Claude subscription, with its own usage section and model checkboxes. New keys default to the 5.5 generation.
- Antigravity shows the agent's own context usage in the meter.
- When the worker starts, it checks whether the installed Claude Code and Antigravity have updates. It never installs them for you.

### Phone

- Settings rows are easier to read, each name in the composer's context line goes straight to its own control (and opens its selector when that value can be changed), and the top bars are cleaner.

### Fixed

- Many fixes to sync, sessions, permissions and context compaction.

## 1.3.1 (2026-11-12)

1.3.0 reached the in-app updater and the Windows installer, but its Android build failed, which also kept the Docker `latest` tag and the website's Linux and Android downloads on the previous version. 1.3.1 finishes that rollout and adds Google as a provider, Google's own Antigravity agent, and usage readings for Kimi, MiniMax and OpenCode. Everything listed under 1.3.0 is in this release.

### Agents and providers

- Google is a built-in provider. Set it up with a Google AI Studio API key in Settings or first-run setup.
- Google Antigravity runs Google's own Antigravity agent on the worker, connected with a Google AI Studio API key or a Google sign-in. **Install Antigravity** in **Settings > Providers > Google Antigravity** installs the agent on Windows, macOS and Linux workers (x64 or arm64), and **Check for update** keeps it current; you can also install Google's Antigravity CLI yourself so `agy` is on PATH. Google's terms restrict using a personal Google sign-in through other software, and Google has suspended accounts for it: the app warns you before a personal sign-in starts, and a personal sign-in runs only in chats you type into unless you turn on **Allow unattended use** for that row.
- Turns on a Kimi API key or an OpenCode Console key record their cost, and MiniMax turns no longer overcount input tokens.
- The usage popover shows the balance left on a Kimi API key and the 5-hour and weekly quota left on a MiniMax M Plan. Kimi Code, MiniMax API, OpenCode Go and OpenCode Console keys have no meter, so the popover links to the vendor's own dashboard for them. Meters and links apply to keys on the vendor's default endpoint.
- An agent can send up to 8 requests at once to a service you granted it access to. Each request is still checked and approved on its own, as before.
- Guidance agents get at the start of a chat is no longer cut off. On Claude Code the browser's instructions arrive in full, including the rules for sign-in pages and passwords, and the workspace notes no longer stop mid-sentence.

### Sessions and interface

- A rule an agent suggests saving as a memory goes away once you save it or turn it down, or when a memory already says the same thing. The same wording is not suggested again for 14 days.
- The sidebar's **Needs you** no longer shows a "Memory needs attention" item that never went away. Memory health stays in Settings > System.

### Hand-offs

- A chat you delete on the worker it just moved to stays deleted on every worker, instead of staying on the worker it came from.

### Desktop app

- On Windows, a task agent that finished without changes cleans up its checkout, and a follow-up message to it no longer fails with "no longer on its assigned branch".

### Fixed

- When a database write fails part-way, the app no longer reports it as saved or acts as if it was.

## 1.3.0 (2026-11-10)

New Cloud plans, direct sync between workers on the same network, Settings > Memory, one Away switch for every chat, three new providers, and steadier hand-offs, updates and chat.

### Action needed

- On Windows, the desktop app now takes sync from your other workers on the same network on its own port (8003). The first start may show a Windows Defender Firewall prompt: allow it on private networks for direct sync. If it stays blocked, sync goes through the tunnel as before.

### License

- New AI Shuffle Cloud plans: Free includes 3 remote workers, Pro includes 10 for $10/month and Ultimate includes 30 for $30/month. All plans are billed monthly. Settings > Cloud shows the plan you are on.

### Sync and workers

- Workers on the same network sync directly again, including the desktop app, instead of sending everything through the tunnel.
- A chat's terminal opens on the worker that runs the chat, in the chat's folder, from whichever worker you are using.
- Setting an existing local Git folder up on other workers clones the same project there, instead of making an empty folder or a second project.
- A connected phone can add another worker from Settings > Devices.

### Agents and providers

- Kimi, MiniMax and OpenCode are built-in providers. Set each up with a subscription plan key or an API key in Settings, first-run setup or the phone app.
- Each worker checks for a Claude Code update when it starts. With **Update all workers** on, **Check for update** in Settings > Providers > Claude updates every worker.
- Agents know the current time in the timezone saved in Settings > General, and how long it has been since your last message.
- When an Anthropic or OpenAI safety check reroutes or blocks a request, the chat says so and lets you continue on the suggested model.
- Turning Fast on or off during a turn says which turn it applies to, and each turn shows what it really ran.
- An agent's Models tab can pin any provider's model on the Claude row.

### Hand-offs

- A hand-off says what holds the move, such as running subagents or background tasks, and the agent is told when a move ends without moving.
- After a hand-off, reports from chats the moved chat started reach it on its new worker, once.

### Sessions and interface

- One design across the app: the rail, side panels, Settings, Notes, Files, Projects, Agents, Automations and the phone app.
- **Settings > Memory** lets you see, search, edit and delete saved memories.
- **Away for all chats** (the moon at the foot of the rail, or in the top bar on a phone) puts every chat on every worker in Away mode: questions get their recommended answer, and approvals are never granted. A request that needs your approval, including one already waiting when you turn it on, is declined, and the agent carries on without that action and lists it for you. Turning it off returns each chat to its own setting.
- Every permission request in an app chat uses the regular permission prompt. Typing "yes" no longer approves anything.
- A chat is told when you approve or decline its service access card.

### Chat

- Sends keep their order and your typed text, even when you send quickly or right after a reload.
- Queued messages keep their attachment chips and no longer vanish when the turn starts. Attachments no longer go missing, including in chats running on another worker.
- Rewinds no longer blank the transcript. They also keep typed words apart and bring attachments back as chips.
- A failed turn's error shows once, sidebar rows no longer jump when a new chat arrives, and the sidebar says what is true of each chat.

### Updates

- Docker updates have much shorter downtime. An update skips the database copy when the database level is unchanged, and on volumes that support it (btrfs, XFS, ZFS) clones the database instead of copying it. Set `AI_SHUFFLE_UPDATE_RESTORE_POINT=always` to take a copy before every update.
- The Windows desktop updater no longer leaves a copy of the database and unused dependencies on disk.
- A restart that waits for the worker to be idle no longer stops work that started while the update was being checked.

### Android app

- Phone questions have **Skip this question**, and the question card has more room to read and tap.
- Device-tool fixes: one bad screen read no longer refuses an approved action, and actions that hand off to another app finish reliably.
- On first launch, the app waits for your notification answer before opening a worker.

### Security

- Webhook signing secrets are write-only: Settings shows whether a hook has one, never the secret itself.

### Removed

- Chat archiving. Chats are Active or Settled; every archived chat moves to Settled with its transcript and history.
- The old $14 and $20 paid plans and their 12-month billing option. Every Cloud plan is now billed monthly.
- The Auto-scroll, Show timestamps and Compact message view settings, which nothing in the app used.

### Fixed

- Many sync, memory and connector reliability fixes: a much smaller sync log, memory synced one fact at a time, one stuck connector no longer blocking the others, and quick messages in a connector chat kept in order.
- Lower database load, and scratch and checkout cleanup that frees disk again.

## 1.2.1 (2026-11-01)

Finishes the 1.2.0 release, whose Windows installer, Android APK download and Docker image did not finish publishing. Everything listed under 1.2.0 is in this release.

### Fixed

- The signed Windows installer builds again, the Android release checks pass, and nightly updates no longer fail when a release is tagged mid-run.

## 1.2.0 (2026-10-31)

Several Claude sign-ins per provider, project setup across all your workers, and a steadier phone app and Windows updater.

### Updates

- Windows desktop updates no longer hang on "Downloading the desktop runtime".

### Security

- Removed the Linux-only bubblewrap sandbox around agents' Python cells. Ask mode now asks before every Python cell on Linux too; Accept Edits also asks, while Bypass approves. In-process guards remain, but are not an OS security boundary. The sandbox setting and status row are gone.
- Shared-folder grants no longer run commands. Folder list/read/write access is unchanged; commands run only on SSH machine grants.

### Agents and providers

- Save several Claude sign-ins and accounts per provider, and switch between them.
- Each automation has its own permission mode.

### Sessions and interface

- Set a project up across all your workers from one screen.
- Settings > Devices manages every worker's machine settings.

### Android app

- The phone picks an online worker and switches to another when it goes offline, sends a push only when a chat needs you, and keeps voice calls running when the screen is locked.

### Removed

- Removed the built-in Android emulator and Phone panel. Companion-app access to your real Android devices is unchanged.

### Fixed

- Skipping an agent's question now moves on. With one question, **Skip this question** sends the skip and closes the question. With several, it jumps to the next unanswered one and sends everything once the last is answered or skipped. Before, a skipped question stayed open until you also pressed Send.
- Fixes to cross-worker sync, compaction, agent-message delivery and the chat view.

## 1.1.0

Watches, peer terminals, one generation tool, review mode, and a large reliability pass across hand-offs, PostgreSQL and Windows.

### Action needed

- The personal assistant is gone. Updating deletes its conversation and the hidden helper tasks under it, so copy anything you want to keep from it before you update. Its behaviours now work in every chat: calling while the agent works, answering approvals by voice, the background-work strip, and auto-answers for chats another of your chats started.
- The spending cap, the per-job time limit and the Usage limits switches (resume and compact) moved to **Settings → Usage**.
- Installed on Linux with a 0.9.6 or 1.0.0 installer? After this update, run the latest installer from hobbycoders.com to keep getting updates. On Windows, do the same only if the app says a newer installer is needed. Installs from 1.0.1 or later need nothing.

### Install and packaging

- The Docker image no longer runs npm as root at startup. Agent tools can run in an opt-in Docker isolation mode that refuses to start when isolation is unavailable.
- Updates reuse database snapshots and prepared runtimes, so most updates get ready faster.
- The Windows installer lets you choose Stable or Nightly updates at install time.

### Updates

- The update screens show staging, what still blocks a restart, and the install outcome. Check for updates asks every worker, from the sidebar as well as Settings.
- A stopped background task no longer blocks a restart as phantom running work.

### License

- A free AI Shuffle Cloud account now includes two remote workers instead of one.

### Agents and providers

- Watches: agents can watch email and messaging sources for you. The watch panel shows where each watch runs, your placement preference, and a Move button. The old email research loop is retired.
- One generation tool for images, video and audio, with the price, a confirmation card and remembered picks. Jobs without a known price never run without the spending guard. SuperGrok accounts can generate images and video.
- Voice: 25 ChatGPT voices, Grok Voice on a connected SuperGrok login, and the newest GPT Live voice model where your account has it.
- A Model tuning page sets effort, Fast, context and local-model tuning per model.
- A chat stopped by a usage limit can resume once at the reset time.
- Subagents start in the background by default, and a waiting subagent moves to the background when it reaches its time limit.
- Plugin MCP servers connect in native chats.

### Sessions and interface

- Review mode: review a session's changes against its base branch and send line comments to the agent.
- Choose how long an approval lasts, and manage saved approvals in Settings.
- New sessions start from the agent, with the project optional. Owner chats without a project can coordinate project work.
- Settings are searchable from Spotlight. Tables have a copy menu; terminal links open, and terminal output can be sent to the chat.
- Long inline HTML pages grow to full height instead of scrolling in a box. Queued subagents show as Queued.
- Escape closes only the topmost popover or dialog. Approval and choice cards match the chat style.

### Desktop app

- The desktop database starts faster and more reliably, with clear timeouts and safer restore points. Existing installs get this through the in-app update.
- Many Windows-only fixes, including Git process clean-up and file-monitor settings.
- The Phone panel opens when an agent uses the Android emulator.

### Remote access and accounts

- Peer terminals: open a terminal on another worker after approving it on that worker. Opens are logged on both workers.
- Chats without a project and non-Git project folders can move between workers.
- Hand-offs, sync and turn ordering stay steady when the database is under pressure: new turns queue instead of failing, and PostgreSQL stalls are bounded.

## 1.0.2

Real remaining credit for API keys, Grok Voice calls, tighter compaction, and fixes for hand-offs, git, sync and the composer.

### Usage and credit

- xAI API keys show your remaining prepaid credit, this month's usage and your spending limit. Add an xAI management key (console.x.ai → Settings → Management Keys) on the provider's Usage tab.
- OpenAI API credit and spend readings have been removed. ChatGPT/Codex subscription usage is unchanged.
- When access expires or is refused, the amount is hidden and you are asked to sign in again or replace the key, instead of seeing old numbers.
- Usage panel numbers no longer flip like a clock when they change.

### Voice

- Voice calls can use Grok Voice with an xAI API key, with 28 voices to choose from.
- Nine more GPT Live voices.

### Context

- Compaction now brings a session down to about 15% of the context limit you chose, for example about 60k on a 400k limit. When an automatic compaction has to wait for a summary, the chat shows "Compacting context…".
- Agents receive the memory snapshot only when they do not already have it, so prompts are smaller.

### Sessions and agents

- Your chats without a project are normal sessions: shell, file edits, the Python kernel and code subagents, governed by the chat's permission mode (Accept Edits included). They run in the workspace's new `no-project` folder, attachments stay readable without a prompt, and subagents no longer need a project. API-key, non-owner, agent-preview and unattended chats keep the read-only surface.
- "Compact first" sends your draft after compaction and reactivates a settled chat. "Restore unsent draft" puts attachments back once, in place.
- A question written in an agent's reply no longer marks a chat as waiting for you while it is still working.
- Hand-offs keep a pending question answerable across the move, and a queued hand-off starts once the current work finishes.
- The composer remembers its worktree settings per project. The effort panel animates when fast mode is on.
- At most three live notification banners show at once, for example when you archive many chats.
- Opening a busy chat mirrored from another worker loads from a fixed checkpoint instead of stalling.

### Git

- Windows and macOS installs clean up the Git file-monitor setting and background daemons left by older versions once at startup. Later deliberate re-enabling is respected.
- Plain-folder projects hide the Git controls. Creating a repository works without a configured Git identity and can be retried if it fails.

### Updates

- An install that can never run is finished or cleared, so update progress no longer shows a stale error.

## 1.0.1

Fixes from the first day of public use, plus a built-in Android emulator, faster session search and smaller prompts.

### Session search

- SessionSearch is much faster on large installs. It now searches a separate copy of the chat text instead of reading whole transcripts.
- After you update, AI Shuffle builds that copy once in the background. On a large install it takes about 1 GB of extra database space. Until it finishes, search keeps working the old way.
- `%` and `_` in a search now match those characters. Before, they acted as wildcards. For very common words the top results can also come back in a different order.
- If you go back to an older version, the copy stays in the database and keeps being updated. To remove it, run `python -m app.maintenance.session_recall_projection --remove`.

### Phone apps

- New Phone panel: AI Shuffle can run an Android phone emulator on Linux x86_64 workers with KVM. Install it once from the panel (about 2 GB from Google, after you accept the Android SDK License), then watch the screen live and tap, type and use Back, Home and Recents yourself.
- Agents can boot the emulator, install an APK, open it, tap and type, read the screen layout and take screenshots with the new Emulator and EmulatorScreenshot tools, so they can test the phone apps they build.
- Docker installs need `--device /dev/kvm`; without it the panel explains what is missing. iOS is not supported yet. See Android emulator.

### Browser

- Split one-time-code boxes (one box per digit) now take typing from the Browser panel, including Backspace.
- Copy text from the page to the device you are using: select it and press Ctrl+C or Cmd+C, or use the new Copy button. Password fields are never copied.
- A session keeps its browser after it switches its own checkout to another branch during a turn.
- When a site refuses to show its captcha to the shared browser, the agent and the panel both say the step needs your own browser instead of waiting on an empty box.

### Sessions and agents

- "Compact first" queues your message after compaction and clears the composer, so you do not need to send it again. If compaction fails, the message still runs with the original context and the failure stays visible. If you press Stop, its text and attachment references stay in the transcript as "Not sent (stopped)" and are not run automatically. "Restore unsent draft" puts them back in the composer without rewinding sent history. Retrying an unacknowledged request does not send it twice. Compacting also reactivates a settled chat, just like sending a message.
- Moving a session between workers is faster. Both workers now log how long each step of the move took.
- Agents start with a smaller prompt. They load only their everyday tools up front and see the rest by name, so you may see an agent look up a tool (ToolSearch or `read_tool_docs`) the first time it uses it.
- Answering an agent's question resets the peer-chat budget, so a long, supervised run of chats no longer stops partway.
- Settling a session can no longer be undone by an older write that arrives late.
- Logging and disk work no longer pause the server when the disk is slow.
- A session whose checkout was left on a detached commit is reattached instead of refusing every message.

### Android app

- The Google Play build leaves out on-device app control, which Play does not allow; the APK from the downloads page keeps it.

### Desktop

- Desktop installs that updated from 0.9.6 and now show 'No verified database restore point exists': install the latest installer from the releases page; your data is untouched.

### Settings

- Hidden settings pages stop polling in the background.

## 1.0.0

The first release from the public repository, [github.com/HobbyCoders/ai-shuffle](https://github.com/HobbyCoders/ai-shuffle). It is built and signed there, and it brings the fixes and features below on top of 0.9.6.

### Updates and installs

- Releases are now built from the public repository and signed with a new update key. Installs on 0.9.6 already trust it and update in-app as usual. Older installs should update to 0.9.6 first: Docker installs pull the `0.9.6` image (keeping the data volume), Windows updates in-app, and Linux reinstalls the 0.9.6 package.
- The Android app has a new signing key. If you installed the APK from the downloads page, uninstall it once and install the 1.0.0 APK. Google Play installs update normally.
- Release notes, issues and pull requests start fresh in the public repository; earlier issue and pull request numbers refer to the private archive.
- Local use needs no license, and the Docker image pulls without a registry login.
- The daily update channel is now called nightly. An existing edge setting keeps working and is treated as nightly.
- Windows desktop: if an update fails on its first start, the app goes back to the version that worked instead of leaving the worker stopped. Leftover worker processes from a crash are cleaned up safely.

### Sessions and agents

- Long sessions keep their prompt cache after short pauses, so compaction no longer treats every quick wake-up as a cold start.
- Background jobs report their completion once per run. A restarted job is never shown as finished because its earlier run ended.
- When the browser tool cannot run, the agent is told why, for example that its checkout is no longer on its branch, instead of a bare "HTTP 503".
- Session tools such as starting, listing and archiving chats keep working after a paired device renews its credentials.
- Hand-offs between workers are more reliable in both directions.
- Delegated workers get checkouts that are ready for setup and review.
- Long chats open faster: the transcript loads in bounded pieces and avoids repeated scans.

### Terminals

- Open a terminal from the Files panel, and watch a background job's output read-only.
- Terminals can run on SSH hosts you have granted to the chat.

### Private access and network

- Owner-approved SSH host names and labels for saved connections.
- Network members keep room to connect on a busy LAN, and session-move refusals are logged.
- Fixed a membership update that could roll back to an older generation.

### Connectors and docs

- Microsoft Teams is available as an experimental connector that you turn on yourself.
- The security docs now spell out what agent shells can access and the limits of Docker isolation.

## 0.9.6

AI Shuffle is now open source under AGPL-3.0. Local use is free and needs no license; an AI Shuffle Cloud plan only controls remote workers.

### Open source and accounts

- The app, desktop launcher and docs are published under AGPL-3.0 with a public README and contributor files.
- Run free without a license. Settings → Cloud replaces the License page and only manages remote-worker seats.
- Public downloads on hobbycoders.com; no invite gate and no trial.
- Deleting a HobbyCoders account also erases its licenses.

### Updates

- Settings → System → Updates lets you pick the stable or nightly channel.
- Updates accept more than one signing key, so the signing key can be rotated without breaking installed apps. Windows launchers refresh themselves to version 3 on this release; source-bootstrap installs refresh their starter.
- The edge publisher identifies itself to the update server (scheduled publication had silently stopped).

### Sessions and transcript

- Hand-offs between workers show as one row that moves through starting, sending and done, and settle only when the other worker actually takes the session.
- Settling a chat dismisses its pending permissions, questions and private-access cards everywhere.
- Needs-you marks follow the exact question revision you answered, including when you answer from another device.
- The work log keeps one entry per live run across merges, splits and reloads; failed tools and agent rows fold into the run.
- Run headers stick within their run; the open fold header stays at the top.
- Mirrored chats reload only on first catch-up and show a sync pill while they catch up.
- The context meter never invents a 200k window; it shows tokens used when the bound is unknown.
- The assistant home chat cannot be renamed, forked or deleted, including during batch deletes.

### Help and reporting

- Report AI content from the Help form, with a reply flag and a local-only fallback when the cloud is unreachable.

### Workers and tools

- Terminals: Ctrl-C works again when the app itself was started with SIGINT ignored.
- Git worktrees are created, removed and pruned one at a time per repository, so parallel agents no longer race.
- Image attachments are validated pixel by pixel after the header check; empty or unreadable images are refused cleanly.
- Model picker keeps stored provider models intact and shows the context window section for every model.

### Android

- Play production pack: signed APK attached to releases; production and internal tracks use the exact release tag.

### Release and publishing

- Public-repository cutover tooling: catalog repin, staged image promotion, verified digest promotion, DCO sign-off.
- CI moved to GitHub-hosted runners; tests run on the worker before every push.
- 0.9.4 and 0.9.5 were tagged but never fully published: their release acceptance checks (container, buyer install, Windows installer and Android emulator) still expected older behaviour or older CI runners. 0.9.6 is the same app with those checks fixed.

## 0.9.3

### Voice

- Voice calls read whole replies aloud, including question cards.
- The call bar can be moved, and on desktop it can pop out into its own window.
- Call volume is in Settings.

### Beta and accounts

- Fixes to sign-in handling for compliance.

### Workers and data

- Workers on the same network sync with each other directly over the LAN.
- Export all of your data as one ZIP file.
- Clone a project straight from your GitHub repositories.

### Plugins and connectors

- Plugins can use Google sign-in.
- The Signal, iMessage and BlueBubbles connectors work again.

### Fixes

- Windows: the app starts reliably, and the Updates settings no longer fail with "access denied".
- Docker: updates install correctly.

### Action needed

- If you edited the description or prompt of General Purpose, review it after updating: updates keep edited text, which may still send work to the removed Explore agent. Use **Agents → General Purpose → Restore defaults** to adopt the new text; restoring replaces customized fields with defaults.

### Agents and providers

- General Purpose now completes assigned investigations, root-cause diagnosis, code or PR reviews, audits and reproductions, including report-only work, instead of handing the task back to another role.
- The built-in Explore agent is removed. General Purpose, or the calling agent itself, handles searches and investigations. Updated workers retire the stored built-in and ignore it when synced from older workers; custom agents with the same name are kept. Automations using the removed built-in are preserved on General Purpose but disabled for review before re-enabling. Removing the roster entry and changing prompts costs each affected agent one uncached prompt after workers update.
- On startup, workers move a built-in agent's name, description and prompt to the current default when you never edited that field. Edited fields, tools, model, memory, skills and subagent settings are kept, and a second start changes nothing. Each worker updates only its own copy, so this never overrides an edit you made on another worker. A worker on an older release leaves text written by a newer one alone.

### Sessions and interface

- Moving a chat to another worker while it works: the move also waits for queued messages and a wake-up about to fire, and gives up after 10 minutes. Messages you send meanwhile are held and run after the move, or here if it is cancelled. Scheduled wake-ups move with the chat, a queued move survives a restart, and an open approval or question must be answered first.
- Automatic native compactions now leave durable transcript records. Older compaction records remain available after reload even when their conversation prefix has been compacted; records retain their timestamp, trigger and available token counts without exposing summary text.
- Context-window picks in existing chats are saved immediately, without needing another message. They apply on the next turn and survive wakes, retries and model changes without silently increasing a smaller pin.
- On touch, the session swipes are swapped: swipe a row left to settle it (or bring a settled one back to Active), and right to archive it.

## 0.9.1

- The phone chat controls are redesigned: a larger composer, a quick bar for model, effort and access, one "Chat controls" panel, and prompts you approve or deny above the composer. The Android app can switch the worker it shows from the "Connected to" bar.
- The Agents page has a list and a separate detail view with tabs. Subagents share one default model, set under Agents > Models; a pin on an agent still wins.
- An agent starts a subagent or a new chat on a different model only when you named that model or approve a prompt.
- Subscription providers have a "Resume when the limit resets" setting, off by default. A chat that stopped at a usage limit continues after the reset, compacting first if you leave that on.
- A delegated chat warns before a send that will be expensive after a long pause, with a "Compact first" button. `/compact` now works in native sessions.
- Running tasks have one list that groups swarms and opens an agent's transcript. Notifications appear in one place under the chat header.
- Archived chats are read-only until you restore them. "Update and restart" waits for running work and says so. Moving a chat to another worker mid-turn waits for the turn to end.
- Notification sounds are removed.
- Fixed: `/compact` in delegated Claude chats now reduces context, voice calls no longer cut speech short or drop words, resumed subagents show as running, and the Windows installer's update check no longer stalls on a first-run dialog.

## 0.9.0

- The persistent assistant has a simpler, talk-first view. It asks for approval in the conversation, reports back when work it started finishes, and keeps to a daily spend limit and a time limit per job that you set on the Assistant page.
- Subagents can run on another of your workers and report back to the chat that started them. You can message them, stop them and answer their approval prompts from that chat.
- Plugins are installed switched off and reviewed before you enable them. Claude Code and Codex plugins can be imported, an agent can find and install a plugin for you to review, and a plugin can sign in to an outside service.
- Claude sessions show your plan usage in the app and show compactions in the chat.
- Memory keeps facts that curation retires in an archive you can still search, and Settings > System shows a Memory health row.
- Automations can run on a model you pick for them.
- Fixed: the assistant no longer asks you to select a project, the call button no longer disappears after loading the app, and "Load older sessions" loads more each time.

## 0.8.22

- Add the persistent assistant: one long-running assistant that stays available across your sessions.
- Long conversations compact less often and keep more of their prompt cache, which lowers cost on Codex models.
- Delegated Claude Code sessions behave more like Claude Code itself, and search tools are no longer missing from them.
- Move local sessions to another worker again; project sessions carry their Git state and context with them.
- Change permissions, effort and Fast mode while a session is running. Fast mode and context controls now work for newer models that support them.
- The chat header's Git controls are folded into one Changes button and panel. Mobile action rows are reorganized, and busy Git worktrees are protected from cleanup.
- Sign in to other workers with your account, without approving each one on your phone. Android account sign-in links no longer reach a 404 page.
- See remaining provider usage without setting up an extra billing key. Claude subscription usage refreshes correctly again.
- Stop stays visible while a session runs, also when you have a draft, and works for sessions on another worker.
- Suggested replies fill in only on Tab or a double-click or double-tap.
- Pending messages from other sessions show who sent them.
- Rewind is disabled for mid-turn messages that have no checkpoint.
- Fix sidebar status drift, missing PR status, slow history replay and slow cross-worker sync. Large history syncs no longer block new sessions.
- Your first message is saved before another worker is contacted, so a timeout no longer leaves an empty session.
- Imported Claude Code sessions keep their original dates.
- Fix the Android multi-file picker, the mobile swipe gesture and mobile Git controls.
- Fix live preview reloading while you scroll or type, and lower the built-in browser's memory use.
- Desktop update checks are more reliable, the bell respects each worker's update scope, and the UI no longer shows stale cached pages after an update.
- Installer updates are verified before activation, and the app explains when a stored update needs a newer container image.
- Improve oversized-image recovery, rewind matching, permission persistence and private-access confirmations.

## 0.8.21

- Desktop update downloads now wait for an active update check to finish instead of silently losing the download request.

## 0.8.20

- Resume project sessions on another worker through Git remotes, without transferring file bundles. Chats without a project move by transferring their history.
- See ChatGPT subscription usage refresh without having to send another message.
- Desktop first-start updates stay visible and no longer lock the app.
- Choose provider-specific models for delegated tasks.
- Worktree status refreshes in the background, and the update button avoids polling peers every two seconds.
- Ship It cleanup stops sessions still running in its worktree before removing it. Shared project checkouts keep their existing behavior.

## 0.8.19

### Action needed

- After upgrading, sign out of Claude Code and in again with `claude auth login` (see [Updates](/docs/getting-started/updates)).
- Check automation schedules that use weekday numbers. They now follow standard cron: 0 and 7 are Sunday and `1-5` is Monday to Friday. Before, they ran one day late (`1-5` ran Tuesday to Saturday). Schedules that use day names, such as `mon-fri`, are unchanged. See [Automations](/docs/features/automations#cron).
- If you use API users limited to certain agents, make sure every call uses one of those agents. Calls for any other agent are now refused, and an API user with several agents must name the one it wants.
- If a chat connection you created in the app never answered, give its API user an agent in **Settings → API**.
- If an integration uses an API key to read, continue or stop sessions that key did not start (for example sessions you started in the app, or ones started with another key), it is now refused. Start those sessions with the same key, or use an owner token.
- If a reverse proxy in another container or on another host sits in front of AI Shuffle, add its address to the new `TRUSTED_PROXIES` setting. Forwarding headers are now read only from this computer and those addresses; without it, the audit log and the pairing limits see every visitor as the proxy. See [Behind a reverse proxy](/docs/getting-started/install-docker-compose#behind-a-reverse-proxy-optional).
- If an integration connects to the CLI bridge WebSocket (`/api/v1/ws/cli/{session_id}`), move it off: that route is removed. Nothing in the app used it.

### Install and packaging

- The code-mode sandbox around agents' Python code is now on by default: the compose file passes the Docker security options it needs (`seccomp=unconfined`, `systempaths=unconfined` and `apparmor=unconfined`, which relax Docker's default filters for the whole container). Remove those lines or set `CODE_MODE_OS_SANDBOX=off` to opt out. **Settings → System** shows whether the sandbox is active and, when it is not, why. See [the code-mode sandbox](/docs/getting-started/install-docker-compose#the-code-mode-sandbox).
- The earlier private Docker distribution has been retired. Current installs download the public `ghcr.io/hobbycoders/ai-shuffle-server` image by version, without signing in.
- New buyer compose file with a pinned version, the right shared-memory size for the built-in browser, a 90-second clean shutdown, and a volume for the built-in browser's profile. It listens on this computer only until you choose an address.
- The Claude Code CLI is installed on demand from setup or Settings > Providers > Claude with Anthropic's own installer and kept in its own volume, so it updates itself and survives image updates. It is reinstalled at start only while Keep Claude Code installed is on. AI Shuffle runs only that standard CLI and no longer carries a copy of its own.
- The app shows its real version everywhere, taken from the release.
- Third-party license notices now ship with the app.
- A new setup wizard: welcome, owner password, license, Claude Code mode, sign-in or API key, workspace and a first agent run. See [First run](/docs/getting-started/first-run).
- The compose file lists the optional `TRUSTED_PROXIES`, `CODE_MODE_OS_SANDBOX` and built-in browser network settings, with a commented option for the code-mode sandbox. Defaults are unchanged.
- An empty on/off or number setting in the compose file (for example `BROWSER_SSRF_ALLOW_LOOPBACK=""`) now means the default instead of stopping start-up with a parsing error. Text settings keep an empty value.
- Every build now starts the real app against a real database, also with several workers starting together, and fails on any error in its logs.

### Updates

- Customer installs follow a **stable** channel: only numbered releases that passed the full container checks and a clean install are offered. Development builds are never offered.
- Every in-app update is signed for its channel and carries a digest of every source file; the worker verifies the files before building and again before every start. Python packages install only from a hash-pinned lock.
- Release notes are shown next to the update button and in the desktop app's update prompt.
- Update checks run when the app starts and once a day, and send nothing about you. See [Updates](/docs/getting-started/updates).

### License

- New **Settings → License** card and an app-wide license banner. During the beta it reads **Beta: no license needed**.
- Licenses covered one account with up to 3 workers. Leases lasted 14 days offline, with 14 days of grace after a failed payment. Without a license, a worker kept your data available but did not start new agent runs. AI Shuffle is now free to run; see [AI Shuffle Cloud](/docs/getting-started/cloud).
- You can free the seat of a worker you no longer use from any worker.

### Security

- Chat connectors (Telegram, Discord, WhatsApp and others) refuse to start without a sender allowlist and check it again on every message and approval. Tool approvals for connector turns go to you in the app, never to the chat. WhatsApp messages must carry a valid signature.
- Agent tools can no longer read the app's own secrets: its encryption key, database settings, the CLI's credentials and the GitHub CLI's login.
- Agents and the built-in browser can no longer reach addresses on your local network unless you allow them.
- Bypass permission mode is never remembered as your default.
- The GitHub status and documentation routes need authentication, and the interactive API documentation is off in production.
- Logs no longer record sensitive values, and push notification endpoints must use HTTPS.
- In Ask mode, sessions on a Claude subscription now ask before app tools that change things (hooks, MCP servers, schedules, memory, computer use, paid generation, background commands), as other sessions already did.
- Project file browsing, upload, rename and delete stay inside the project, and a session or worktree must belong to that project. Deleting or renaming a link acts on the link, not its target.
- API users limited to certain agents are held to them on every query, conversation, WebSocket and voice request.
- Session events, live session sync, stopping a turn and the active-streams list apply the same API-user access checks as other session requests. Importing a session file is owner-only.
- Signing out with an owner token revokes that token.
- Hooks run without the app's secrets in their environment, credentials in URLs are removed from webhook payloads, and a guard hook that cannot start blocks the tool call instead of allowing it.
- An unused route that returned a decrypted provider key is removed.
- API keys act only on sessions they started: session requests, conversations, live sync, the chat connection and voice calls refuse another key's or the owner's sessions. The owner is unrestricted.
- "Always allow" from an API key is remembered for that session only, so a key can no longer save a rule that approves tools in the owner's sessions.
- Voice call routes (secret, call, hang up, state, configuration and the audio connection) now check who owns the session, like other session requests.
- The built-in browser now runs behind a local proxy that checks every connection, including WebSockets and each redirect, against the address it actually connects to. Cloud metadata addresses and the app's own ports are always blocked; other services on this computer stay reachable by default. The browser does not start without the proxy.
- The browser's page snapshots no longer show what is typed in password fields.
- Plugin installs refuse names and versions that are not plain folder names, clone URLs that are not https, http, ssh or `git@`, and links that point outside the plugin, and uninstalling never deletes anything outside the plugin folder.
- Importing settings refuses plugin and marketplace names that would read or write outside the plugin folders.
- Discarding changes in Git can no longer delete the project folder, the repository or a linked folder; only files inside the checkout are discarded.
- Worktree and per-branch checkout paths that would land outside the project are refused.
- On Claude subscription sessions, "Always allow" on a Bash command whose programs cannot be worked out (such as `echo $(whoami)`) now allows that one call instead of every Bash command.
- On Claude subscription sessions too, a tool call is denied when its `PreToolUse` hooks cannot be run or run past their deadline.
- Computer use starts only after an approval was recorded for that call, whether it came from a prompt, a remembered rule, a hook or the permission mode.
- Pushing from the Git panel accepts only plain branch names, so a branch name can no longer run a command, turn the push into a mirror push or delete a remote branch. Base branches and GitHub repository names that look like command options are refused too.
- Cloning: API keys may clone only HTTPS or SSH remotes, and the owner may clone a local folder only from inside the workspace or a project. Note: `git://` sources and `transport::` helper addresses are now refused for everyone.
- Passwords and tokens in clone addresses are removed from Git status, stored remotes, logs and error messages, including plugin install errors. Git itself keeps the working remote.
- Discarding changes also refuses Windows and macOS spellings of `.git` (short names, stream names, trailing dots, case and Unicode variants) and links that lead to it. Upload, rename, new folder and delete refuse every spelling of `.git` as well.
- Git requests refuse a worktree that belongs to another project.
- The built-in browser's network proxy can no longer be switched off with a differently spelled browser switch, and IPv6 addresses that carry an IPv4 address are checked as that IPv4 address. Requests the proxy blocks are reported as blocked instead of retried.
- Sync conflicts no longer keep secrets in plain text, the conflicts list is owner-only, and conflicts stored earlier are cleaned on the next start.
- Forwarding headers such as `X-Forwarded-For` are trusted only from this computer and from addresses in `TRUSTED_PROXIES`, so other machines on your network can no longer dodge attempt limits or fake audit addresses. Note: behind a reverse proxy that is not on this computer, set `TRUSTED_PROXIES` (see Action needed).
- Pending device challenges are counted per requester, and a flood from unknown addresses is refused instead of pushing out a member's pending challenge.
- Prompts, permission answers and Stop never go to a device that was removed from the network; its sessions stay read-only copies you can fork. A browser panel relayed from a removed device closes.
- Agents' Python code (code mode) keeps its safety checks and its connection to the app out of the code's reach, including after a restore from a checkpoint.
- On Linux, code mode now runs agents' Python inside a bubblewrap sandbox with no network and none of the server's files when the system allows it. The new `CODE_MODE_OS_SANDBOX` setting chooses `auto` (the default: sandbox when available), `required` (refuse to run code without it) or `off`. The Docker image includes bubblewrap; the sandbox needs the Docker security options `seccomp=unconfined` and `systempaths=unconfined` (plus `apparmor=unconfined` on AppArmor hosts), which the error message and the log name. See [the code-mode sandbox](/docs/getting-started/install-docker-compose#the-code-mode-sandbox).
- The permission prompt's Enter and Space shortcuts approve only once the prompt has been on screen for half a second, so a key meant for the message box or a held key no longer approves a request. Enter on a focused Deny button or in a text field no longer approves either.
- Each permission request gets its own prompt: a ticked "Always do this" no longer carries over to the next request, a double-click answers only one request, and clicks right as a new request appears are ignored.
- API keys of 10 or 11 characters are now fully masked instead of shown whole.
- Code mode: when `required` finds no sandbox, saved skills are no longer marked broken; they are checked again once the sandbox works. A skill saved while its self-test could not run stays unused until the test passes. A sandbox that refuses a later start falls back to running without it in `auto` and fails the cell with the reason in `required`.
- Code mode's checks inside the process also block a denied function started directly as a new thread.
- On Windows, drive-letter and network (`\\server\share`) paths count as local folders when cloning, so an API key can no longer clone a local repository through them.
- Passwords that contain `@`, and `ssh://user:password@` addresses, are now fully removed from clone addresses in logs and messages.
- Forwarded addresses written with a port or in brackets, and IPv4 addresses written as IPv6, are matched against `TRUSTED_PROXIES` and counted per visitor.
- Plugin names in a repository's own settings can no longer point outside the plugin folders.
- Code mode no longer treats a Python cell as safe while the kernel runs without the sandbox, as it does with the stock compose file. Note: in Ask mode, each cell then asks first. With the sandbox active, cells run without a prompt once its self-test has passed. The self-test now runs when the app starts; a cell sent while it is still running asks first.
- On Linux, the app better protects its own memory and startup settings from programs your agents start.
- In Docker, the app's secrets, such as your owner password and provider keys, are better protected from other programs in the container.
- A team name written by an agent can no longer make the app read files outside the teams folder or signal an unrelated process.
- Unpairing a device or signing it out closes its open connections at once; before, they stayed open until it next used a session. A device whose session token was replaced loses them within about 30 seconds. An outage of the connection service never drops a live connection.

### API keys

- Subagents and voice workers started from an API key's session now run as that key, with its tools, credentials and agents, instead of as the owner.
- Every turn on an API key's session runs as that key, including scheduled wake-ups, voice follow-ups, chat connector turns and turns sent through the REST conversation route. The one exception is a message the owner types or queues in that session's chat: it runs as the owner.
- App logs and errors, the schedule tools and remote triggers are owner-only. Session search and session views return only the key's own sessions, and voice workers give the app's settings tools to the owner only.
- Notes belong to the key that wrote them: a key sees and references only its own notes, on every synced worker too. Notes written before stay the owner's.
- MCP server settings shown to API keys and non-owner devices mask environment values, headers, arguments and credentials in addresses, including secrets inside argument values such as database connection strings.
- Importing a session with an API key refuses agents and projects outside the key's scope and files the session under the key's project. A project-limited key's new chat sessions are filed under its project.
- Usage is the owner's account data. Note: API keys now get an empty usage reading, and the usage tool refuses key sessions.
- Disabling, rotating or deleting an API key closes all its open connections at once, even idle ones: chat, session streams, the browser panel, voice calls and speech.
- Transcription, read-aloud and voice calls use the fal.ai key that the API key's policy allows instead of the owner's. A key set to bring its own fal.ai key without one is refused before anything is sent.
- A session an API key starts on another worker keeps its owner.
- Team views are limited to sessions the caller may open.
- Preview links belong to the owner: a key's sessions no longer get a preview address, and a preview token made for a key's session is refused.
- Live usage updates go only to the owner's own connections and paired devices.
- A key's sessions no longer get the shared notes folder in their workspace; the notes a key sees stay its own.

### Agents and providers

- Claude Code runs in the mode you choose (Claude subscription or API key) and never switches on its own.
- In subscription mode, a loop guard limits unattended turns and background agent run time (**Settings → Providers → Loop guard**).
- AI Shuffle no longer runs its own Claude sign-in.
- Sessions on a Claude subscription use the app's tools reliably again: allowed tools run without extra prompts, background work between turns is kept, and turns no longer hang when nobody can answer a permission prompt.
- A permission prompt nobody answers is denied after 15 minutes, so background, API and automation runs finish instead of waiting forever.
- Agents you create for a project are saved where sessions look for them, so they now appear as subagents. Project agents saved earlier are copied over the first time the project's agents are listed.
- First run creates the starter Assistant agent. Before, it picked the built-in read-only Explore agent.
- Each hook's own timeout now applies; before, every hook stopped at 60 seconds. A hook that times out is stopped together with everything it started.
- PostToolUse, UserPromptSubmit, SessionStart, SessionEnd, SubagentStop, PreCompact and Notification hooks now run. Before, only PreToolUse and Stop hooks did.
- A Stop webhook can block by returning `{"decision": "block"}`, a bad tool pattern no longer skips the event's other hooks, and hook data over 64 KiB is shortened but stays valid JSON.
- `Notification` and `SessionEnd` hooks now fire on Claude subscription sessions too.
- The `jq` that hook commands get now behaves like the real `jq` in many more cases, stops runaway programs, and hands anything it does not support to a real `jq` if one is installed.
- Messages you send while an agent is working are no longer lost or delivered twice when the turn ends, fails or waits for background work at that moment, and removing a queued message works with every provider.
- Claude subscription sessions: Stop ends the turn as Interrupted and keeps its cost instead of showing an error, works while Claude Code is still starting, and no longer makes a resumed session send the stopped message again.
- Claude subscription sessions survive a Claude Code crash between turns and unusual output lines instead of failing every later turn.
- Claude subscription sessions show Claude's real rate-limit status instead of always "allowed", and a rejected status marks the window as used up.
- A model or permission-mode switch now counts only once Claude Code confirms it; a refused switch keeps the old setting and is tried again next turn. Switching back and forth (for example Ask, then Bypass, then Ask) now lands on the last choice with every provider. A Stop or timeout while a switch waits for confirmation keeps the old value and the next turn sends the switch again; Claude Code is restarted on the recorded values if it still does not confirm. That Stop also stops the turn the switch was preparing when it is sent within 15 seconds.
- Claude subscription sessions: Stop in the pause between turns ends the turn at once as Interrupted instead of after up to 30 seconds, and the next turn no longer takes the answer of Claude Code's own background turn as its reply.
- Changing the effort mid-session now takes effect. Note: it restarts the session's engine; the conversation is kept.
- Other providers: a reply cut off mid-stream is reported and retried instead of saved as a finished answer, and text already received is kept and marked as interrupted.
- Other providers: errors show the provider's HTTP status and message. A 429 shows the usage-limit notice (wait for the window to reset) only on a subscription login (Claude, ChatGPT/Codex, SuperGrok); on an API key it shows a plain rate-limit notice. HTTP 504 and timeout errors are retried like other brief failures.
- Other providers: a provider that sends nothing for 60 seconds is retried only when not even the response headers arrived; once it has answered, the turn ends as a reply cut off mid-stream instead of sending the request again. This now covers OpenRouter, OpenAI (Responses) and OpenAI-format `custom` providers too, which before waited up to 600 seconds on a silent server. Note: a turn on one of these that used to wait longer than 60 seconds for its first byte now fails; raise `PROVIDER_FIRST_BYTE_TIMEOUT` if a hosted provider needs longer.
- OpenAI (Responses): a provider that answers and then sends only keep-alive heartbeats, with no event, now ends the turn as a reply cut off mid-stream after `PROVIDER_READ_TIMEOUT` (600 seconds) instead of waiting for the 900-second call limit. This applies only before the first event: after it, heartbeats keep a long reasoning step alive up to `PROVIDER_STREAM_DEADLINE`, and with that set to `0`, without limit.
- New settings for sessions on other providers: `PROVIDER_READ_TIMEOUT` (600 seconds between two reads of a reply), `PROVIDER_STREAM_DEADLINE` (900 seconds for one whole call), `PROVIDER_FIRST_BYTE_TIMEOUT` (60 seconds for the first byte, every provider) and `PROVIDER_FIRST_BYTE_TIMEOUT_LOCAL` (the first-byte wait for a provider on this computer or the local network, such as Ollama or vLLM; off by default, since a local server can hold its reply while it loads a model). 0 turns off all but the first.
- Other providers: an out-of-credit refusal (such as OpenAI's `insufficient_quota`, which arrives as a 429) is reported as HTTP 402, is not retried and no longer shows the usage-limit notice. Any other 402 shows the provider's own message, for example OpenRouter asking for fewer `max_tokens`.
- Other providers: an OpenRouter reply that carries an error mid-stream is reported as an error, with its partial text kept and marked, instead of saved as a finished answer. **Resume** works after a reply interrupted by a provider error and sends the failed request again.
- Other providers: tool calls sent without an id each get their own, a tool call cut off by an error shows the error, and replies without usage figures are accepted and estimated instead of dropped or counted as free.
- Usage figures AI Shuffle had to estimate (a provider that reported no token counts, or a reply you stopped before its counts arrived) are now marked: **≈** next to the cost under the reply and **est.** on the Stats tiles and rows that include them, with the reason on hover. The amounts still count toward budgets. Local models are never given a dollar price, even when the model's name matches a hosted one; before, such a model could be billed at the hosted rate. See [Modes and costs](/docs/getting-started/modes-and-costs#when-usage-numbers-are-estimates).
- OpenRouter-only request fields are sent only to OpenRouter.
- Sessions on other providers still set to the retired Auto mode now run as Ask everywhere; before, their prompts were approved automatically.
- Runs nobody watches (automations, connectors, API turns) follow the permission mode as a watched session would. Note: on other providers, Accept Edits and Bypass now run the calls the mode allows instead of waiting 15 minutes and denying them; Ask still waits. Screen control still asks, and is denied when nobody can answer.
- Accept Edits now means what it says: file edits (Edit, Write, MultiEdit, NotebookEdit) run without asking, and every other tool asks as in Ask. Note: before, it ran every tool except screen control on other providers and approved every prompt the Claude Code CLI raised; an agent that relied on that for shell commands, Python cells or web fetches now gets a prompt (and, where nobody can answer, the call is denied or waits as in Ask). Choose Bypass for an agent that should run everything.

### Sessions and interface

- Long sessions have a redesigned timeline for moving through earlier turns.
- Saving a remembered fact works when the agent also sends a revision.
- The usage panel keeps Claude usage after a restart and on every device. Unchanged readings no longer look stale, a window that has rolled over reads "awaiting next report" instead of "resets in now", and stale sections show when they last updated.
- The usage panel re-reads usage at most every 30 seconds however often you open it, keeps its last readings when a read fails, and a stale provider shows when it last updated and when it checks next.
- Background API queries update the rate-limit readings, and the 7- and 30-day analytics ranges cover exactly 7 and 30 days.
- Access requests in a chat update when something changes instead of asking the server every two seconds, and **Saved connections** refresh in every open session.
- Links between documentation pages open inside the Docs panel instead of a missing page. The docs were checked against the app and corrected, including hooks, connector setup, menu paths and the API reference, which now covers the endpoints it left out.
- Menus and messages name the right settings pages (**Settings → Providers → Devices**, **Settings → Account**, **Settings → API**).
- The broken "Manage project knowledge" search action is removed.
- A session file with a damaged or unusual line no longer shows an empty history, token totals are no longer counted several times, and rewinding to an earlier reply keeps the reply you chose.
- The automation edit form shows the webhook URL and a secret you can sign requests with, and run history shows what started each run (Schedule, Event, Connector, Webhook or Manual) instead of always "Manual".
- Plugin details show the Hooks badge for plugins that contribute hooks, and plugin errors show the real reason.
- The chat connection survives a malformed message instead of closing.
- Large file uploads in the built-in browser get more time instead of failing after 30 seconds.
- Built-in browser: reading a page's response gives up after 5 seconds instead of holding the browser forever on a stream, a long value typed into a field is typed in full instead of stopping part way, and a redirect to a blocked address names that address.
- The Ask prompt for a Python cell is titled "Run Python code", says it appears because the kernel runs without the sandbox, and shows the cell's first 20 lines as a code block instead of escaped text. Every other prompt keeps showing the command, file or address it asks about.
- After you switch project, a slower answer for the project you left no longer replaces the hooks, MCP servers, agents, memory files or GitHub details of the one you are on, and its failure no longer shows as an error there. These panels show the server's reason when a load fails.
- Usage panel: OpenRouter shows the current period's percentage and reset time (a key with 20% used showed 100%), and Codex keeps its windows and plan when a reply carries only credit figures.
- Usage panel: one unreadable provider no longer blanks every provider, readings restored in the browser and carried over from an older reading go stale on schedule, and very small percentages no longer round to "0% left" or "100% left".
- Usage panel: reset times are read as UTC, an open panel refreshes when a turn ends, every device shows the latest reading, and the usage tool agrees with the panel on how fresh each window is.
- **Browse All** in the model catalog greys out models no tool uses, fal.ai speech-to-text models now appear for the transcription tool, and a failed catalog refresh shows why.
- The owner access screen no longer stays on "Loading..." when the worker does not answer or is older.
- Form errors from the server show as text instead of "[object Object]".
- The settings import dialog describes what it copies (hooks, enabled Claude plugins and Codex settings).
- Rewinding a session whose history is out of step no longer deletes replies you kept.
- Note autocomplete and the chat history list load faster in large projects.
- The notification tool reports a push as delivered only when a device confirmed it, and points to the in-app notification center otherwise.
- **Allow All** and **Deny All** in the permission queue wait for the same short delay as the single-request buttons, so they no longer answer a request that just appeared, and focus moves to the next prompt or back to the message box.
- On a phone-sized screen, opening a session from a notification in the menu drawer closes the drawer. Closing the drawer from a menu item or a notification returns focus to the menu button unless the opened page takes it.

### Accessibility

- Dialogs and the command palette keep keyboard focus inside while open, close on Escape and return focus where it was. Enter on a focused Cancel or Close button no longer confirms.
- The message box, icon-only buttons, menus, fields and each API user's Edit, Rotate and Delete buttons have names screen readers announce, and states shown only by colour now also have text.
- A streaming reply is announced once instead of per word, and the permission prompt says when its shortcuts are ready.
- Row buttons in the connector, plugin, file and API-user lists name their item, the project switcher says what it does, branch menus are announced as menus, and the git dialogs announce errors and the selected mode.

### Connectors

- Creating a chat or incoming-webhook connection now asks which agent answers it. Before, new connections refused every message until an agent was assigned elsewhere.
- Changing part of a connection's settings through the API keeps the rest (such as the bot token) instead of replacing them all, and a running connection restarts with the result.
- Turning a connection on or off through the API now also starts or stops it.
- Starting a connection that is already running no longer answers every message twice.
- Incoming hooks whose name is `test`, `activate`, `deactivate` or `restart` are reachable again.
- Connections stop on a worker that a network membership change removed them from, including ones still connecting, and a connection stuck on connecting is replaced.
- Connector fixes, offered as a connector update in **Plugins** after this release: Philips Hue prefers a light whose name matches exactly over a longer name that contains it, reports a change the bridge refused (for example brightness on a light that is off) instead of claiming success, and no longer fails on an unexpected bridge answer; Home Assistant keeps the case of values (`set house mode to Away`) and `set <device> to off` turns the device off instead of on; Spotify searches with `&` or `#` in the title work; Gmail keeps a blank line in a message body out of the subject, and a reply whose original message could not be read no longer fails to send; Discord refuses to delete the bound channel however its ID is spelled; Hue, Home Assistant, Spotify and Gmail connections leave the error state on their own once the device or service answers again.

### Desktop app (beta)

- The desktop app uses your normal Claude Code login instead of a separate one.
- It tells you on first launch that agents run as your user account.
- Each launch uses its own token between the window and its worker.
- `Start AI Shuffle.cmd` on Windows now starts the desktop app; a broken path stopped it before.
- **Worker → Worker Status…** now offers **Open AI Shuffle** to return to the app.
- An update that fails partway reports the failure and starts the worker and database again instead of leaving them stopped.
- A worker that cannot start shows an error instead of staying on "starting", and quitting no longer tries to stop a process that is not the app's database.
- Only AI Shuffle's own pages get microphone, clipboard and fullscreen access, and sign-in or payment pop-ups get none. The launch token is sent only to the worker.
- A background script left behind by a sign-in or payment pop-up no longer breaks the app until its profile is cleared. The worker's own background scripts get the launch token, pop-ups that open another site run in a separate session with no token or permissions, and leftover background scripts are cleared at start and when a pop-up closes.
- **Quit** from the tray stops the worker cleanly and forces it after 60 seconds; closing the window offers **Quit Anyway** if stopping fails again.
- The unused `aishuffle://` link handler is removed, so web pages can no longer launch the app.
- The desktop app reports update status to the web interface every 30 seconds, and at once when the phase changes (checking, available, downloading, ready), with less load on the worker. Download percentages in the web interface move in 30-second steps. One missed report no longer makes the update button say the updater is unavailable.
- **Restart and update** from the bell asks first while sessions are running, and says so when it cannot tell.
- A worker health reply cut off partway no longer leaves the app on "starting" and makes **Quit** hang, and an old worker exiting late no longer marks the new one failed. Opening the app from the dock or tray during the first-launch notice no longer starts the worker before you accept it, and two quick opens no longer create two windows.
- A worker health check that answers one byte at a time now gives up after 5 seconds and says why, instead of holding start-up.
- `worker.log` also moves to `worker.prev.log` when it passes 20 MB during a run, so a long run no longer grows it without limit. `worker.prev.log` then holds this run's earlier output instead of the previous run's log.
- An update lock left empty or damaged for more than ten minutes is taken over, so updates no longer stay blocked until the file is deleted by hand.

### Android app

- You can delete your HobbyCoders account from inside the app.
- **Settings → About** no longer crashes.
- App and website text points to **Settings → Providers → Devices** and the **Sign in** button that exists.
- Devices still registered by older Android builds with a UnifiedPush address are treated as unable to receive push, so notifications to them are no longer counted as delivered.
- Voice calls in the Android app now use the voice built into the chat page, the same as the website. The app's own call screen, the mic button in the chat toolbar and the **Start voice chat** entry on a worker's menu are gone; start a call from the voice button in the chat instead.

### Remote access and accounts

- Workers signed in to the same Shuffle account now always talk to each other over the encrypted tunnel, even on the same local network and even if they were paired with an invite code; the plain local address is used only between workers that are not signed in. A worker whose tunnel does not answer shows as offline instead of being contacted over plain http. Invite codes are for your home network or a VPN: a plain `http://` invite to a public address is refused, and the Devices panel says so.
- Remote access keeps working through short outages of the connection service.
- The connection service no longer stores synced data. Sync between your workers stays end to end encrypted.
- Account devices that ask for owner access must be approved on each worker (**Settings → Providers → Devices**).
- Two workers with different versions of the same plugin no longer send each other updates forever. Adding a plugin or turning one on or off is shared; each worker keeps the version it has.
- Addresses and capabilities that other workers and your account's device list report are checked before they are kept: credentials and link-local addresses are dropped, lists are capped, and a malformed value no longer breaks a sync.
- A damaged file part from another worker no longer stops the rest of the missing files from arriving, and an artifact download reports it instead of a server error.
- Network recovery and loading an older transcript from another worker answer 409 on a worker that is not in a network, instead of a server error.

### Reliability

- Upgrading from a build before 19 September no longer fails at start.
- The app's own log lines appear in `docker logs` again.
- An approved automation run waiting at shutdown is re-queued on the next start and runs once. Runs of disabled or deleted automations are skipped, approvals older than 24 hours expire, and events that arrive during shutdown no longer create runs. Once shutdown has begun, no approved or scheduled run starts by any path, and a run cancelled after its session was created removes that empty session again.
- A catalog refresh started while another one runs waits for it, and a refresh gives up after two minutes instead of hanging.
- Error reports the app sends to the server are size-capped.
- A permission check no longer waits for the code-mode sandbox self-test to finish.

### Removed

- Message hooks. This hook type never delivered anything and only reported failures. It is gone from the API, the hook editor and the agent's configuration tools; on upgrade, any message hooks still in the database are deleted. Bash and webhook hooks are unchanged. See [Hooks](/docs/features/hooks).
- The team status bar above the chat and the `/api/v1/teams` routes behind it. Nothing has recorded agent teams since the streaming rewrite, so the bar was always empty. Team cards in the history of old sessions still show.
- The voice "command" session mode. No app used it; voice sessions are always chat.
- The CLI bridge WebSocket (`/api/v1/ws/cli/{session_id}`). No app used it, and it accepted any API key for any session. See Action needed.
- Standalone outbound webhooks (`/api/v1/webhooks`). No app could create or list one, so none existed in practice; connectors and automations already receive the same session events. Any rows left by an old build are removed on upgrade.
- Endpoints no app calls: `/api/v1/permission-rules` (rules you save from a permission prompt still apply), the credential-policy routes under `/api/v1/settings`, `/api/v1/export-import` (an agent's own **Export** and **Import** remain), and `/api/v1/sessions/{id}/provider-workers` and `/stop`.
- The Android push registration routes (`/api/v1/mobile/capabilities`, `/push/token`, `/push/unifiedpush`) and the `/api/v1/mobile/notifications/stream` feed. No app version registers for push or reads the feed; the bell remains the channel that reaches you. A device's stored UnifiedPush address is dropped on upgrade, and the unused `rate_limits` and `request_log` tables from the removed rate-limit feature are dropped too.
- Code that nothing used any more. No change in behaviour.

### Fixed

- Automations: a repeated result is no longer delivered again inside the deduplication window, an approved run no longer runs alongside another run of the same automation, and failed runs show the real error.
- Files: a slow folder listing no longer replaces the folder you moved to, and a failed file in a multi-delete is reported.
- Voice calls: a dropped connection shows its error, and a call that drops after its 50-minute renewal no longer shows as live.
- Two parts of the app sharing a keyboard shortcut no longer remove each other's binding.
- A requeued permission prompt no longer causes an error in the app.
- The REST streaming query ends on its error when a turn crashes, instead of also reporting a clean finish.
- Git: **Ship It** works when a change has only new files and plugin installs from `ssh://` addresses work.
- Speech: fal.ai and OpenAI failures are reported as provider errors instead of server errors, and saving a blank voice keeps the saved one.
- Saving a fal.ai or Anthropic key while credential storage is locked says so instead of failing, and a fal.ai outage saves the key without checking it.
- MCP server names over 64 characters get the same clear error as other invalid names.
- WebFetch stops downloading at its 5 MiB limit instead of reading the whole page first, and a page with an unknown character set is read as UTF-8 instead of failing.
- An Edit with empty old text is refused unless the file is empty; before, it inserted the new text between every character.
- One malformed MCP server address no longer breaks the whole settings import preview.
- Session import: a file over 50 MB gets a "too large" error, and a malformed export (not a JSON object, a message that is not an object, a title that is not text, counters that are not numbers) is refused before anything is saved instead of failing with a server error or leaving an empty session behind. An export naming a project this install does not have is imported without a project, and re-importing the app's own export keeps its whole transcript.
- Session import also checks every message's fields before saving anything, and a transcript that cannot be written returns an error and removes the new session instead of leaving it half imported.
- In Docker, the folder browser, project paths, the default working folder for commands and sessions, the built-in browser, history, plugin paths and settings import all use the workspace chosen during setup. Before, some used the start-up folder, so paths inside the chosen workspace were refused or resolved elsewhere, and settings import skipped projects there as "outside workspace".
- Changing the workspace in **Settings** applies at once; before, some paths kept using the old folder until a restart.
- An MCP or plugin settings file that exists but cannot be read (damaged, or caught while another program was writing it) is no longer replaced by an empty one on the next change. The change is refused with an error naming the file, which is left as it was. Plugin auto-update settings are the exception and are replaced.
- A plugin install, uninstall, update or marketplace change refused for such a file is refused before it deletes, copies or clones anything, so the plugin or marketplace is left as it was and the same request works once the file is fixed. Before, uninstalling had already deleted the plugin's files, so the retry answered "not installed". A bad plugin ID in a batch install now answers 400, like a single install, instead of a server error.
- When a damaged plugin settings file is refused, a copy of it is saved next to it as `<name>.<time>.bak`. A copy never overwrites an earlier one or a `.bak` of your own, the same content is saved only once, and the five newest copies of each file are kept.
- The hooks card, the project agents, hooks and memory tabs and the build page no longer leave an uncaught error behind when a load fails; the tab shows the error, and the build page's badges stay hidden.
- Clearing the sign-in-again flag of a ChatGPT or Grok provider no longer changes how it signs in; a provider without that sign-in returns 404.
- MCP servers, plugins and the project MCP tab show a failed load or action instead of failing silently, and a failed plugin details load stays on the list. Changing project closes an MCP editor still open on the previous project's server, and removing a global MCP server from a project asks first.
- Uninstalling a plugin asks first, and the API user list stays usable while it shows an error.
- Files: a refused new folder or rename keeps what you typed, and pressing Enter twice no longer creates the folder twice.
- Clearing an API user's description or project restriction now saves.
- A Claude settings file that holds `null`, a list or text that is not UTF-8 no longer breaks every MCP server request. MCP server names must use plain ASCII characters.
- One agent file that is not UTF-8 no longer hides all of a plugin's agents, and hooks written in a plugin's `plugin.json` in the standard object form now load.
- A documentation page with a non-numeric order no longer breaks the whole documentation index.
- The phone's open-URL tool reports a malformed address or a stored expiry without a time zone instead of failing.
- Documentation: device unpairing, provider timeout settings and errors, Resume after an interrupted reply, and session import errors are described as the app behaves.
- Documentation: a second pass against the app corrected many pages (permission modes, API users, voice, usage, settings import, hooks, connectors), and new sections cover reverse proxies and the code-mode sandbox.
