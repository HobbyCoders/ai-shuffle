<!--
title: Telegram
description: Chat with your agent through a Telegram bot
order: 1
-->

# Telegram

Chat with your agent through your own Telegram bot, one-on-one or in a group. Replies support formatting and buttons.

No public address or port forwarding is needed.

## You need

- A Telegram account and the Telegram app.

## Set up

### 1. Create a bot

1. In Telegram, open **@BotFather** (the official one, with a blue check mark).
2. Send `/newbot`.
3. Enter a display name, such as `My AI Assistant`.
4. Enter a username that ends in `bot`, such as `my_ai_shuffle_bot`.
5. BotFather replies with a **bot token**, like `7123456789:AAHfiqksKZ8WmR2zMn5x_example_token`. Keep it private.

Optional: `/setdescription`, `/setabouttext`, `/setuserpic` and `/setcommands` in BotFather customize your bot.

### 2. Find your chat ID

The bot only answers in chats you list.

1. Send your bot a message (or, for a group, add the bot and send a message there).
2. Open `https://api.telegram.org/bot<BOT_TOKEN>/getUpdates` in a browser, with your token.
3. Find `"chat":{"id": ...}`. Private chats have positive numbers. Groups have negative numbers, such as `-1001234567890`.

### 3. Connect it in AI Shuffle

1. Open **Settings → Plugins**, choose **Apps** and open **Telegram**. Choose **Install Telegram** if asked.
2. Choose **Connect account**.
3. Paste the **Bot Token** and add at least one **Allowed Chat ID**.
4. Pick the agent, choose **Create Connector**, then turn on **Activate**.

See [Common setup steps](/docs/connectors#common-setup-steps).

### 4. Groups (optional)

In groups, a bot normally only sees commands (starting with `/`) and messages that mention it. To let it see every message, send `/setprivacy` to BotFather, choose your bot and pick **Disable**. Then remove the bot from the group and add it back.

## Settings

| Setting | Required | What it does |
| --- | --- | --- |
| `bot_token` | Yes | The token from BotFather |
| `allowed_chat_ids` | Yes | The chats the bot answers in |
| `enabled_action_categories` | No | Limit the agent to some kinds of actions: `messages`, `reactions`, `pins`, `polls`, `media`, `chat`, `moderation`. Empty allows all |
| `auto_approve_destructive` | No | `true` skips the Approve/Deny prompt for destructive actions |

## What your agent can do

See [How AI actions work](/docs/connectors#how-ai-actions-work). The agent can send, edit, delete and forward messages, react, pin and unpin, make polls, send photos and documents, change a chat's title and description, and ban members.

- Deleting messages, unpinning all, banning and leaving a chat ask for **Approve** in the chat first.
- Admin actions only work when the bot is an admin of that chat.
- Messages longer than 4,096 characters are split into several messages.

## Your always-on agent in Telegram

Link your private chat with the bot to your always-on agent, and that chat becomes a second window onto the agent's conversation: each post the agent makes shows up there, and what you send there goes to the agent, which answers in the same conversation you see in the app.

1. Create your agent in the app, and run this Telegram connection on the agent's own worker.
2. Under **Your account** on the connection, add your Telegram user id (your user id, not your name), and add your private chat to the allowed chats.
3. Send `/agent` to the bot in your private chat. It answers **Linked.**

- Only your own account can link, and only a private chat. A group chat can't be linked.
- Posts held for quiet hours arrive when they are released, and so does an action card the app showed during quiet hours. A long post is cut short; the rest is in the app.
- A message you send from Telegram runs with the same limits as a chat in the app, in Ask mode: no shell and no file changes. The agent can still read files in your projects, and anything else it wants to do (start a session, change a setting) waits for your yes in the app. A message from Telegram can't approve what the agent asks you about, and writing "send Dana's reply" approves nothing: reply with the code instead (see below).
- A post changed after it reached Telegram isn't sent again. A long task's progress line arrives once, when the task is done.
- A message Telegram keeps refusing, or one that couldn't be sent within a day (for example while the connection was off), is given up. Everything is still in the app.
- Photos, files and voice notes can't reach the agent from here yet. Send text.
- Anyone else who writes to a linked bot gets one line saying this chat takes messages only from its owner. Their messages never reach the agent.
- If the agent's conversation has read your Google mail, calendar or Drive, its posts and replies here can quote them: this chat is your own window on the conversation, so they are sent without the ask-first question (see [Google Workspace](/docs/connectors/google-workspace)).
- Send `/agent off` to unlink. Retiring the agent, deleting the connection or moving it to another worker unlinks the chat too; send `/agent` again to link it where the agent runs.

### Approving from Telegram

Each thing the agent wants to send, post or delete arrives in the chat as its own message once its card is in the conversation. It shows the whole card (who it goes to, the subject and the full text) and the same four-digit code as the card in the app. A long one comes in numbered parts; nothing is cut.

- Reply `send 4821` to approve exactly what that message showed, or `skip 4821` to drop it. The app then sends it, and the card in the app says it was decided from the chat app.
- Things only you can do (a payment, a refund, a password) arrive as information. Reply `done 4821` once you've done it, or `dismiss 4821`.
- The reply must be the code command on its own, typed by you. "Send it" without a code, a forwarded message, a message sent through an inline bot, a photo with a caption, or anything after the code decides nothing, and the chat says why.
- If the chat says the Telegram plugin needs an update, turn the connection off, update the plugin in Plugins, and turn it back on. Until then, decide in the app.
- To change the text, tell the agent the change in a normal message. It makes a new version with a new code, which arrives in the chat; the old code no longer works.
- If something was already decided in the app, the chat tells you when and where. If it changed since the chat showed it, the chat shows the new version instead of sending. If it never fully reached the chat, decide it in the app.
- `yes 4821` and `no 4821` still answer the permission questions the bot asks; they don't approve the agent's actions.

## Troubleshooting

**The bot does not answer.**

- Check the token. In BotFather, `/token` gives you a new one if needed.
- Check that the connection shows **Connected** in **Settings → Plugins → Telegram**.
- Check that the chat ID is in your allowed list.
- The worker needs internet access to `api.telegram.org`.

**The bot ignores group messages.** Turn off privacy mode as in step 4, then add the bot to the group again.

**"Unauthorized" errors.** The token was replaced or revoked. Get a new one with `/token` and update the connection.

**Some messages fail in busy chats.** Telegram limits how fast a bot can send, about one message per second per chat. Messages over the limit are not retried.
