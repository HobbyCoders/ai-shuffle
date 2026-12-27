<!--
title: Remote Access
description: Use AI Shuffle from your phone or away from home
order: 9
-->

# Remote access

AI Shuffle runs on your own machine. There are three ways to reach it from somewhere else. Pick one, and never forward its port from your router to the internet.

| Way | Needs | Traffic goes through |
| --- | --- | --- |
| Your home network | Nothing extra | Your own network only |
| Tailscale (or another VPN you run) | Tailscale on the server and your devices | Your own private network, encrypted |
| Remote access through your HobbyCoders account | A free HobbyCoders account | A secure connection run by HobbyCoders on Cloudflare |

## On your home network

Set AI Shuffle to listen on your machine's home network address (`BIND_HOST` with Docker, see [Install with Docker](/docs/getting-started/install-docker-compose)). Any device on your network can then open `http://<machine address>:8000`.

Each browser signs in with your owner password once (see [First run](/docs/getting-started/first-run)). **Settings → Security → Trusted LAN, no login** skips the password for every device on your network. It is off by default. Turning it on makes anyone on your Wi-Fi the owner. It never covers the machine AI Shuffle runs on: opening it there by the machine's LAN address or host name (instead of `localhost`), from inside a Docker container, or through rootless Podman's `pasta` networking still asks for the password. On Docker, agents can reach the worker through the host's published port like any device on your network, so keep it off when agents work on code or pages you do not trust.

## With Tailscale

1. Install Tailscale on the machine running AI Shuffle and on your phone or laptop.
2. Set AI Shuffle to listen on the machine's Tailscale address (`100.x.y.z`).
3. Open `http://<tailscale address>:8000` from any of your devices.

Nothing passes through HobbyCoders.

## Remote access through your HobbyCoders account

This is the easiest way to use AI Shuffle from the Android app, from any network, without a VPN.

### Set it up

