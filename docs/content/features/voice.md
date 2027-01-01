<!--
title: Voice Mode
description: Talk to your agents in a voice call and hand them work out loud
order: 10
-->

# Voice Mode

Voice mode adds a spoken conversation to a chat. You talk, the assistant answers out loud, and anything that needs real work is handed to the chat's agent while you keep talking.

## Control your Windows PC

Turn on **Computer use** in **Settings → Security** on your Windows PC. Ask the agent in a new or existing chat, for example “Open Paint and draw a blue circle.” To ask out loud, start a normal **Talk** call first. Text doesn't require Voice calls or a microphone. Starting a call by itself doesn't share your desktop.

When the agent requests live control, approve it on the PC or answer the question in your local call. This lets the agent see recent screen images and use the mouse and keyboard across apps for the task. The indicator at the top of your main screen shows progress. Choose **Stop computer use** at any time to take back control without hanging up. When the indicator shows **Esc**, you can also press it throughout live control. In ordinary Windows background chats, Esc only stops the agent while it borrows your mouse or keyboard. Otherwise Esc goes to your app without stopping the chat. Finishing the task or ending the attached call releases control.

Live control requires a local owner chat with the native desktop tools. Other supported configurations keep their usual computer-use permissions. Your voice call keeps its configured voice engine. On supported streamed calls with GPT 6.3 Astra selected through a ChatGPT subscription, **PC sound** in the computer-use banner lets you share app audio separately from the microphone. It starts off for each task. Muting the microphone doesn't mute PC sound.

AI Shuffle keeps up to five seconds of recent screen changes in memory. The chat model sees selected frames, not a continuous video stream, and may miss brief changes.

## Set up

1. **Add an API key** under **Settings → Providers**: OpenAI for GPT Live, or xAI for Grok Voice. To use a ChatGPT subscription instead, connect your ChatGPT login under **Settings → Providers** and choose **GPT-Live-1.1 · ChatGPT subscription** as the voice engine in **Settings → Voice** (`voice_model: "gpt-live-1-codex"` in the API). It uses your ChatGPT subscription login; it doesn't fall back to an API key. It stays off until you select it and offers 25 voices (Cove by default). Long-running provider sessions can be renewed, but a failed call start is not retried automatically. **GPT-Live-1.2 · ChatGPT subscription** (`gpt-live-1.2-codex`) runs GPT-Live-1.2 on the same login with the same voices; a 1.2 choice is never switched to 1.1. When your OpenAI API key can use GPT-Live-1.1 or GPT-Live-1.2, each also appears in the engine list (**GPT-Live-1.1**, **GPT-Live-1.2**), checked separately for that key. See the [Voice API](/docs/api-reference/voice). To use a SuperGrok subscription instead of an xAI API key, connect your SuperGrok login under **Settings → Providers** and choose **Grok voice (SuperGrok subscription)**; it never falls back to an xAI API key.
2. **Turn on Voice calls** under **Settings → Voice**. Choose an engine and a voice. Press **Play** next to the voice to hear a short greeting without opening your microphone or starting a chat. Press **Stop** to cancel. Set **Max call length** (0 means no limit: the call lasts as long as you stay connected), and change the **Call prompts** if you like. Both Grok engines default to **Eve**, use server voice activity detection, and delegate work to the same chat agent. Calls keep the engine, provider, voice and prompts they started with.
3. In the voice chat's composer, **choose the model** that does the work, with its effort and permission mode.

GPT Live includes the nine additional API voices Nuri, Juni, Flitz, Brise, Sillage, Nira, Harema, Shida and Noeul (documentation checked 2026-10-18). GPT-Live-1.2 on an API key adds ten more voices: Tanyang, Bailin, Senda, Lino, Yaz, Orkun, Sandeul, Aabha, Yomna and Nader (OpenAI API changelog, 2026-12-18). No undocumented model ID is offered. Prompt-to-voice/custom voice creation is not implemented here.

The **Dictation** settings on the same page, including the **Voice input hotkey**, are for speaking into the message box. They do not affect calls.

While you dictate, dots in your theme's accent colour along the bottom of the message box rise with your voice. Press the check mark to finish, or **Escape** to discard. The dots sweep from side to side while your words are transcribed. If you open another chat while you dictate, the words still go to the chat you started in, and the [voice island](#the-voice-island) shows how it is going.

## Start a call

In any chat, press the round **Talk** button (a waveform) to the right of the message box. Talk shows while the message box is empty; once you type or attach something it turns into **Send**, and clearing the box brings Talk back. In a new chat it reads **Talk to** the agent's name and creates the chat first.

You can also choose **Voice** in the session mode switcher, then **Start a voice call**. To call again on an existing voice chat, use **Start a call on this voice session** in the composer. When you start a call, the voice picks up first with a short hello, using your first name when the app knows it (never a username). On a chat that already has history it welcomes you back instead, and it never greets again after a reconnect. Each new call uses your current voice settings, so changing the engine or voice in Settings applies to the next call in any chat. A call that is already running keeps its engine and voice until you hang up.

During a call, a card above the message box shows whether it is connected and who is speaking, how long the call has run, and buttons to:

