// Keyboard, focus and navigation in the real app: Shift+Enter with a suggestion
// menu open is a new line (#1194), Ctrl+N works from the message editor
// (#1202), New chat pressed right after Send never carries the message into the
// new chat (#1077), a send from a chat opened by link survives boot opening
// that chat again (#1350), and browser Back after a sidebar chat switch returns
// to the previous chat (#953).
import { runJourney } from './runner.mjs';
import {
	PROJECT, SEEDED, chatState, composer, countUserRows, expect, gotoApp, isPhone,
	openFromSidebar, openNewChat, openRailPlace, seededChatId, sendButton, showSidebar, uniq, waitChat, waitChatOpen,
	waitTurnSettled
} from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

/** Record every chat query the page sends over the WebSocket (setup, before load). */
async function watchQueries(page) {
	await page.addInitScript(() => {
		window.__keyNavQueries = [];
		const send = WebSocket.prototype.send;
		WebSocket.prototype.send = function (data) {
			try {
				const frame = JSON.parse(data);
				if (frame.type === 'query') window.__keyNavQueries.push(frame.prompt);
			} catch { /* non-JSON frames are not queries */ }
			return send.apply(this, arguments);
		};
	});
}
const queries = (page) => page.evaluate(() => window.__keyNavQueries || []);
const editorText = (page) => composer(page).evaluate((el) => el.innerText.replace(/\n+$/, ''));
const focused = (page) => page.evaluate(() => {
	const el = document.activeElement;
	return !el || el === document.body ? 'body' : `${el.tagName.toLowerCase()}[${el.getAttribute('aria-label') || ''}]`;
});

/** Type `token`, then reload with the chat's history feed held, so the store
 *  waits in its restore. Returns once the draft has painted and the feed is held. */
async function reloadWithHistoryHeld(page, token, mark) {
	await composer(page).click();
	await composer(page).pressSequentially(token);
	await page.waitForTimeout(500);
	let release;
	let held = 0;
	const released = new Promise((resolve) => { release = resolve; });
	// The page state names chats by a hash, and only this chat's feed is
	// asked for after the reload, so hold any chat's.
	const feed = (url) => /\/sessions\/[^/]+\/events$/.test(url.pathname);
	await page.route(feed, async (route) => { held += 1; await released; await route.continue().catch(() => {}); });
	await mark('reload with the history held');
	await page.reload({ waitUntil: 'domcontentloaded' });
	// A reload is an intentional document replacement, not a boot reversal.
	await page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))));
	await mark('page reloaded');
	await composer(page).waitFor();
	await page.waitForFunction((t) => document.querySelector('[data-message-editor]')?.textContent?.includes(t), token, { timeout: 15_000 });
	// The draft paints from the tab's mirror before the history is asked for.
	for (let waited = 0; held === 0 && waited < 15_000; waited += 100) await page.waitForTimeout(100);
	expect(held > 0, 'the reloaded chat is waiting for its history');
	return { release, feed };
}

/**
 * Hold the chat socket's `session_created` and every frame after it until
 * released, so a new chat gets its id when the case says (setup, before load).
 */
async function holdSessionCreated(page) {
	let holding = true;
	let held = 0;
	const queued = [];
	await page.routeWebSocket(/\/api\/v1\/ws\/chat/, (ws) => {
		const server = ws.connectToServer();
		ws.onMessage((message) => server.send(message));
		server.onMessage((message) => {
			if (holding && (queued.length || String(message).includes('"session_created"'))) {
				if (!queued.length) held += 1;
				queued.push(() => ws.send(message));
			} else ws.send(message);
		});
	});
	return {
		held: () => held,
		release() { holding = false; for (const send of queued.splice(0)) send(); }
	};
}

async function clearComposer(page) {
	await composer(page).click();
	await composer(page).press('ControlOrMeta+A');
	await composer(page).press('Backspace');
}

