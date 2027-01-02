<!--
title: Memory
description: What agents learn and remember between chats
order: 13
-->

# Memory

Agents remember things between chats, such as how you like updates written or how a project is deployed. They pick most of it up on their own as you work with them, and you never have to approve, sort or tidy any of it. **Settings → Memory** shows everything they remember, in one list.

Each memory shows where it came from (you, an agent, or learned from your chats), which project it belongs to, and when it was last used. Search finds words in the memory or in its **When this applies** line. The filter switches between **Active**, **New**, **Archived** and **All**.

A pin marks a memory every chat is told from its first message, such as "lead with the result". All others are looked up when a chat reaches the situation they describe.

## Changing a memory

Open a memory, edit it, and choose **Save**. **When this applies** tells agents when to load the memory, for example "when writing release notes". A correction agents learned, or a memory you added without that line, has **Models** instead: every model, or one model family (Claude, GPT, Gemini, Grok or other models).

**Add memory** saves one of your own. Leave **When this applies** empty and every chat is told it, so it has to be short (300 characters).

When a chat reaches the situation a memory describes, its full text is added to the chat once: with your message when your words match it, or with the result of a matching command, file or tool. An agent saving a memory can name the commands (such as `git push`), file paths or tools it applies to. Set `FLUID_MEMORY_JIT=false` on the worker to turn this off. Agents still see the list of memories either way.

A command's result arrives after the command has run, so a rule about a command, file or tool also needs to reach the agent beforehand. For these memories the list agents see at the start of a chat includes the rule itself, as one short line after **When this applies**. In Settings it's shown as **Rule before acting**, and you can edit it like the rest of the memory. If nobody wrote one, the memory's first sentence is used until you do. These lines share about 2,400 characters per chat. Rules you saved yourself get that room first, then the ones used most recently. A rule that doesn't fit is listed by its **When this applies** line alone, and **Memory health** says how many didn't fit.

Agents don't save where a piece of work stands, such as "continuing the fix in PR #123", as a memory: that goes in the chat's working notes. If you ask for it anyway, it's saved. When an agent saves a memory that looks like one it already has, it's shown the existing one so it can update it instead of keeping two. Facts about a worker's setup, such as which Python has pytest, are checked fresh at the start of each chat rather than saved as memories; ones saved before expire on their own.

