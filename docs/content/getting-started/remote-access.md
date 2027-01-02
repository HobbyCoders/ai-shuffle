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
3. The phone waits for one approval on the worker, and can read and do nothing until then. Where you are already the owner, open **Settings → Devices**; the notification bell tells you too. Open the request, check that the phone shows the same code, and choose **Allow**. Choose **Deny** if you did not start it. An app that shows a device ID instead of a code needs an update to show one. If you cannot update it, compare every character with the **Device ID** in the request, and allow the phone only if it shows that ID for this same worker, right now.
4. Tap **Try again** on the phone, or open the app again. It opens on your chats. With more than one worker, open the menu and tap the worker's name at its top to switch.

You are already the owner in the desktop app, in a browser signed in with the owner password, and on any phone or browser you allowed before. A browser that **Trusted LAN** lets in without the password cannot approve (see below).

Each worker decides for itself, so a new phone needs one approval on each worker it opens. Phones that already used a worker before this was introduced stay connected. A phone counts as new again after you remove it, reinstall the app, or sign out in the app and in again. A request ends 15 minutes after the phone last asked; try again on the phone to send a new one. At most three phones and browsers can wait at a time. While three others wait, a phone cannot ask: allow or deny them, then try again on the phone.

If the request ends or changes while you look at it, **Allow** is refused and the page shows the current one. Compare the code again.

**Is the phone your only device?** Open the worker's home network address in the phone's browser (see [On your home network](#on-your-home-network)) and sign in with the owner password. Then allow the app there, under **Settings → Devices**. A Docker worker needs an owner password before it can allow a phone: the first browser that opens it on your home network asks you to create one.

With **Trusted LAN** on, that browser opens without asking for the password, so it cannot allow the phone yet. Open **Settings → Security** there and turn **Trusted LAN, no login** off. The sign-in page appears: enter the owner password, then allow the phone under **Settings → Devices**. You can turn Trusted LAN on again afterwards; this browser stays signed in. If the worker has no owner password yet, set one under **Settings → Security** instead. That signs the browser in too.

Allow only your own phones: an allowed phone is the owner, with the Vault and all settings. Each phone or browser shows up under **Settings → Devices**, where you can remove it at any time. Keep your HobbyCoders account secure as well.

### Use a browser away from home

Any browser can sign in as the owner at your worker's remote access address, including Safari on an iPhone. It takes your HobbyCoders account and one approval from a place where you are already the owner. The owner password does not work there. A Docker worker needs an owner password before any browser can sign in this way: set it on your home network, in the first-run wizard or under **Settings → Security**.

1. Open your worker's remote access address in the new browser. You find it under **Settings → Devices → Shuffle account**.
2. Choose **Sign in with HobbyCoders** and sign in with the account the worker is linked to. If the page does not continue by itself, copy the one-time code from the account page and choose **Paste a code instead**.
3. The browser now shows a short code and waits. It can read and do nothing yet.
4. Where you are already the owner (a browser on your home network, the desktop app, or a phone or browser you approved before), open **Settings → Devices**. The notification bell tells you too. Open the request, compare the code, and choose **Allow**. Choose **Deny** if you did not start it or the codes differ. A browser that **Trusted LAN** lets in without the password cannot approve.
5. The new browser signs in within a few seconds.

One network can have three unfinished sign-ins at a time; if you started several, finish one or wait up to 10 minutes. A request ends after 15 minutes. The browser stays signed in for up to 90 days. You can end its access at once, and signing in again then needs a new approval:

- in that browser, choose **Settings → Devices → Shuffle account → Sign out browser**;
- from any other device where you are the owner, open the browser under **Settings → Devices** and choose **Revoke**.

The plain **Sign out** on that page does something else: it disconnects the whole worker from your account, and remote access stops for all your phones and browsers.

An approved browser is the owner, with the Vault and all settings, so never approve one on a computer you share.

**No second browser at home?** Approve from the machine that runs the worker, or from any device on your home network or Tailscale, signed in with the owner password.

#### Connect a browser with a code instead

A pairing code gives a browser limited access, without an account:

1. In a browser already signed in as the owner, open **Settings → Devices → Add device** and set **Kind** to **Phone or browser**. The code works once and expires after five minutes.
2. In the other browser, open your worker's remote access address, shown under **Settings → Devices → Shuffle account**, and choose **connect with a code**. Enter the code.

That browser is not the owner. It can start chats and carry on with the ones it started. It sees the titles of your other chats but cannot open them, the Vault or owner settings, and nothing you approve later changes that. To make it the owner, end the pairing first: on a device where you are the owner, open that browser under **Settings → Devices** and choose **Revoke**. Then open the remote access address in it again and sign in with your HobbyCoders account as described above.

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
- any browser at your worker's remote access address, [signed in with that account and approved](#use-a-browser-away-from-home), Safari on an iPhone included;
- a browser on the same computer, at `localhost`, when the worker runs without Docker and without the desktop app;
- a browser signed in as the owner through a private HTTPS reverse proxy explicitly listed in `TRUSTED_PROXIES` (see [Behind a reverse proxy](/docs/getting-started/install-docker-compose#behind-a-reverse-proxy-optional)).

Anywhere else the Vault stays closed. A browser on your home network or Tailscale over `http://` shows "The Vault is not available on this connection", even when it is signed in as the owner. A phone or browser connected with a pairing code cannot open it either.

**With only a Docker worker,** unless you configured a trusted private HTTPS reverse proxy, open its remote access address in a browser, at home too, and sign in with your HobbyCoders account. Approve that browser from one signed in with the owner password. After that you can use **Settings › Vault** and answer Vault cards there. No other computer has to be on.

**Without a HobbyCoders account,** use the desktop app on another computer: install it (see [Installation](/docs/getting-started/installation)) and join it to the Docker worker's [worker network](/docs/features/worker-network) with an invite. Sign-ins you add there under **Settings › Vault** sync to the Docker worker. When an agent asks for access, open that chat in the desktop app and answer the card with a saved sign-in. That computer must be on when you answer.

## What not to do

- Do not forward port 8000 from your router, or put AI Shuffle behind a public reverse proxy. It controls agents that can run commands on your machine.
- Do not make AI Shuffle listen on `0.0.0.0`.
- Do not share your owner password, pairing codes or sign-in codes.