1. On the worker, open **Settings → Devices** and sign in to (or create) your free HobbyCoders account.
2. Install the [Android app](https://play.google.com/store/apps/details?id=com.hobbycoders.aishuffle) and sign in with the same account.
3. The app opens on your chats. With more than one worker, tap the worker's name under the headline to switch.

Your account sign-in gives your phone access to your linked workers, so keep your HobbyCoders account secure. Each phone or browser shows up under **Settings → Devices**, where you can remove it at any time.

### Use a browser away from home

You cannot sign in as the owner in a browser at the remote access address: the owner password works only on your own network, and there is no HobbyCoders account sign-in for browsers. You can connect a browser with a pairing code instead:

1. In a browser already signed in as the owner, open **Settings → Devices → Add device** and set **Kind** to **Phone or browser**. The code works once and expires after five minutes.
2. In the other browser, open your worker's remote access address, shown under **Settings → Devices → Shuffle account**, and choose **Connect with a code**. Enter the code.

That browser is not the owner. It can start chats and carry on with the ones it started. It sees the titles of your other chats but cannot open them, the Vault or owner settings, and nothing you approve later changes that. To sign in as the owner in a browser away from home, use Tailscale.

### What passes through HobbyCoders

- Your worker gets its own address, such as `shuffle-<id>.hobbycoders.com`. Nothing is opened on your router.
- Traffic between your phone and your worker travels through Cloudflare's network, encrypted in transit. Cloudflare handles it to deliver it, as for any website behind Cloudflare. Sync between your workers is also encrypted end to end.
- HobbyCoders keeps your account, worker and device records. It does not store your chats or record what you send.
- **Your prompts never go to HobbyCoders.** Agents talk to your AI provider directly from the worker.

The [privacy policy](https://hobbycoders.com/privacy#remote-access) has the details.

### Turn it off

Disconnect the worker from your account in **Settings → Devices**, and remove any phone or browser you no longer use. Deleting your HobbyCoders account also removes remote access for all your workers.

## Android Needs you notifications

Phone notifications need a HobbyCoders account sign-in. Sign in and link each worker in **Settings → Devices → Shuffle account**. Workers that are not linked get no phone push; local use and the in-app bell are unaffected. Notifications go through the HobbyCoders account-hub relay using the worker’s account link. No Firebase sender key is stored on your workers.

Use the Firebase-configured Android build and pair it with each linked worker you use. Android asks for system notification permission once at app start; there is no extra explanation dialog. Removing a paired phone revokes its registration; rotating its token updates the registration automatically.

The **Needs you** channel alerts only when a chat goes from no pending needs to at least one question, permission/approval card, Vault request/approval or trailing prose question, or when an agent explicitly asks for you with `NotifyDevices`. More pending items update the same notification silently. Answering, dismissing, expiry or settling clears it once nothing needs you. Completions, parking, progress, errors, watches and update notices never produce phone alerts; the in-app bell still works as before.

Your always-on agent's own conversation follows a narrower rule, because its duties write there whether or not they need you. It alerts, and its row in the sidebar says **Needs you**, only for:

- a question, permission or Vault card;
- an action waiting for your decision, or one it could not confirm. Deciding it is enough; you do not have to reply;
- a post that says the duty or task cannot go on until you answer, such as one asking which model to use. Your next message clears it;
- its own `NotifyDevices` request, when it needs something from you. Your next message clears it.

Everything else there is information: reports from duties, the morning brief, a finished task, a run that failed, and a message that only ends in a question. It is in the conversation when you open it. In quiet hours an alert waits until they end, and one morning gives at most one alert for everything that was held.

Lock-screen text is fixed: “AI Shuffle” and “A chat needs you”. Chat titles, questions, tool input and Vault details are never sent. The HobbyCoders relay and Google receive the phone registration token and worker/chat identifiers needed for delivery and tap routing. Tap opens that worker and chat. “Sent” means the relay accepted the message, not that Android displayed it or that you saw it. Delivery can be delayed or unavailable (for example after force-stopping the app); opening the app silently refreshes current state. When nothing is accepted, `NotifyDevices` reports a short reason, such as no eligible phone, a relay error code and HTTP status, or how long to wait before retrying. Relay failures also produce a warning in the worker log, limited to once per outcome every five minutes and without phone tokens or chat content.

## Vault details

When an agent asks for a folder, a machine or a web service, a Vault card appears above the message box and you enter the sign-in there: a password or private key for a machine, an API token or a username and password for a service. The agent never sees the password, key or token. A username is not hidden the same way: a web service can show it to the agent by repeating it in a response. The **Vault** button next to the message box shows what the chat can reach right now, and **Settings › Vault** is where you add, change and remove saved sign-ins. For your safety, the card and that Settings page only work on:

- the AI Shuffle desktop app window;
- the Android app, signed in to the same HobbyCoders account as the worker;
- a browser on the same computer, at `localhost`, when the worker runs without Docker and without the desktop app.

Anywhere else the Vault stays closed. A browser on your home network or Tailscale over `http://` shows "The Vault is not available on this connection", even when it is signed in as the owner. A phone or browser connected with a pairing code cannot open it either.

**With a Docker worker and no Android phone,** use the desktop app on another computer:

1. Install the desktop app (see [Installation](/docs/getting-started/installation)) and connect it to the same [worker network](/docs/features/worker-network) as the Docker worker: sign both in to the same HobbyCoders account, or join with an invite.
2. Add your sign-ins in the desktop app under **Settings › Vault**. They sync to the Docker worker.
3. When an agent on the Docker worker asks for access, open that chat in the desktop app and answer the card there. Choose a saved sign-in, or enter a new one if both workers use the same HobbyCoders account.

Every request needs your answer, so the other computer must be on when you answer it. There is no way yet to use the Vault with only a Docker worker and a browser.

## What not to do

- Do not forward port 8000 from your router, or put AI Shuffle behind a public reverse proxy. It controls agents that can run commands on your machine.
- Do not make AI Shuffle listen on `0.0.0.0`.
- Do not share your owner password, pairing codes or sign-in codes.
