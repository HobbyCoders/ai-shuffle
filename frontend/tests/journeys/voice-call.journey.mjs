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
//   stop        the caller says "Stop." while the agent runs a 14-second command: the work ends at once
//               (not when the command does), one confirmation is said and no answer follows
//   attachment-during-call (#1265) a file sent while a call is live goes as fields beside the words
//               and shows as a chip on the message
import { runJourney } from './runner.mjs';
import { PROJECT, composer, countUserRows, expect, gotoApp, openNewChat, pickAccess, seededChatId, typeAndSend, uniq, waitTurnSettled } from './lib/app.mjs';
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
		await mark('typed desktop requests do not require a call');
		expect(!await controlButton(page).count(), 'no computer call on a fresh chat');
		await typeAndSend(page, 'Start a conversation');
		await waitTurnSettled(page, { messagesAtLeast: 2 });
		expect(!await controlButton(page).count(), 'no computer call on an existing chat');
	}
};

// The dev worker has no desktop. Exercise the regular call and the separate
// Stop action using controlled worker status, not a special audio transport.
const computerControl = {
	name: 'computer-control',
	viewports: ['desktop', 'phone'],
	throttles: ['fast'],
	async setup(ctx) {
		const { page } = ctx;
		ctx.control = { available: true, enabled: true, active: false };
		// act receives a shallow copy of ctx before the attach and control requests.
		ctx.desktop = { chatId: null, commands: [] };
		ctx.starts = [];
		page.on('request', r => {
			if (r.url().endsWith('/attach') && r.method() === 'POST') {
				ctx.starts.push(r.postDataJSON());
				ctx.desktop.chatId = decodeURIComponent(new URL(r.url()).pathname.split('/').at(-2));
			}
		});
		await page.context().route(url => url.pathname === '/api/v1/computer-use/status', route => {
			const selected = new URL(route.request().url()).searchParams.get('session_id');
			const active = ctx.control.active && (!selected || selected === ctx.desktop.chatId);
			return route.fulfill({ json: { ...ctx.control, active, host_session_id: !selected && active ? ctx.desktop.chatId : null } });
		});
		await page.context().route('**/api/v1/computer-use/control', route => {
			ctx.desktop.commands.push(route.request().postDataJSON());
			ctx.control.active = false;
			return route.fulfill({ json: { ok: true } });
		});
		await page.context().route('**/api/v1/voice/computer-control', route =>
			route.fulfill({ json: { local_windows: true, available: true } }));
		// Keep the ordinary call on the dev provider. Simulate only the Windows
		// recorder's optional audio offer and input acknowledgements.
		ctx.frames = [];
		ctx.correction = new Promise(resolve => { ctx.received = resolve; });
		let audio;
		ctx.offer = task => audio.send(JSON.stringify({ type: 'pc_audio_task', task }));
		await page.routeWebSocket(/\/api\/v1\/voice\/sessions\/[^/]+\/audio/, socket => {
			const server = socket.connectToServer();
			audio = socket;
			socket.onMessage(data => {
				const frame = typeof data === 'string' && JSON.parse(data);
				if (frame.type === 'pc_audio') {
					ctx.frames.push(frame);
					socket.send(data);
				} else {
					if (frame.type === 'input_text') { ctx.frames.push(frame); ctx.received(); }
					server.send(data);
				}
			});
		});
		await chatWithScenario(ctx, 'default');
	},
	async act(ctx) {
		const { page, mark, control, starts } = ctx;
		await mark('regular Talk starts without computer access');
		expect(!await controlButton(page).count(), 'no separate PC button even when available');
		await startCall(page);
		expect(starts.length === 1 && !starts[0]?.computer_control, 'no control on attach');
		const banner = page.getByTestId('computer-use-banner');
		expect(!await banner.count(), 'call alone does not start control');
		await mark('a desktop task starts later and can stop independently');
		Object.assign(control, { active: true, voice_control: true });
		await banner.waitFor();
		expect(await page.getByRole('button', { name: 'Stop computer use' }).count() === 1, 'exactly one computer use banner');
		const sound = banner.getByRole('button', { name: 'Share PC sound with Astra' });
		expect(!await sound.count(), 'no sound without task capability');
		ctx.offer('current-task');
		expect(await sound.getAttribute('aria-pressed') === 'false', 'sharing starts off');
		await sound.click();
		await banner.locator('button[aria-pressed="true"]').waitFor();
		expect(ctx.frames[0]?.task === 'current-task' && ctx.frames[0]?.enabled, 'opt-in names this task');
		const correction = 'Use the second tab instead';
		// The preview cookie cannot save a changed call context.
		await page.route('**/api/v1/voice/sessions/*/context', route => {
			if (route.request().method() !== 'PATCH') return route.continue();
			return route.fulfill({ status: 200, contentType: 'application/json', body: route.request().postData() });
		});
		await typeAndSend(page, correction);
		await Promise.race([
			ctx.correction,
			page.waitForTimeout(5000).then(() => { throw new Error('No correction on Talk socket'); })
		]);
		await composer(page).filter({ hasText: correction }).waitFor({ state: 'hidden', timeout: 5000 });
		expect(ctx.frames.filter(f => f.text === correction).length === 1, 'one correction on the Talk socket');
		ctx.offer(null);
		await sound.waitFor({ state: 'detached' });
		await banner.getByRole('button', { name: 'Stop computer use' }).click();
		await banner.waitFor({ state: 'detached' });
		const { chatId, commands } = ctx.desktop;
		expect(commands.length === 1, 'exactly one desktop command');
		expect(chatId && commands[0].command === 'stop' && commands[0].session_id === chatId, 'Stop targeted this chat');
		expect(!control.active, 'Stop released the desktop');
		await endCall(page);
	}
};