await runJourney({
	name: 'keyboard-nav',
	allow: [...DEV_INSTANCE_NOISE],
	// The New-chat-after-Send case holds the cold-cache request with page.route,
	// which cannot see API fetches once the product service worker has claimed
	// the page (it did on a hosted phone run, so the send went straight out).
	browser: async () => ({ context: { serviceWorkers: 'block' } }),
	cases: [{
		name: 'shift-enter-with-a-suggestion-menu-open-is-a-new-line',
		viewports: ['desktop'],
		async setup(ctx) {
			await watchQueries(ctx.page);
			await openNewChat(ctx, { project: PROJECT });
		},
		async act({ page, mark, log }) {
			for (const [prefix, picker] of [['/compact', 'Commands'], ['@README', 'Files']]) {
				await mark(`type ${prefix} and wait for the ${picker} menu`);
				await clearComposer(page);
				await composer(page).pressSequentially(prefix);
				const menu = page.getByRole('listbox', { name: picker, exact: true });
				await menu.getByRole('option').first().waitFor({ timeout: 30_000 });
				await mark(`Shift+Enter with the ${picker} menu open`);
				await composer(page).press('Shift+Enter');
				await menu.waitFor({ state: 'hidden', timeout: 5000 });
				await composer(page).pressSequentially('next');
				await page.waitForTimeout(500);
				const text = await editorText(page);
				log(`${picker}: ${JSON.stringify(text)}`);
				expect(text === `${prefix}\nnext`, `Shift+Enter inserted a new line and kept what was typed (${JSON.stringify(text)})`);
				expect((await queries(page)).length === 0, 'Shift+Enter sent nothing');
				expect((await chatState(page))?.surface === 'new', 'still on the new-chat screen: nothing was sent');
			}
			await clearComposer(page);
		}
	}, {
		name: 'ctrl-n-from-the-message-editor',
		viewports: ['desktop'],
		async setup({ page, status }) {
			await gotoApp(page, status);
			await openFromSidebar(page, SEEDED.no_project);
			await waitChatOpen(page);
		},
		async act({ page, mark }) {
			await mark('Ctrl+N with the caret in the message editor');
			await composer(page).click();
			expect((await focused(page)).includes('Message'), 'the message editor has focus');
			await page.keyboard.press('Control+N');
			await waitChat(page, { surface: 'new' }, { timeout: 10_000 });
			await page.getByRole('region', { name: 'New chat' }).waitFor();
		}
	}, {
		name: 'new-chat-right-after-send-keeps-the-message-in-its-chat',
		throttles: ['fast'],
		async setup({ page, status }) {
			await watchQueries(page);
			await gotoApp(page, status);
			await openFromSidebar(page, SEEDED.no_project);
			await waitChatOpen(page);
		},
		async act({ page, mark, variant, log }) {
			const token = `kept-${uniq()}`;
			const chatA = (await chatState(page)).session;
			// Hold the cold-cache check before a send (a request the send awaits)
			// until New chat has been pressed, so the switch lands in that window
			// every time, as it does on a slow connection.
			let release;
			let held = 0;
			const released = new Promise((resolve) => { release = resolve; });
			await page.route('**/cache-state*', async (route) => { held += 1; await released; await route.continue().catch(() => {}); });
			await composer(page).click();
			await composer(page).pressSequentially(token);
			await mark('Send, then New chat at once');
			await sendButton(page).click();
			if (isPhone(variant)) {
				const sessions = await showSidebar(page);
				await sessions.getByRole('button', { name: 'New chat', exact: true }).first().click();
			} else {
				await page.keyboard.press('Control+N');
			}
			await waitChat(page, { surface: 'new' }, { timeout: 10_000 });
			expect(held > 0, 'the send was still waiting on its cold-cache check when New chat was pressed');
			release();
			await page.unroute('**/cache-state*');
			await page.waitForTimeout(2000);
			const sent = await queries(page);
			log(`queries: ${JSON.stringify(sent)}`);
			expect(!sent.some((q) => q.includes(token)), 'the message was not sent anywhere');
			expect((await chatState(page)).surface === 'new', 'the new chat stays empty: no chat was started with the message');
			expect(await page.getByText('Message not sent: the chat changed before it went out', { exact: false }).first().isVisible(), 'the composer says the message was kept, not sent');
			expect(!(await editorText(page)).includes(token), 'the new chat’s composer does not hold the message');

			await mark('back to the chat it was written in');
			await openFromSidebar(page, SEEDED.no_project);
			await waitChatOpen(page);
			expect((await chatState(page)).session === chatA, 'the first chat is open again');
			expect((await editorText(page)).includes(token), 'the message waits there as its draft');
			expect((await countUserRows(page, token)) === 0, 'and it was not sent in that chat either');
			await clearComposer(page);
			await page.waitForTimeout(500);
		}
	}, {
		// Typing right after a new chat's first Send: the chat getting its id
		// mid-word used to replace the composer with the new chat's empty draft
		// (#1361). Adopting its own send's chat is not a navigation.
		name: 'text-typed-after-a-new-chats-first-send-survives-its-session-id',
		throttles: ['fast'],
		async setup(ctx) {
			await watchQueries(ctx.page);
			ctx.created = await holdSessionCreated(ctx.page);
			await openNewChat(ctx, { project: PROJECT });
		},
		async act({ page, mark, log, created }) {
			const first = `first-${uniq()}`;
			const typed = `typed-${uniq()}`;
			const half = Math.floor(typed.length / 2);
			await composer(page).click();
			await composer(page).pressSequentially(first);
			await mark('Send the first message, then type at once');
			await sendButton(page).click();
			await page.waitForFunction((t) => !document.querySelector('[data-message-editor]')?.textContent?.includes(t), first, { timeout: 10_000 });
			for (let waited = 0; created.held() === 0 && waited < 15_000; waited += 50) await page.waitForTimeout(50);
			expect(created.held() > 0, 'the server created the chat');
			// The id lands inside the composer's draft debounce, as on CI.
			await composer(page).pressSequentially(typed.slice(0, half));
			expect(!/^s:/.test((await chatState(page)).session ?? ''), 'the composer has no session id yet');
			await mark('the chat gets its id mid-word');
			created.release();
			await composer(page).pressSequentially(typed.slice(half));
			await waitChat(page, { session: /^s:/ }, { timeout: 10_000 });
			await page.waitForTimeout(1000);
			const text = await editorText(page);
			log(`composer: ${JSON.stringify(text)}`);
			expect(text === typed, `everything typed after Send is still in the composer (${JSON.stringify(text)})`);
			expect(await sendButton(page).isEnabled(), 'and can be sent');
			const sent = await queries(page);
			expect(sent.length === 1 && sent[0].includes(first), `only the first message went out (${JSON.stringify(sent)})`);
			await clearComposer(page);
			await page.waitForTimeout(500);
		}
	}, {
		// An edit made while the send waits is the newest draft; the called-off
		// send must not put back the text as it was at Send.
		name: 'edits-made-while-a-send-waits-stay-in-the-draft',
		viewports: ['desktop'],
		throttles: ['fast'],
		async setup({ page, status }) {
			await watchQueries(page);
			await gotoApp(page, status);
			await openFromSidebar(page, SEEDED.no_project);
			await waitChatOpen(page);
		},
		async act({ page, mark, log }) {
			const token = `kept-${uniq()}`;
			const fix = `fix-${uniq()}`;
			let release;
			let held = 0;
			const released = new Promise((resolve) => { release = resolve; });
			await page.route('**/cache-state*', async (route) => { held += 1; await released; await route.continue().catch(() => {}); });
			await composer(page).click();
			await composer(page).pressSequentially(token);
			await mark('Send, correct the message while it waits, then New chat');
			await sendButton(page).click();
			await composer(page).press('End');
			await composer(page).pressSequentially(` ${fix}`);
			await page.keyboard.press('Control+N');
			await waitChat(page, { surface: 'new' }, { timeout: 10_000 });
			expect(held > 0, 'the send was still waiting on its cold-cache check');
			release();
			await page.unroute('**/cache-state*');
			await page.waitForTimeout(2000);
			expect(!(await queries(page)).some((q) => q.includes(token)), 'the message was not sent anywhere');

			await mark('back to the chat it was written in');
			await openFromSidebar(page, SEEDED.no_project);
			await waitChatOpen(page);
			const draft = await editorText(page);
			log(`draft: ${JSON.stringify(draft)}`);
			expect(draft.includes(token) && draft.includes(fix), 'the draft holds the message with the correction made while it waited');
			await clearComposer(page);
			await page.waitForTimeout(500);
		}
	}, {
		// After a reload the store waits for the chat's history before it sends.
		// New chat in that wait used to send the message into the new chat.
		name: 'new-chat-during-a-reloaded-chats-restore-keeps-the-message',
		viewports: ['desktop'],
		throttles: ['fast'],
		async setup({ page, status }) {
			await watchQueries(page);
			await gotoApp(page, status);
			await openFromSidebar(page, SEEDED.no_project);
			await waitChatOpen(page);
		},
		async act({ page, mark, log }) {
			const token = `kept-${uniq()}`;
			const chatA = (await chatState(page)).session;
			const { release, feed } = await reloadWithHistoryHeld(page, token, mark);
			await sendButton(page).click();
			// The cold-cache check answers; the send then waits for the restore.
			await page.waitForTimeout(800);
			await mark('New chat while the send waits for the history');
			await page.keyboard.press('Control+N');
			await waitChat(page, { surface: 'new' }, { timeout: 10_000 });
			release();
			await page.unroute(feed);
			await page.waitForTimeout(2000);
			const sent = await queries(page);
			log(`queries: ${JSON.stringify(sent)}`);
			expect(!sent.some((q) => q.includes(token)), 'the message was not sent anywhere');
			expect((await chatState(page)).surface === 'new', 'the new chat stays empty: no chat was started with the message');
			expect(await page.getByText('Message not sent: the chat changed before it went out', { exact: false }).first().isVisible(), 'the composer says the message was kept, not sent');

			await mark('back to the chat it was written in');
			await openFromSidebar(page, SEEDED.no_project);
			await waitChatOpen(page);
			expect((await chatState(page)).session === chatA, 'the first chat is open again');
			expect((await editorText(page)).includes(token), 'the message waits there as its draft');
			expect((await countUserRows(page, token)) === 0, 'and it was not sent in that chat either');
			await clearComposer(page);
			await page.waitForTimeout(500);
		}
	}, {
		// Two sends waiting on the restore, then New chat: both messages and the
		// text typed after them stay, in order, as the chat's draft.
		name: 'two-sends-during-a-reloaded-chats-restore-keep-both',
		viewports: ['desktop'],
		throttles: ['fast'],
		async setup({ page, status }) {
			await watchQueries(page);
			await gotoApp(page, status);
			await openFromSidebar(page, SEEDED.no_project);
			await waitChatOpen(page);
		},
		async act({ page, mark, log }) {
			const first = `first-${uniq()}`;
			const second = `second-${uniq()}`;
			const third = `third-${uniq()}`;
			const { release, feed } = await reloadWithHistoryHeld(page, first, mark);
			await mark('Send twice while the history is held, then type a draft');
			await sendButton(page).click();
			await page.waitForFunction((t) => !document.querySelector('[data-message-editor]')?.textContent?.includes(t), first, { timeout: 10_000 });
			await composer(page).click();
			await composer(page).pressSequentially(second);
			await sendButton(page).click();
			await page.waitForFunction((t) => !document.querySelector('[data-message-editor]')?.textContent?.includes(t), second, { timeout: 10_000 });
			await composer(page).click();
			await composer(page).pressSequentially(third);
			await page.keyboard.press('Control+N');
			await waitChat(page, { surface: 'new' }, { timeout: 10_000 });
			release();
			await page.unroute(feed);
			await page.waitForTimeout(2000);
			const sent = await queries(page);
			log(`queries: ${JSON.stringify(sent)}`);
			expect(!sent.some((q) => q.includes(first) || q.includes(second)), 'neither message was sent anywhere');

			await mark('back to the chat they were written in');
			await openFromSidebar(page, SEEDED.no_project);
			await waitChatOpen(page);
			const draft = await editorText(page);
			log(`draft: ${JSON.stringify(draft)}`);
			const at = (t) => draft.indexOf(t);
			expect(at(first) >= 0 && at(second) > at(first) && at(third) > at(second), 'the draft holds both messages and the later text, in order');
			await clearComposer(page);
			await page.waitForTimeout(500);
		}
	}, {
		// Emptying the composer while a send waits is the user's choice; the
		// called-off send must not bring that text back. Send clears the
		// composer before the cold-cache check (#933), so the text the user can
		// empty during the wait is what they typed after Send; the called-off
		// message itself, which they never removed, comes back alone.
		name: 'a-draft-emptied-while-a-send-waits-stays-empty',
		viewports: ['desktop'],
		throttles: ['fast'],
		async setup({ page, status }) {
			await watchQueries(page);
			await gotoApp(page, status);
			await openFromSidebar(page, SEEDED.no_project);
			await waitChatOpen(page);
		},
		async act({ page, mark, log }) {
			const token = `kept-${uniq()}`;
			const dropped = `dropped-${uniq()}`;
			let release;
			let held = 0;
			const released = new Promise((resolve) => { release = resolve; });
			await page.route('**/cache-state*', async (route) => { held += 1; await released; await route.continue().catch(() => {}); });
			await composer(page).click();
			await composer(page).pressSequentially(token);
			await mark('Send, type and then empty the composer while it waits, then New chat');
			await sendButton(page).click();
			expect(!(await editorText(page)).includes(token), 'Send cleared the composer before the cache check answered');
			await composer(page).click();
			await composer(page).pressSequentially(dropped);
			await composer(page).press('Control+A');
			await composer(page).press('Backspace');
			await page.keyboard.press('Control+N');
			await waitChat(page, { surface: 'new' }, { timeout: 10_000 });
			expect(held > 0, 'the send was still waiting on its cold-cache check');
			release();
			await page.unroute('**/cache-state*');
			await page.waitForTimeout(2000);
			expect(!(await queries(page)).some((q) => q.includes(token)), 'the message was not sent anywhere');

			await mark('back to the chat it was written in');
			await openFromSidebar(page, SEEDED.no_project);
			await waitChatOpen(page);
			const draft = await editorText(page);
			log(`draft: ${JSON.stringify(draft)}`);
			expect(!draft.includes(dropped), 'the text emptied during the wait stays gone');
			expect(draft.includes(token), 'the called-off message waits as the draft');
			expect((await countUserRows(page, token)) === 0, 'and it was not sent in that chat either');
			await clearComposer(page);
			await page.waitForTimeout(500);
		}
	}, {
		// A chat opened by link (an Android notification opens `/?session=<id>`)
		// takes sends before the first loads end; boot then opens that same chat
		// again with its row loaded. That second open is not the user leaving:
		// a send still waiting on its cold-cache check used to be called off
		// with "the chat changed" (#1350).
		name: 'send-from-a-linked-chat-before-boot-reopens-it-goes-out',
		throttles: ['fast'],
		async setup(ctx) {
			const { page, status } = ctx;
			await watchQueries(page);
			// Hold boot's tag list, one of the first loads, so it has not re-opened
			// the linked chat yet when the case sends; and the cold-cache check, so
			// the send is still waiting when boot does.
			const hold = (pattern) => {
				let release;
				const gate = { held: 0, released: new Promise((resolve) => { release = resolve; }) };
				gate.release = release;
				gate.ready = page.route(pattern, async (route) => { gate.held += 1; await gate.released; await route.continue().catch(() => {}); });
				return gate;
			};
			ctx.tags = hold((url) => url.pathname.endsWith('/api/v1/tags'));
			ctx.coldCheck = hold('**/cache-state*');
			await Promise.all([ctx.tags.ready, ctx.coldCheck.ready]);
			await page.goto(new URL(`/?session=${encodeURIComponent(seededChatId(status, 'no_project'))}`, status.urls.ui).toString());
			await waitChatOpen(page, { hold: 0 });
		},
		async act({ page, mark, log, tags, coldCheck }) {
			const token = `linked-${uniq()}`;
			expect(tags.held > 0 && new URL(page.url()).searchParams.has('session'), 'boot has not re-opened the linked chat yet');
			const messagesBefore = Number((await chatState(page)).messages);
			await composer(page).click();
			await composer(page).pressSequentially(token);
			await mark('Send before boot re-opens the linked chat');
			await sendButton(page).click();
			for (let waited = 0; coldCheck.held === 0 && waited < 10_000; waited += 50) await page.waitForTimeout(50);
			expect(coldCheck.held > 0, 'the send is waiting on its cold-cache check');
			await mark('boot finishes and re-opens the same chat');
			tags.release();
			// The link is taken off the address once boot has re-opened the chat.
			await page.waitForFunction(() => !new URLSearchParams(location.search).has('session'), null, { timeout: 15_000 });
			await page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))));
			await mark('the cold-cache check answers');
			coldCheck.release();
			await page.unroute((url) => url.pathname.endsWith('/api/v1/tags'));
			await page.unroute('**/cache-state*');
			// Either the message shows in the transcript or the send is refused.
			const outcome = await page.waitForFunction((t) => {
				if ((document.body.innerText || '').includes('Message not sent')) return 'refused';
				return [...document.querySelectorAll('[data-user-turn-id]')].some((el) => el.textContent?.includes(t)) ? 'sent' : false;
			}, token, { timeout: 15_000 }).then((handle) => handle.jsonValue(), () => 'neither');
			const sent = await queries(page);
			log(`outcome: ${outcome}; queries: ${JSON.stringify(sent)}`);
			expect(outcome === 'sent', `no "Message not sent" notice: the chat never changed (outcome: ${outcome})`);
			expect(!(await page.getByText('Message not sent', { exact: false }).first().isVisible()), 'and none comes after the message shows');
			expect(sent.filter((q) => q.includes(token)).length === 1, 'the message went out once');
			expect((await countUserRows(page, token)) === 1, 'and shows once in the transcript');
			// The reply follows it, and the re-open's feed restart loses neither.
			await waitTurnSettled(page, { messagesAtLeast: messagesBefore + 2 });
			const afterReply = await countUserRows(page, token);
			expect(afterReply === 1, `the message still shows once after the reply (${afterReply} user rows)`);
			expect(!(await editorText(page)).includes(token), 'the composer does not hold the message');
		}
	}, {
		name: 'browser-back-after-a-sidebar-switch',
		throttles: ['fast'],
		async setup({ page, status }) {
			await gotoApp(page, status);
			await openFromSidebar(page, SEEDED.no_project);
			await waitChatOpen(page);
		},
		async act({ page, mark, variant, log }) {
			const chatA = (await chatState(page)).session;
			await mark('open another chat from the sidebar');
			await openFromSidebar(page, SEEDED.worktree);
			await waitChat(page, { surface: 'active', loading: 'false' }, { timeout: 30_000 });
			await page.waitForFunction((a) => document.querySelector('[data-ui-state="chat"]')?.getAttribute('data-ui-session') !== a, chatA);
			await page.waitForTimeout(800);
			const origin = new URL(page.url()).origin;
			if (isPhone(variant)) {
				// The drawer is a Back step of its own: Back closes it and keeps the chat.
				const chatB = (await chatState(page)).session;
				await mark('open the drawer, then browser Back');
				const drawer = await showSidebar(page);
				await page.waitForTimeout(400);
				await page.goBack();
				await drawer.waitFor({ state: 'hidden', timeout: 5000 }).catch(() => {});
				await page.waitForTimeout(400);
				log(`after Back with the drawer open: ${page.url()} ${JSON.stringify(await chatState(page))}`);
				expect(new URL(page.url()).origin === origin, 'Back with the drawer open stays in the app');
				expect(!(await drawer.isVisible()), 'Back closes the drawer');
				const now = (await chatState(page)).session;
				expect(now === chatB, `and keeps the chat open (expected ${chatB}, got ${now})`);
			}
			await mark('browser Back');
			await page.goBack();
			await page.waitForTimeout(800);
			log(`after Back: ${page.url()}`);
			expect(new URL(page.url()).origin === origin, 'Back stays in the app');
			await waitChat(page, { session: chatA, loading: 'false' }, { timeout: 10_000 });
			if (isPhone(variant)) expect(!(await page.getByRole('complementary', { name: 'Chats' }).isVisible()), 'on a phone the drawer stays closed after Back');
		}
	}, {
		// The first Tab stop skips the rail and every sidebar row: it lands in
		// the message editor, or at the main panel on a page with no composer.
		name: 'skip-link-jumps-past-the-sidebar',
		throttles: ['fast'],
		async setup({ page, status }) {
			await gotoApp(page, status);
			await openFromSidebar(page, SEEDED.no_project);
			await waitChatOpen(page);
		},
		async act({ page, variant, mark, log }) {
			const skip = page.getByRole('link', { name: 'Skip to main content' });
			// Reload so the next Tab starts at the top of the page (after a blur,
			// Chromium keeps Tab's starting point where focus was).
			const fromTop = async (ready) => {
				await mark('reload, so Tab starts from the top');
				await page.reload({ waitUntil: 'domcontentloaded' });
				// The marks either side keep the reload's own reset of chat state
				// out of the reversal check, which is judged per step.
				await page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))));
				await mark('page reloaded');
				await ready.waitFor({ timeout: 60_000 });
				await page.waitForTimeout(800);
				await mark('first Tab');
				await page.evaluate(() => (document.activeElement instanceof HTMLElement) && document.activeElement.blur());
				await page.keyboard.press('Tab');
			};
			// It slides in and out with the app's 150ms transition: allow it to finish.
			const onScreen = async () => {
				await page.waitForTimeout(400);
				return skip.evaluate((el) => {
					const r = el.getBoundingClientRect();
					return r.top >= 0 && r.left >= 0 && r.bottom <= innerHeight && r.width > 0;
				});
			};

			// Off screen means nothing of it paints: its drop shadow reaches
			// further than its box, and a shadow left hanging into the window
			// draws a faint band across the top of every page.
			const paintBottom = () => skip.evaluate((el) => {
				const shadow = getComputedStyle(el).boxShadow;
				let reach = 0;
				if (shadow && shadow !== 'none') {
					// Each shadow: [color] x y blur spread [inset]; split on commas outside color functions.
					for (const part of shadow.split(/,(?![^(]*\))/)) {
						if (/\binset\b/.test(part)) continue;
						const lengths = [...part.replace(/[a-z]+\([^)]*\)/gi, '').matchAll(/-?[\d.]+px/g)].map(m => parseFloat(m[0]));
						const [, y = 0, blur = 0, spread = 0] = lengths;
						reach = Math.max(reach, y + blur + spread);
					}
				}
				return el.getBoundingClientRect().bottom + reach;
			});
			const hiddenPaint = async () => { await page.waitForTimeout(400); return paintBottom(); };

			expect(!(await onScreen()), 'the skip link is off screen until it has focus');
			const before = await hiddenPaint();
			expect(before <= 0, `nothing of the hidden skip link paints in the window, shadow included (lowest painted pixel at y=${before.toFixed(1)})`);
			await fromTop(page.getByRole('button', { name: /^Model: / }).first());
			expect(await skip.evaluate((el) => el === document.activeElement), `the first Tab focuses the skip link (focus: ${await focused(page)})`);
			expect(await onScreen(), 'the focused skip link is on screen');
			await mark('Enter on the skip link');
			await page.keyboard.press('Enter');
			log(`after Enter: ${await focused(page)}`);
			expect((await focused(page)).includes('Message'), 'Enter puts the caret in the message editor');
			expect(!(await onScreen()), 'the skip link hides again once focus leaves it');
			const after = await hiddenPaint();
			expect(after <= 0, `and leaves no shadow in the window (lowest painted pixel at y=${after.toFixed(1)})`);

			if (isPhone(variant)) {
				// From the open Chats drawer (Shift+Tab back to the link), Enter
				// closes the drawer rather than typing behind it.
				const drawer = await showSidebar(page);
				await skip.focus();
				await mark('Enter on the skip link over the open drawer');
				await page.keyboard.press('Enter');
				await drawer.waitFor({ state: 'hidden', timeout: 5_000 }).catch(() => {});
				expect(!(await drawer.isVisible()), 'Enter closes the floating Chats drawer');
				expect((await focused(page)).includes('Message'), `and puts the caret in the message editor (focus: ${await focused(page)})`);
			}

			await mark('open Settings');
			await showSidebar(page);
			await openRailPlace(page, 'Settings');
			const settings = page.locator('.feature-panel:not(.is-inactive)').first();
			await settings.waitFor();
			await fromTop(settings);
			expect(await skip.evaluate((el) => el === document.activeElement), `Tab from the top focuses the skip link on Settings (focus: ${await focused(page)})`);
			await page.keyboard.press('Enter');
			const inMain = await page.evaluate(() => !!document.activeElement?.closest('.main-panel'));
			log(`after Enter on Settings: ${await focused(page)}`);
			expect(inMain, 'Enter moves focus into the main panel');
		}
	}]
});
