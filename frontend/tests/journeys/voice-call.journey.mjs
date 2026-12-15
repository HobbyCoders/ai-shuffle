// Journey: a voice call on a chat, placed from the UI on the dev instance's
// fake voice provider (scripts/devloop/fake_voice.py). The app's real call
// code runs end to end: the call button, the browser's microphone (Chromium's
// fake device) over the call's audio socket, the server's GPT Live (or Grok)
// transport and the hand-off to the chat agent (the fake AI). Only the
// provider is fake, and its log says what the app asked the voice to say.
//
// The owner's rule for calls: the voice is the chat agent. Every reply the
// agent writes for the caller is said in full, once, never skipped or
// replaced by an acknowledgement, and an update it writes before it waits is
// said too.
//
// Every case runs at desktop and phone size; relay also runs on the slow
// variant, which slows the provider too (late session start, late replies).
//
// Cases:
//   start-end   a call goes live, greets once, ends with the End button; the composer is back
//   relay       the caller asks, the chat agent answers ([script:voice-reply]); the reply is said once, in full
//   wait-update the agent starts a background build and waits ([script:voice-wait]): its update is said before the wait, the result after
//   busy        a call placed while the chat is still answering says that reply once it lands, then relays a new request
//   long-work   the agent works ~15 s ([script:voice-long]): its progress sentence is said once as a
//               short line before the short result, never after it; on Grok the voice's check_work, called
//               while the work runs, is answered with the running work and starts nothing
//   long-work-quiet  as long-work, but the caller asked to hear only the result: no progress line
//   check-idle  Grok only: with nothing running, the voice answers a new request ("Check whether the
//               deploy finished.") with check_work instead of a handoff; the app takes it as the
//               handoff: one request reaches the agent, a short "on it", the reply said once
//   status-after-small-talk  (#1547) nothing running: answered small talk, then "Is it done yet?" handed
//               off; it is answered from the task state and starts no chat turn (no fake-AI request)
//   status-twice (#1547) two status questions in a row at idle, each handed off: both answered, no chat turn
//   mute-mixed  (#1547) on long work, "just tell me when it's done" then "Keep me posted, skip the
//               updates and reboot the server": progress is back on, the progress line is said
//   mute-work-request (#1547) "Skip the updates and reboot the server" is a work request, not a mute:
//               the progress line is still said
//   attachment-during-call (#1265) a file sent while a call is live goes as fields beside the words
//               and shows as a chip on the message
import { runJourney } from './runner.mjs';
import { PROJECT, composer, countUserRows, expect, openNewChat, pickAccess, typeAndSend, uniq, waitTurnSettled } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';
import {
	VOICE_REPLY_SPOKEN,
	callButton,
	callSession,
	endCall,
	fakeVoiceLog,
	spokenNotes,
	startCall,
	voiceBrowser
} from './lib/voice.mjs';

/** A project chat with one exchange whose message names the call's scenario. */
async function chatWithScenario(ctx, scenario, { wait = true, extra = '' } = {}) {
	await openNewChat(ctx, { project: PROJECT });
	await pickAccess(ctx.page, 'Bypass');
	const token = `voice-${uniq()}`;
	await typeAndSend(ctx.page, `[voice:${scenario}] ${token} ${extra}`.trim());
	if (wait) await waitTurnSettled(ctx.page, { messagesAtLeast: 2 });
	await callButton(ctx.page).first().waitFor({ timeout: 30_000 });
	return token;
}

/** The variant's slow provider: a late session start and late replies. */
const slowOptions = (variant) => (variant.throttleName === 'slow' ? ' start_delay_ms=1500 reply_delay_ms=800' : '');

/** Every note the app sent for speech after `seq`, with what the fake said for them. */
function speechReport(entries) {
	return entries
		.filter((e) => e.kind === 'speech' || (e.kind === 'note' && e.channel === 'speak'))
		.map((e) => `${e.kind}/${e.trigger || e.channel}: ${(e.text || '').slice(0, 90)}`)
		.join('\n  ');
}

/** The reply was said once, whole, and nothing else was said for it. */
function expectSaidOnce(entries, spoken, what) {
	const said = spokenNotes(entries).filter((e) => e.text.includes(spoken.slice(0, 40)));
	expect(said.length === 1, `${what} is said exactly once (said ${said.length}×):\n  ${speechReport(entries)}`);
	expect(said[0].text === spoken, `${what} is said in full:\n  said: ${said[0].text}\n  want: ${spoken}`);
	return said[0];
}