- Saving a memory an agent wrote makes it yours, and it's kept until you change it.
- A memory an agent saved that no chat has used for 90 days (it wasn't added to a chat or looked up) moves to **Archived**. Agents can still find it by searching, and archived ones are deleted a year later. Memories you saved and what it learned from your corrections never expire, unless it is about one branch.
- **Restore** makes an archived memory active again. If it is an older version, the one it replaces is archived.
- You never have to settle a disagreement. When two of your workers saved different versions while apart, one stands on all of them: what you said or saved comes before what an agent wrote, then the newest. The other version is archived, where agents can still find it.
- A memory is never refused for lack of room. When there are too many, the least used are archived.

If the memory changed somewhere else while you were editing, your text stays on screen and you can choose **Load latest** to replace it with the saved version.

## How agents learn

A background learner looks back over each finished chat and remembers what it taught: facts, and how you want agents to work. The second kind comes from your corrections, for example "stop opening draft PRs" or "lead with the result". It must quote words you actually wrote, every matching chat is told it, and it can never grant permission for something; it only describes how to work.

Such a correction counts only in the project where you said it. It counts everywhere when your message ends by saying so ("In every project, ..." or "Do that in every project."), or when the chat had no project.

Older memories were often saved for every project, even when they're about one. AI Shuffle sorts those once, and moves each one that's clearly about a single project there. You'll see it as **New**, and **Undo** puts it back. Anything in doubt stays where it was.

Agents also act on lasting permission you give them, so you don't have to repeat it. Say "stop asking me before you merge, merge PRs as soon as CI is green" or "from now on use GPT for reviews", and when the chat ends your whole message is kept word for word and shown to later chats. Only your own messages count, never something an agent wrote. It has to say that it lasts: a one-time yes ("merging is fine"), a question, or a message with someone else's words quoted in it is not kept, and neither is one longer than about 600 characters; the agent then asks as usual. The permission holds in the project you gave it in, or in the same folder on the same worker for a chat without a project, unless you say "in every project".

It ends when you say otherwise, in any words: an agent you tell can end it at once, and a change you mention in passing is picked up when that chat ends. Whichever you said last counts, even if the chats close in a different order: "I'd rather merge myself" ends the earlier permission, while "ask me before you merge database changes" leaves it standing for everything else. While something you said has not been compared with a permission yet, agents ask. You can delete a permission on the Memory page, where it's listed in your own words and can't be edited. Only messages you send as the owner of this installation, on the worker that runs the chat, give permission. A message sent through another of your workers can take permission back but not give it, and another person's device or an API key can't give you any. Permission prompts and the Vault work as before.

What was just learned shows **New** for three days. You don't have to do anything about it. If it's wrong, **Undo** removes it, or brings back what it said before the learner updated it. Once you edit a memory it's yours, and the learner never rewrites it.

When a chat you wrote in settles or goes quiet, the learner reads your messages in it once for lasting permission you gave or took back. That is one short model call for most chats, and a few more for a long one, for a message that gives permission, or to compare a permission with something you said later.

It reflects on the whole chat in one further call, but only when the chat gave it something to learn from:

- you corrected the agent ("no, use the other branch") or sounded frustrated: swearing, words like "useless" or "this sucks", phrases like "I told you" or "how many times", or a message in capitals;
- you asked it to remember something ("remember this: …");
- you asked for something you've asked for before in another chat. It notices by comparing the main words of your messages, which it keeps on that computer for 90 days. It doesn't keep the messages themselves, and asking an agent to forget something clears the list;
- the same friction kept happening, such as a path that kept not existing or work done twice.

Words inside code don't count. A chat with none of these gets no reflection, and **Learning** says so. If you come back to a chat and it settles again, the learner reads only the new part.

It reads your messages, the agent's replies, the friction it noticed and the memories already saved for that place. It doesn't read the tool calls. Messages you send while the agent is working count too. Text you didn't write, such as the instructions one agent gives another, never counts as yours. It saves a preference only when it can quote your own words for it, and the same goes for facts about you. Anything else it learns, such as "the project deploys with `make release`", is looked up when it's needed.

Nothing waits for you to review it, and it never replaces a memory you saved yourself. One you delete doesn't come back. Learned memories nobody uses are archived on their own. What it learns from your corrections stays: every chat in that project is told about 55 of them at the start, those closest to your request first, and agents can look up the rest.

### Cost

The learner runs on the same model, provider and effort as the chat it learns from, so a chat on a strong model gets lessons written by that model. Each reflection is billed like a message in that chat, and a chat's text only ever goes to that chat's own model. The one exception is permission: a message that gives it or takes it back is also read by later chats in the same project, and so are your messages from a chat that couldn't be read when it ended. A chat with no learner (for example, one on a sign-in that refuses background calls) is skipped. A reflection reads at most about 36,000 characters, less if that chat's model has a smaller limit.

**Learning** at the top of the Memory page shows the last reflection (whether it ran or was skipped, and why), the model and billing it used, and today's calls against the daily limit. By default the limit is 48 calls a day on a pay-per-use provider and 200 on a flat-rate subscription. Set **Daily learning calls** to choose your own (0 picks the default). Turn off **Learn from chats** to stop the learner completely. While it's off it makes no model calls. **Recent learning** lists the latest reflections and what each one saved. **Built-in guidance** shows the instructions that ship with AI Shuffle for each model family, which can't be edited.

Until the next memory update, a worker can go back to the earlier learner, which read new activity in every chat as it happened, by setting `FLUID_MEMORY_LEARNER=continuous`.

## Deleting a memory

**Delete** is permanent and removes the memory on all your workers. Older versions of it in this worker's archive go too. It also stops agents from saving that same fact again. Past chats are not erased, so anything said in them stays there.
