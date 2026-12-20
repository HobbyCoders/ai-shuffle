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
import { PROJECT, composer, countUserRows, expect, gotoApp, openNewChat, pickAccess, typeAndSend, uniq, waitTurnSettled } from './lib/app.mjs';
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

const controlButton = page => page.getByRole('button', { name: 'Control computer', exact: true });
const controlUnavailable = {
	name: 'computer-control-not-local-windows',
	viewports: ['desktop', 'phone'],
	throttles: ['fast'],
	async setup({ page, status }) {
		await page.context().route('**/api/v1/voice/computer-control', route =>
			route.fulfill({ json: { local_windows: false, available: false, reason: 'Requires a local Windows PC.' } }));
		await gotoApp(page, status);
		await page.getByRole('button', { name: /^Talk to |^Start a call in a new conversation/ }).waitFor();
	},
	async act({ page, mark }) {
		await mark('only Talk on a non-local or non-Windows worker');
		expect(await controlButton(page).count() === 0, 'do not advertise PC control outside local Windows');
		await typeAndSend(page, 'Start a conversation');
		await waitTurnSettled(page, { messagesAtLeast: 2 });
		await callButton(page).first().waitFor();
		expect(await controlButton(page).count() === 0, 'still hidden on an existing chat');
	}
};

const controlVoiceOff = {
	name: 'computer-control-voice-off',
	viewports: ['desktop', 'phone'],
	throttles: ['fast'],
	async setup({ page, status }) {
		await page.context().route('**/api/v1/voice/computer-control', route =>
			route.fulfill({ json: { local_windows: true, available: false, reason: 'Voice disabled' } }));
		await page.context().route('**/api/v1/settings/voice', async route => {
			const response = await route.fetch();
			await route.fulfill({ response, json: { ...await response.json(), voice_mode_enabled: false } });
		});
		await gotoApp(page, status);
		await page.getByRole('region', { name: 'New chat' }).waitFor();
	},
	async act({ page, mark }) {
		await mark('explain why control cannot start without voice');
		const button = controlButton(page);
		await button.waitFor();
		expect(await button.isVisible() && await button.isDisabled(), 'control remains visible with voice off');
		await button.press('Enter');
		await page.getByRole('status').filter({ hasText: 'Turn on Voice calls' }).first().waitFor();
		expect(await page.getByRole('region', { name: 'New chat' }).isVisible(), 'no chat was created');
		await typeAndSend(page, 'Start a conversation');
		await waitTurnSettled(page, { messagesAtLeast: 2 });
		await button.waitFor();
		expect(await button.isDisabled() && (await button.getAttribute('title')).includes('Settings > Voice'), 'existing local chats explain how to enable calls too');
	}
};