const pairedStop = {
	name: 'computer-stop-two-workers',
	viewports: ['desktop'], throttles: ['fast'],
	async setup(ctx) {
		const { page, status } = ctx;
		const id = seededChatId(status, 'no_project');
		const commands = ctx.commands = [];
		let paired = false;
		await page.context().route(url => url.pathname === '/api/v1/computer-use/status', route => {
			const session = new URL(route.request().url()).searchParams.get('session_id');
			const remote = session === id;
			if (remote) paired = true;
			const active = remote ? !commands.includes(id) : !session && paired && !commands.includes('host');
			return route.fulfill({ json: { available: true, enabled: true, active, remote, mode: 'working', host_session_id: session ? null : 'other' } });
		});
		await page.context().route('**/api/v1/computer-use/control', route => {
			const body = route.request().postDataJSON();
			commands.push(body.command === 'stop' ? body.session_id : body.command);
			return route.fulfill({ json: { ok: true } });
		});
		await page.context().route('**/api/v1/computer-use/stop', route => {
			commands.push('host');
			return route.fulfill({ json: { stopped: 1 } });
		});
		await gotoApp(page, status, `/?session=${id}`);
	},
	async act({ page, commands, status, mark }) {
		await mark('retry Stop on the chat computer without stopping this computer');
		const peer = page.getByLabel('Computer use controls', { exact: true }).getByRole('button', { name: /^Stop/ });
		const local = page.getByLabel('Computer use on this host').getByRole('button', { name: /^Stop/ });
		await local.waitFor();
		const box = await peer.boundingBox();
		const before = await local.boundingBox();
		expect(box.y < before.y, 'chat computer first');
		const tap = () => page.mouse.click(box.x + box.width / 2, box.y + box.height / 2);
		await tap();
		await peer.waitFor({ state: 'detached' });
		await page.waitForTimeout(90);
		await tap();
		expect((await local.boundingBox()).y === before.y, 'host Stop stays put');
		await page.setViewportSize({ ...page.viewportSize(), width: page.viewportSize().width + 200 });
		await page.waitForTimeout(1000);
		expect((await local.boundingBox()).x !== before.x, 'host Stop moved sideways');
		expect(commands.length === 1 && commands[0] === seededChatId(status, 'no_project'), 'only the chat stopped');
		await local.click();
		await local.waitFor({ state: 'detached' });
		expect(commands.length === 2 && commands[1] === 'host', 'first click stopped the host');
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

const spokenStop = {
	name: 'stop',
	viewports: ['desktop'],
	throttles: ['fast'],
	async setup(ctx) {
		ctx.token = await chatWithScenario(ctx, 'stop');
	},
	async act({ page, mark, status, log }) {
		const voice = fakeVoiceLog(status);
		const seq = voice.mark();
		await mark('start the call; the caller asks for long work, then says stop');
		await startCall(page, { timeout: 45_000 });
		const session = await callSession(voice, seq, 'stop');
		await voice.waitFor(seq, (es) => es.filter((e) => e.kind === 'handoff').length === 2, 'the stop handed off', { timeout: 45_000 });
		const handedOff = Date.now();
		const said = await voice.waitFor(seq, (es) => spokenNotes(es, session)[0], 'the stop confirmed aloud', { timeout: 30_000 });
		const took = Date.now() - handedOff;
		log(`confirmed ${took} ms after the handoff: ${said.text.slice(0, 80)}`);
		expect(said.text.includes('The caller asked to stop'), `the stop is what gets confirmed: ${said.text}`);
		// The command had about ten seconds left: a stop that waited for it comes later.
		expect(took < 6000, `the stop does not wait for the running command (${took} ms)`);
		await page.waitForTimeout(14_000); // the command's answer, or a second note, would land now
		const entries = voice.since(seq);
		expect(spokenNotes(entries).length === 1, `only the stop is confirmed, once:\n  ${speechReport(entries)}`);
		expect((await page.getByText('One test is flaky', { exact: false }).count()) === 0, 'the stopped work never answers');
		expect((await countUserRows(page, 'Stop.')) === 1, "the caller's stop shows once in the chat");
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
	cases: [startEnd, relay, spokenStop, attachmentDuringCall, computerControl, pairedStop, controlVoiceOff, controlUnavailable],
	allow: [...DEV_INSTANCE_NOISE]
});