- end the call;
- mute your microphone;
- mute the assistant.

The dots along the bottom of the card rise when the call hears you or the assistant speaks, sweep from side to side while the chat is working, and lie flat and grey while your microphone is muted.

You can still type messages and attach files during a call. They go to the same chat.

If you open another chat or page during a call, the [voice island](#the-voice-island) keeps the controls in reach.

In the Android app, a call keeps running when you lock the phone or switch to another app. While it runs, an ongoing **Voice call** notification shows the chat's name and how long the call has run, with **Mute** (or **Unmute**) and **Hang up** buttons; tap it to return to the call. Hanging up from the notification ends the call the same way the in-app button does. The lock screen shows the controls but not the chat's name. The first time a call starts, Android 13 and later ask whether the app may show notifications. If you say no, the call still keeps running in the background, but without the notification or its buttons, and the call screen says so. Turn notifications on again in Android's settings for AI Shuffle. This needs an app version with call notifications; an older app ends the call when the phone locks.

**Voice volume** under **Settings → Voice** sets how loud the assistant plays on this device, up to 300% for quiet speakers. Changes apply to a call in progress.

Hanging up ends the audio. Work already handed to the chat keeps running. Stop it separately if you want to cancel it.

### The voice island

While you dictate or talk and look at another chat or page, a small pill sits at the top. It shows one word, such as **Listening**, **Talking**, **Muted**, **No mic** or **Failed**, with the time. Dictation you start with the hotkey uses it too.

Tap the pill to open it. Tap it again, tap outside it or press **Escape** to close it. Nothing stops when it closes.

- **Dictation** shows your words, the check mark to finish, **Open chat** and **Discard**. With the island closed, **Escape** discards the dictation. An error opens the island by itself.
- **Hotkey dictation** you start in a chat never goes into another chat. If you have left that chat, or there is no text field and the browser refuses the clipboard, the island keeps your words until you press **Copy** or **Discard**. It also keeps a follow-up you dictate into a new chat if you leave before that chat has been created.
- **A call** shows mute, end call, **Open chat** and **Speaker**. In the desktop app, **Pop out** moves the controls into a small window that stays on top of other apps, and **Bring call controls back** returns them.
- **Both at once** share one island. The pill shows the dictation with a small phone beside it, and the open island shows the call underneath.

Drag the island anywhere in the window, or focus it and use the arrow keys. It stays where you put it on that device. **Put back** in the open island, or the **Home** key, returns it to the top.

## Share a camera or screen while you talk

Choose **GPT-Live-1.2** with an **OpenAI API key** in **Settings → Voice**, then start a new call. In a supported browser, choose **Camera** or **Share screen** in the call dock. Allow camera access or choose the screen, window or tab to share. The preview shows what you’re sharing. You can talk and interrupt as usual, or switch sources without starting a new call.

Sharing starts off. It sends video to GPT-Live, not system sound, and doesn’t give the assistant control of your computer. Muting your microphone **doesn’t stop video**. Press **Stop** in the call dock, or on the voice island on another page, to stop sharing and keep talking. The island shows **Stop** even while it is closed. Hanging up or reconnecting stops sharing too. You have to start it again yourself. Stopping prevents new frames from being sent; it doesn’t erase what was already shared.

The desktop app supports **Camera** and asks for permission each time. To share a screen, use a supported web browser. The native phone apps don’t offer video.

Video needs a secure connection, a supported device and the worker’s WebRTC voice components. If video isn’t available, you can still talk. **GPT-Live-1.2 · ChatGPT subscription** is voice-only here and never switches to a paid API key.

## Handing work to the chat

Ask for something in plain words, for example "fix the failing test" or "summarize today's emails". The request goes to the voice chat itself, with its model, agent, tools and approval rules.

- The voice talks as the one doing the work ("I'm running the tests"), not about a separate agent, and only claims what the chat has confirmed. It does not make up status, plans or confirmations such as "it's fixed": until the chat answers, it says it's still checking.
- Results, failures and approval requests are spoken. On a call the chat leads with the answer in one or two short sentences, unless you ask for detail. You hear important caveats and any decision you need to make. Supporting details stay in the chat. You hear the result once, in the voice's own words, even after it has already said "on it". Then it stops so you can react; ask about the answer and the voice replies from it without starting new work. Code, tables, logs and links stay in the chat.
- When the chat stops to wait on something, such as a review, CI or a background job, you hear what it has done so far and what it is waiting on. When it finishes, you hear only what is new. A background job that finishes while the chat waits on it is told through the chat's reply about it, not read out raw.
- Routine steps are not announced. When work runs longer, the voice says one short line about what it is doing, no sooner than about 8 seconds in and no more than every 25 seconds or so, only at a pause and never after the answer. Say "just tell me when it's done" or "fewer updates" to keep it quiet for the rest of the call, or "keep me posted" to hear them again. Ask "how is it going?" whenever you want an update.
- Edited **Call prompts** replace the defaults for those engines. Calls on a chat also include the start of the chat agent's own instructions, for its persona and tone.
- What you and the assistant say is saved in the chat as text.

## Calling a chat while it works

You can call any of your chats at any time, even while its agent is busy. A call never starts by itself: nothing listens until you press the call button.

- **Ask for status**, such as "what are you working on?" or "is it done yet?". It answers from the app's task list.
- **Say "stop"** to end the work right away, as the chat's Stop button does: the running reply, its background jobs and any queued messages. "Cancel that" and "stop what you're doing" work too. If you say more, such as "stop the dev server" or "stop, and fix the tests first", it goes to the agent as a request instead. This works in English; in another language, "stop" also goes to the agent as a request. While an approval question is waiting, "stop" declines that approval.
- **Finished jobs** are mentioned at the next pause.
- **Approvals:** when work needs your permission, the agent asks one plain question, and you answer it out loud. Only a clear yes approves and a clear no declines. An unclear spoken answer is asked once more, then declined. A typed message never answers, even "yes": it goes to the agent as an ordinary message and the request stays open. A request still open when the call ends is waiting on the regular permission prompt in the chat.
- **Secrets stay on screen.** Vault requests are answered on screen, and the agent tells you when that is needed.
- **Same tools as typing.** What you ask for by voice runs with the tools a message you typed from the same login would get. On your own chat without a project, a call you started signed in gets the full code tools. A call from an API key keeps that key's restricted tools.

## Calling a chat another worker runs

You can call a chat that runs on another of your workers, or pick another worker in a new chat (tap the worker's name under your words) and press **Talk**. The call runs on the worker you are connected to, with that worker's voice settings and voice login. What you ask for goes to the chat on the worker that runs it, as a typed message would, and that worker records it. Replies, finished jobs and approval questions reach the call as that worker's chat updates arrive.

- The spoken back-and-forth is not saved in that chat. Only your requests and the agent's replies are.
- Spoken yes and no answers are sent to the worker that runs the chat.
- If that worker is offline, the call button says so and no call starts.
- Your requests run there with the same tools as a message you typed from the same login.

## Background noise

If breathing or room noise keeps starting a turn, raise the microphone threshold in the voice options. If a quiet microphone gets cut off, lower it.

## Dropped connections

For GPT Live and both Grok engines, if the connection drops, for example when your phone moves from Wi-Fi to mobile data, the call shows **reconnecting** and picks up where it left off. Anything said while it shows **reconnecting** is not heard. If it cannot reconnect, the call ends with a message, and you can start it again. ChatGPT voice restores an explicit session-expiry notice after at least a minute, or an unexplained provider end after at least 50 minutes. Other early closes and provider errors end the call without an automatic retry; a temporary WebRTC disconnect does not end the session. PersonaPlex calls end on a dropped connection; start the call again to rejoin.

## Long calls

Providers end their own voice sessions after a while (OpenAI and xAI after an hour). For OpenAI Realtime, GPT Live and both Grok engines the app opens a fresh provider session in the background before that, at a pause in the conversation, and carries the conversation over without greeting you again, so the call doesn't drop. Work updates that arrive during the swap are held and spoken afterwards; a "still working" line that could not be said is dropped rather than said late. ChatGPT voice also carries the conversation and held work updates into a fresh session without greeting you again. Its session limit is undocumented: it renews at a pause before a reported expiry, or proactively around 50 minutes into each provider session if no expiry is reported. The 50-minute schedule is an app policy, not a documented ChatGPT limit; restoring a provider-ended session is the backstop. Each new session reads your current ChatGPT login. Attempts to restore an expired session are bounded; a failed call start, early close or provider error is not retried automatically. PersonaPlex cannot replay conversation history and ends when the provider ends its session. Even with no length limit, a call ends when your device has sent nothing for two minutes (for example, the app was closed or the phone lost its network), so a forgotten call does not keep running. If the app is still open when it finds out, for example once a paused phone wakes up or its network comes back, a GPT Live or Grok call reconnects on its own and picks up where it left off. If it cannot, the call ends with a message and the phone's call notification goes away. In the Android app, a running call keeps the phone's processor and Wi-Fi awake and holds the audio like a phone call, so it keeps going with the screen locked, muted or not; this needs an app update that includes it.

## Costs

- Calls and samples use the subscription or API key shown under **Calls run on**. Replaying the same sample on this page doesn’t use the provider again. API keys stay on the server; the browser streams PCM audio through the app, not directly to xAI.
- Work handed to the chat is billed to that chat model's own provider.
- **Max call length** limits the length of a call, not its cost. Set it to 0 (**No limit**) to keep a call going for as long as you stay connected; it keeps billing until you hang up. Check your provider's usage page for real charges.

## Older voice chats

Voice chats created with earlier versions may still use the **OpenAI Realtime** or **PersonaPlex** engines, and keep them.

- **OpenAI Realtime** calls hand work to background agents instead of the chat. Each agent works on the model set in its **Models** section, or on your subagent default. To use another model in calls, or keep an agent out of them, change **Voice calls** there. The call dock shows an estimated cost.
- **PersonaPlex** calls use your fal.ai key. They are spoken conversation only, with no tools or hand-offs, and only the assistant's side is saved as text.

To control voice calls from your own code, see the [Voice API](/docs/api-reference/voice).