// Linux has no local Windows desktop. Stand in for the capability and audio
// socket; use real session creation, attach, dock, and hangup. Substitute the
// direct model in the second attach reply to exercise both streamed routes.
const computerControl = {
	name: 'computer-control',
	viewports: ['desktop', 'phone'],
	throttles: ['fast'],
	async setup(ctx) {
		const { page } = ctx;
		ctx.sockets = [];
		ctx.sound = [];
		// notify() writes history (not a permanently mounted toast).
		ctx.notices = new Set();
		page.context().on('request', req => {
			if (req.method() !== 'POST' || !req.url().endsWith('/notifications')) return;
			const { id, message } = req.postDataJSON();
			if (message === 'AI Shuffle is controlling your screen') ctx.notices.add(id);
		});
		ctx.control = { available: true, enabled: true, active: false };
		await page.context().route('**/api/v1/computer-use/status', route => route.fulfill({ json: ctx.control }));
		ctx.capability = { local_windows: true, available: false, reason: 'Turn on Computer use in Settings first.' };
		ctx.attachments = [];
		ctx.corrections = [];
		ctx.firstCorrection = new Promise(resolve => { ctx.corrected = resolve; });
		// The preview cookie cannot save execution settings; answer that one save.
		await page.context().route('**/api/v1/voice/sessions/*/context', route => route.request().method() === 'PATCH'
			? route.fulfill({ json: route.request().postDataJSON() }) : route.continue());
		ctx.firstMicFrame = new Promise(resolve => { ctx.heard = resolve; });
		await page.context().route('**/api/v1/voice/sessions/*/attach', async route => {
			ctx.attachments.push(route.request().postDataJSON());
			if (ctx.attachments.length === 1) return route.continue();
			const response = await route.fetch();
			await route.fulfill({ response, json: { ...await response.json(), model: 'gpt-6.3-astra' } });
		});
		// The built app's service worker forwards API requests outside the page.
		await page.context().route('**/api/v1/voice/computer-control', route => route.fulfill({ json: ctx.capability }));
		await page.routeWebSocket(/\/api\/v1\/voice\/sessions\/[^/]+\/audio/, socket => {
			ctx.sockets.push(socket);
			socket.onMessage(data => {
				if (typeof data !== 'string' && data.length) ctx.heard();
				if (typeof data === 'string') {
					const frame = JSON.parse(data);
					if (frame.type === 'pc_audio') ctx.sound.push(frame.enabled);
					if (frame.type !== 'input_text') return;
					ctx.corrections.push(frame);
					ctx.corrected();
					socket.send(JSON.stringify({ type: 'text.accepted', id: frame.id }));
				}
			});
			socket.send(JSON.stringify({ type: 'ready' }));
		});
		// A restored Runs on pick may name this very worker instead of null.
		// Exercise both forms without picking a project, agent, or sending first.
		if (ctx.variant.viewport === 'desktop') {
			const response = await page.request.get(new URL('/api/v1/cluster/installs', ctx.status.urls.ui).href);
			const self = (await response.json()).installs.find(worker => worker.is_self);
			expect(self, 'the dev worker identifies itself');
			await page.addInitScript(pick => localStorage.setItem('aihub_workerSelection', JSON.stringify(pick)),
				{ id: self.id, name: self.device_name });
		}
		await gotoApp(page, ctx.status);
		await page.getByRole('region', { name: 'New chat' }).waitFor();
		await page.getByRole('button', { name: /^Talk to |^Start a call in a new conversation/ }).waitFor();
	},
	async act(ctx) {
		const { page, mark, sockets } = ctx;
		const hangup = () => page.waitForResponse(response => response.url().endsWith('/hangup') && response.ok());
		const action = controlButton(page);
		await action.waitFor();
		expect(await action.isVisible(), 'Control computer is visible on the untouched start page');
		const dock = page.getByTestId('voice-call-dock');
		const live = dock.getByRole('status').filter({ hasText: /PC control ·\s*(Listening|Speaking|Hearing)/ });
		const end = dock.getByRole('button', { name: 'End call and stop PC control' });
		await mark('unavailable control never opens a voice socket');
		await action.click();
		await page.getByText('Turn on Computer use in Settings first.').first().waitFor();
		Object.assign(ctx.capability, { available: true, reason: '' });
		expect(sockets.length === 0 && await page.getByRole('region', { name: 'New chat' }).isVisible(), 'unsupported mode starts neither a call nor a chat');
		await mark('explicit control on a fresh composer');
		const [creation] = await Promise.all([
			page.waitForRequest(req => req.url().endsWith('/api/v1/sessions') && req.method() === 'POST'),
			action.click()
		]);
		const body = creation.postDataJSON();
		expect(body.mode === 'chat' && !body.project_id && !body.project_v2_id, 'default no-project creation');
		expect(!!body.target_instance_id === (ctx.variant.viewport === 'desktop'), 'restored self pick and implicit local are both exercised');
		await live.waitFor();
		expect(await end.isVisible(), 'End is visible while PC control is live');
		const sound = page.getByRole('button', { name: 'Share PC sound with Astra' });
		expect(!await sound.count(), 'no PC sound on delegated calls');
		await Promise.race([
			ctx.firstMicFrame,
			page.waitForTimeout(5000).then(() => { throw new Error('No microphone audio reached the control socket'); })
		]);
		await mark('end PC control and return to the empty composer');
		await Promise.all([hangup(), end.click()]);
		await callButton(page).first().waitFor();
		await mark('start control explicitly on that same existing chat');
		await action.click();
		await live.waitFor();
		await live.filter({ hasText: /Astra sees screen snapshots.*Replies appear as text in chat/ }).waitFor();
		expect(ctx.attachments.length === 2 && ctx.attachments.every(body => body.computer_control === true), 'both calls opt in at attach');
		expect(sockets.length === 2 && sockets.every(socket => new URL(socket.url()).searchParams.get('computer_control') === '1'), 'both calls explicitly request control');
		expect(sockets[0].url() === sockets[1].url(), 'both calls use the same conversation');
		await mark('the call already has End, so no second banner or action toast');
		Object.assign(ctx.control, { active: true, voice_control: true });
		const banner = page.getByTestId('computer-use-banner');
		const toast = page.getByText(/AI Shuffle is controlling your screen/);
		const poll = () => page.waitForResponse(r => r.url().endsWith('/computer-use/status'));
		await poll();
		await poll();
		expect(!await banner.count() && !await toast.count() && !ctx.notices.size, 'the PC call has its own controls');
		await mark('PC sound is opt-in and follows the server, independently of the mic');
		const pressed = () => sound.getAttribute('aria-pressed');
		const ack = enabled => sockets[1].send(JSON.stringify({ type: 'pc_audio', enabled }));
		const ready = sound.and(page.locator('[aria-busy="false"]'));
		expect(!ctx.sound.length && await pressed() === 'false', 'PC sound starts off');
		await sound.click();
		await sound.and(page.locator('[aria-busy="true"]')).waitFor();
		expect(await sound.isDisabled() && await pressed() === 'false', 'not on before acknowledgement');
		ack(false);
		await ready.waitFor();
		expect(await pressed() === 'false', 'capture failure leaves sound off');
		await dock.getByText('Couldn’t share PC sound. Try again.').waitFor();
		await sound.click();
		ack(true);
		await ready.waitFor();
		await dock.getByRole('button', { name: 'Mute mic' }).click();
		expect(await pressed() === 'true', 'muting the mic does not mute PC sound');
		await dock.getByText('Astra hears PC sound even if you mute your mic.').waitFor();
		await sound.click();
		ack(false);
		await ready.waitFor();
		expect(await pressed() === 'false' && ctx.sound.join() === 'true,true,false', 'one request per click');
		await sound.click();
		ack(true);
		await ready.waitFor();
		await mark('other control activity retains Stop and its notification');
		ctx.control.voice_control = false;
		await banner.waitFor();
		await poll();
		expect(ctx.notices.size === 1, 'normal control notifies once');
		ctx.control.voice_control = true;
		await banner.waitFor({ state: 'detached' });
		await mark('type a correction into the direct call');
		const correction = 'Use the second tab instead';
		await typeAndSend(page, correction);
		await Promise.race([
			ctx.firstCorrection,
			page.waitForTimeout(5000).then(() => { throw new Error('No correction reached the control socket'); })
		]);
		await composer(page).filter({ hasText: correction }).waitFor({ state: 'hidden', timeout: 5000 });
		expect(ctx.corrections.length === 1 && ctx.corrections[0].text === correction, 'one correction reached Astra on the audio socket');
		await mark('keep the draft when a correction includes an attachment');
		const box = composer(page);
		await page.locator('input[type="file"]').setInputFiles({ name: 'note.txt', mimeType: 'text/plain', buffer: Buffer.from('test') });
		const chip = box.locator('[data-file-chip]').first();
		await chip.waitFor();
		await box.focus();
		await page.keyboard.press('ControlOrMeta+End');
		await box.pressSequentially(' Keep this draft');
		await page.getByRole('button', { name: 'Send', exact: true }).click();
		await page.getByText(/Remove attachments to send a correction/).first().waitFor({ timeout: 5000 });
		await box.filter({ hasText: 'Keep this draft' }).waitFor({ timeout: 5000 });
		expect(await chip.isVisible() && ctx.corrections.length === 1, 'the attachment stays in the composer and no partial correction goes out');
		const bar = page.getByTestId('active-voice-call-bar');
		if (ctx.variant.viewport === 'desktop') {
			await mark('control stays visible and can be ended from another chat');
			await page.getByRole('navigation', { name: 'Workspace' }).getByRole('button', { name: 'New chat', exact: true }).click();
			await bar.getByText('PC control · live', { exact: true }).waitFor();
			expect(await bar.getByRole('button', { name: 'End call and stop PC control' }).isVisible(), 'End remains visible away from the call');
		}
		expect(await pressed() === 'true', 'the visible controls retain the PC sound state');
		ack(false);
		await sound.and(page.locator('[aria-pressed="false"]')).waitFor();
		if (ctx.variant.viewport === 'phone') await dock.getByText('PC sound sharing stopped.').waitFor();
		await mark('losing audio ends the call, without reconnecting');
		await Promise.all([hangup(), sockets[1].close({ code: 4100 })]);
		await dock.waitFor({ state: 'detached' });
		await bar.waitFor({ state: 'detached' });
		await action.waitFor();
		expect(sockets.length === 2, 'no new socket opened');
		await banner.getByRole('button', { name: 'Stop computer use' }).waitFor();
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
	cases: [startEnd, relay, attachmentDuringCall, computerControl, controlVoiceOff, controlUnavailable],
	allow: [...DEV_INSTANCE_NOISE]
});
