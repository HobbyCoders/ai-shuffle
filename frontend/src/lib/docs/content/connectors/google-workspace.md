<!--
title: Google for your agent
description: Let your agent read and draft mail, and read your calendar and Drive, through Google's own servers
order: 15
-->

# Google for your agent

Sign in to Google once, and your agent can read your mail and write drafts, and read your calendar and Google Drive, through Google's own servers. It works on every worker in your network, including the always-on one, without you signing in there again.

Your agent can never send, reply, forward, delete, label or file mail this way. Those tools are never given to it, in any chat or duty.

## You need

- The Google sign-in client from the [Gmail connector setup](/docs/connectors/gmail#set-up): a Google Cloud project with a **Web application** OAuth client, saved in **Google app setup (administrator)**. The same client works for both.
- On the consent screen, these scopes in addition to the Gmail connector's: `gmail.readonly`, `gmail.compose`, `calendar.readonly` and `drive.readonly`.
- A secure way to sign in: the AI Shuffle desktop app, or AI Shuffle in a browser over HTTPS.

## Register the return addresses

Add each address you will sign in from to your Google client's **Authorized redirect URIs**:

| Where you sign in | Address to register |
| --- | --- |
| The desktop app | `http://127.0.0.1:8000/api/v1/google/callback` (the port of the desktop app's own worker) |
| A browser over HTTPS | `https://your-server.example.com/api/v1/google/callback` |

The sign-in page shows the exact address for the way you opened it.

## Sign in

Ask your agent "Am I signed in to Google?". It replies with a **Sign in to Google** link.

- **Desktop app:** the link opens a sign-in window. Choose **Sign in to Google in your browser**, then **Open Google sign-in in your browser**. Google does not allow its sign-in inside apps, so it continues in your web browser. The link works once, for a few minutes.
- **Browser over HTTPS:** the link opens a sign-in window that goes straight to Google.
- **Phone, or a plain `http://` address on your network:** Google refuses the sign-in there. Sign in on a computer with the desktop app or a browser over HTTPS.

Allow every permission Google asks for. When the window says **Signed in to Google**, close it and ask your agent again. It now names the account and what it can use.

## Duties

Give a duty the capabilities it needs: `mail.read`, `mail.draft`, `calendar.read` or `drive.read`.

A duty with any of these cannot also have `web.fetch`, `web.search` or `github.read`: each of those sends text the agent chooses to another service, which could carry your mail, calendar or files out. Split the work into two duties instead.

## In your conversation with the agent

Once your agent's conversation has had Google's tools, anything that could carry text out of your worker asks you first for each outgoing call and shows what it would send. Making the call again asks again, even with the same text. When the agent runs on a Claude Code model in Ask mode, one call can ask you twice. This stays on for that conversation for good, even after you sign out or restart the worker, because what it read is still in the conversation. It covers web search and fetch, image and other media tools, plugin and MCP tools, chat-app posts, starting or messaging other chats, handing work to another worker, adding to your working record and renaming the agent. It applies in every permission mode, including Bypass. That conversation, and any fork of it, also stays on its worker: it can't be moved, handed off or forked to another worker. Choosing **Always allow**, a saved rule or a hook that approves tools does not stop the questions. When nobody can answer, such as a scheduled wake-up, the call is refused.

Google's tools are not available when the agent runs on an Antigravity model, and a conversation that has had them can't run on one: pick a Claude or GPT model for it.

The rule covers what the agent's tools send out. A linked Telegram chat (see [Telegram](/docs/connectors/telegram)) is your own window on the conversation, so the agent's posts and replies there, including ones that quote your mail, calendar or Drive, are sent without asking. Send `/agent off` in that chat to unlink it.

The ask-first protection needs every paired worker to be on a build that has it. On a worker that has not updated yet, a copy made with **Fork here** from the agent's conversation does not ask.

Reading files on the worker, Google's own read tools and the sign-in check never ask.

Writing a Gmail draft does not ask either, in the agent's own conversation and in a duty that has `mail.draft`: the draft only waits in your Gmail. Sending it always asks, with a card that shows the recipients (Cc and Bcc included), the subject and the whole text, and only what you approved is sent. If the draft changed after the card was made, nothing is sent and you get a new card. In any other chat, including a fork of the agent's conversation, a draft asks as that chat's permission mode and these rules say. A Deny you saved for writing drafts still stops them, and a rule or hook of yours that asks or blocks still does.

Preparing an action and deciding one you typed are not asked about a second time, because the action's card already shows you what will be sent.

## Withheld mail

Google sometimes holds messages back from apps. When it does, your agent says how many threads were withheld and why. It never reports them as no mail.

Once you are signed in, your agent's conversation and its duties read and draft mail through Google only. They do not switch back to the Gmail connector to read what Google withheld, and they do not draft through the connector either. Sending, replying and moving mail to Trash are not prepared through the connector either: a reply or a new email is written as a Gmail draft first, and a message you want gone you move to Trash in Gmail yourself. Right after a sign-in or a restart, when Google cannot be reached, or when Google changed a mail tool so the app switched it off, the mail tools say so. Signing out hands mail back to the Gmail connector. An alert you set up on the Gmail connector itself still watches your inbox through the connector.

| Google's reason | What it means |
| --- | --- |
| Data protection policy | Your Google Workspace admin settings keep these messages from apps. |
| Spam, confidential, encrypted | Google keeps these messages from apps. |
| Suspicious sender or content, suspected prompt injection | Google flagged these messages as unsafe for an AI to read. |

Your agent cannot read withheld messages, and trying again does not help.

## Sign out

Choose **Sign out of Google** on the sign-in page. Your agent's access is removed on that worker at once, and your other paired workers lose it when they next sync. A sign-in window still open from before on the worker where you signed out is cancelled and cannot sign you back in. One opened on another worker is not: finishing it there signs you in again.

If a Gmail connector uses the same Google client, AI Shuffle does not remove the sign-in at Google, because Google would sign the connector out too. The connector stays connected, and Google keeps listing the app until you remove it under **Google Account → Security → Third-party apps and services**. To keep the two fully separate, give this sign-in its own Google Cloud project and client.

## Troubleshooting

**"Google no longer accepts your sign-in".** Access was removed in your Google account, or the sign-in expired. In Testing mode, Google ends sign-ins after about 7 days. Your agent lists nothing it can use until you sign in again.

**"This worker has no Google sign-in client to renew it with".** The Google client is set only through environment variables on another worker, so this one cannot renew the sign-in. Save the same client in **Google app setup (administrator)** on this worker.

**"A sign-in client that is no longer the one saved".** You saved a different client since signing in. Sign in again.

**"redirect_uri_mismatch".** Register the exact address the sign-in page shows.