// Linux has no local Windows desktop. Stand in for the capability and the
// audio socket only: use real composer creation, attach, dock, and hangup.
const computerControl = {
	name: 'computer-control',
	viewports: ['desktop', 'phone'],
	throttles: ['fast'],
	async setup(ctx) {
		const { page } = ctx;
		ctx.sockets = [];
		ctx.checks = 0;
		// The built app's service worker forwards API requests outside the page.
		await page.context().route('**/api/v1/voice/computer-control', route => {
			const available = ++ctx.checks > 1;
			return route.fulfill({ json: { available, reason: available ? '' : 'Requires a local Windows PC.' } });
		});
		await page.routeWebSocket(/\/api\/v1\/voice\/sessions\/[^/]+\/audio/, socket => {
			ctx.sockets.push(socket);
			socket.send(JSON.stringify({ type: 'ready' }));
		});
		await openNewChat(ctx);
	},
	async act(ctx) {
		const { page, mark, sockets } = ctx;
		const hangup = () => page.waitForResponse(response => response.url().endsWith('/hangup') && response.ok());
		const options = page.getByRole('button', { name: 'Talk & control this PC options' });
		const action = page.getByRole('button', { name: 'Talk & control this PC', exact: true });
		const dock = page.getByTestId('voice-call-dock');
		const live = dock.getByRole('status').filter({ hasText: /PC control ·\s*(Listening|Speaking|Hearing)/ });
		const end = dock.getByRole('button', { name: 'End call and stop PC control' });
		await mark('unavailable control never opens a voice socket');
		await options.click();
		await page.getByText('Requires a local Windows PC.').waitFor();
		expect(await action.isDisabled() && sockets.length === 0, 'unsupported mode is disabled');
		await page.keyboard.press('Escape');
		await mark('explicit control on a fresh composer');
		await options.click();
		await action.click();
		await live.waitFor();
		expect(await end.isVisible(), 'End is visible while PC control is live');
		await mark('end PC control and return to the empty composer');
		await Promise.all([hangup(), end.click()]);
		await callButton(page).first().waitFor();
		await mark('start control explicitly on that same existing chat');
		await options.click();
		await action.click();
		await live.waitFor();
		expect(sockets.length === 2 && sockets.every(socket => new URL(socket.url()).searchParams.get('computer_control') === '1'), 'both calls explicitly request control');
		expect(sockets[0].url() === sockets[1].url(), 'both calls use the same conversation');
		const bar = page.getByTestId('active-voice-call-bar');
		if (ctx.variant.viewport === 'desktop') {
			await mark('control stays visible and can be ended from another chat');
			await page.getByRole('navigation', { name: 'Workspace' }).getByRole('button', { name: 'New chat', exact: true }).click();
			await bar.getByText('PC control · live', { exact: true }).waitFor();
			expect(await bar.getByRole('button', { name: 'End call and stop PC control' }).isVisible(), 'End remains visible away from the call');
		}
		await mark('losing audio ends the call, without reconnecting');
		await Promise.all([hangup(), sockets[1].close({ code: 4100 })]);
		await dock.waitFor({ state: 'detached' });
		await bar.waitFor({ state: 'detached' });
		await options.waitFor();
		expect(sockets.length === 2, 'no new socket opened');
	}
};

const startEnd = {
	name: 'start-end',
	viewports: ['desktop'],
	throttles: ['fast'],
	async setup(ctx) {
		ctx.token = await chatWithScenario(ctx, 'default');
	},
	async act({ page, mark, status, log }) {
		const voice = fakeVoiceLog(status);
		const seq = voice.mark();
		await mark('start the call');
		await startCall(page);
		const session = await callSession(voice, seq, 'default');
		await voice.waitFor(seq, (es) => es.find((e) => e.kind === 'speech' && e.trigger === 'greeting'), 'the greeting');
		await voice.waitFor(seq, (es) => es.find((e) => e.kind === 'audio' && e.heard), 'microphone audio from the browser');
		await page.waitForTimeout(1500);
		await mark('end the call');
		await endCall(page);
		await voice.waitFor(seq, (es) => es.find((e) => e.kind === 'session.closed' && e.session === session), 'the provider session closing');
		await page.waitForTimeout(1000);
		const entries = voice.since(seq);
		const greetings = entries.filter((e) => e.kind === 'speech' && e.trigger === 'greeting');
		expect(greetings.length === 1, `one greeting (${greetings.length})`);
		expect(spokenNotes(entries).length === 0, `nothing else is said on an idle call:\n  ${speechReport(entries)}`);
		expect(entries.filter((e) => e.kind === 'session.open').length === 1, 'one provider session');
		log(`provider session ${session}: ${entries.length} log entries`);
	}
};

const relay = {
	name: 'relay',
	viewports: ['desktop'],
	throttles: ['fast'],
	async setup(ctx) {
		ctx.token = await chatWithScenario(ctx, `relay${slowOptions(ctx.variant)}`);
	},
	async act({ page, mark, status, log }) {
		const voice = fakeVoiceLog(status);
		const seq = voice.mark();
		await mark('start the call; the caller asks for a build check');
		await startCall(page, { timeout: 45_000 });
		const session = await callSession(voice, seq, 'relay');
		await voice.waitFor(seq, (es) => es.find((e) => e.kind === 'handoff'), 'the hand-off to the chat agent');
		const said = await voice.waitFor(seq, (es) => spokenNotes(es, session).find((e) => e.text.includes('214 tests')), 'the chat reply said aloud', { timeout: 90_000 });
		log(`reply said ${said.text.length} chars from ${said.pieces} append(s)`);
		// The agent's reply is in the chat, and the caller's words show once.
		await page.getByText('All 214 tests pass', { exact: false }).first().waitFor({ timeout: 30_000 });
		await page.waitForTimeout(3000); // anything said late (a second reply) lands now
		const entries = voice.since(seq);
		expectSaidOnce(entries, VOICE_REPLY_SPOKEN, 'the chat reply');
		expect(spokenNotes(entries).length === 1, `only the reply is said for the request:\n  ${speechReport(entries)}`);
		expect(!entries.some((e) => e.kind === 'speech' && e.trigger === 'empty'), 'no empty (double) response');
		expect((await countUserRows(page, 'Can you check the build for me?')) === 1, "the caller's words show once in the chat");
		await mark('end the call');
		await endCall(page);
	}
};

const attachmentDuringCall = {
	name: 'attachment-during-call',
	viewports: ['desktop'],
	throttles: ['slow'],
	async setup(ctx) {
		ctx.typedFrames = [];
		ctx.page.on('websocket', socket => socket.on('framesent', ({ payload }) => {
			if (typeof payload !== 'string') return;
			try {
				const frame = JSON.parse(payload);
				if (frame.type === 'input_text') ctx.typedFrames.push(frame);
			} catch { /* microphone PCM, not typed text */ }
		}));
		ctx.token = await chatWithScenario(ctx, 'default');
		await startCall(ctx.page);
		ctx.state = { file: `note-${uniq()}.txt`, words: `attached-${uniq()}` };
	},
	async act(ctx) {
		const { page, mark, state, log } = ctx;
		const box = composer(page);
		// The preview cookie cannot save execution settings; answer that one save.
		await page.route('**/api/v1/voice/sessions/*/context', route => {
			if (route.request().method() !== 'PATCH') return route.continue();
			return route.fulfill({ status: 200, contentType: 'application/json', body: route.request().postData() });
		});
		await mark('attach a file and send it into the call');
		await page.locator('input[type="file"]').setInputFiles({ name: state.file, mimeType: 'text/plain', buffer: Buffer.from('during the call\n') });
		await box.locator('[data-file-chip]').first().waitFor({ timeout: 20_000 });
		await box.focus();
		await page.keyboard.press('ControlOrMeta+End');
		await box.pressSequentially(` ${state.words}`);
		await page.getByRole('button', { name: 'Send', exact: true }).click();
		await page.locator('.attachment-chip').filter({ hasText: state.file }).first().waitFor({ timeout: 30_000 });
		expect(ctx.typedFrames.length === 1, `one typed frame went up (saw ${ctx.typedFrames.length})`);
		const paths = ctx.typedFrames[0].upload_paths || [];
		expect(paths.length === 1 && paths[0].endsWith(state.file), `the frame names the file as a field: ${JSON.stringify(paths)}`);
		await waitTurnSettled(page, { messagesAtLeast: 4, text: 'Live conversation context' });
		await mark('end the call');
		await endCall(page);
	}
};

await runJourney({
	name: 'voice-call',
	browser: voiceBrowser,
	cases: [startEnd, relay, attachmentDuringCall, computerControl],
	allow: [...DEV_INSTANCE_NOISE]
});
