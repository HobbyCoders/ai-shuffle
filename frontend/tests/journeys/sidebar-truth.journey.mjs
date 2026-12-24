// Journey: the sidebar says what is true of each chat, whatever else is going on.
//
// A change the user makes to one row is shown at once and undone if the server
// refuses it. Undoing it must touch that change alone: a row another device
// settled while the request was out stays settled (#1034). A chat whose last
// turn ended in an error says so instead of Done, opened or not, on any engine
// (#1032). A project is one entry in the Filter however its chats were made
// (#948).
//
// Cases:
//   rollback-settle   Settle fails: only that row goes back; another device's
//                     settle of a second chat and rename of the first both stay
//   rollback-reactivate  the same for moving Settled history back to Active
//   rollback-rename   the same for Rename
//   rollback-delete   the same for Delete: the row returns where it was
//   answer-open       answering a question returns the selected chat to Active
//   leave-waiting     leaving a chat that waits on a question, then one that waits
//                     on a permission, keeps both under Needs you and counts each
//                     once in the tab title
//   stop-question     Stop in a Claude Code chat whose turn waits on a question
//                     withdraws it: no tray, no count, also after a reload
//   failed-open       a provider error on the open chat: the row says Failed,
//                     the lane says it needs you, a reload agrees, and a good
//                     turn clears it
//   failed-unopened   the same on a chat that is not open when the error lands
//   failed-claude     the delegated Claude engine: its CLI reports the error as
//                     an ordinary end of turn
//   failed-settled    settling a failed chat keeps Failed in the Settled lane
//   failed-cleared    clearing a failed chat takes the failure with it, here
//                     and after a reload
//   stopped           the user's own Stop is not a failure
//   project-choice-survives  choosing a project and a branch holds while it gains a remote (#1078)
//   project-once      a project is listed once after its first worktree chat
//   new-chat-from-elsewhere  a chat arriving from another tab or device joins the
//                     bottom of its project in a crowded lane, and no row above
//                     it moves: projects sit in name order, never lifted
//   new-chat-first-send  the same when this page's own first send brings the row
//   new-chat-glide-has-no-step  a new chat growing the project above pushes the
//                     next group down on a glide with no jump at any frame (#1307)
//   new-chat-glide-ends-in-place  the list scrolls during that glide, as the group
//                     sinks past the list's bottom edge, and it finishes where it
//                     is really laid out, with no jump when the animation is
//                     removed (#1307)
//   reply-keeps-row-in-place  a reply in an older chat leaves its row where it
//                     was: rows sit in the order the chats were started, oldest
//                     first, and activity never moves one
//
// Hosted journeys build only the shared desktop UI and run it at desktop and
// phone widths. `--mobile-shell` opens the answer-open phone variant
// in the separately built production /mobile/ shell (npm run build, app.preview
// stamp, devloop up --no-vite).
import { execFileSync } from 'node:child_process';
import { mkdirSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';
import {
	PROJECT,
	api,
	chatIdByToken,
	chatState,
	errorRow,
	expect,
	openNewChat,
	openPopup,
	pick,
	pickAccess,
	pickProject,
	scriptTag,
	showSidebar as showDesktopSidebar,
	stopButton,
	typeAndSend,
	uniq,
	waitChat,
	waitTurnSettled,
	withChatSetup
} from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';
import { runJourney } from './runner.mjs';

const CLAUDE_AGENT = 'Dev (Claude Code)';
// Only fake Claude scripts the API error; a native model answers [script:api-error] normally.
const CLAUDE_MODEL = 'sonnet';
const mobileShell = process.argv.includes('--mobile-shell');
const inMobileShell = (variant) => mobileShell && variant.viewport === 'phone';

const CARD = (id) => `[data-session-card="${id}"]`;

/** The list of chats, open: the shared UI's sidebar, or the /mobile/ shell's menu holding the same one. */
async function showSidebar(page) {
	if (!new URL(page.url()).pathname.startsWith('/mobile/')) return showDesktopSidebar(page);
	const sessions = page.getByRole('complementary', { name: 'Chats' });
	if (await sessions.isVisible()) return sessions;
	await page.getByRole('button', { name: /^Open menu/ }).click();
	await sessions.waitFor({ timeout: 10_000 });
	return sessions;
}
const laneOf = (page, id) => page.evaluate((selector) => document.querySelector(selector)?.closest('[data-group]')?.getAttribute('data-group') ?? null, CARD(id));

async function waitLane(page, id, lane, timeout = 30_000) {
	await page.getByRole('complementary', { name: 'Chats' })
		.or(page.getByRole('button', { name: /^(Show sidebar|Chats|Open menu)/ }))
		.first().waitFor({ timeout: 60_000 });
	await showSidebar(page);
	if (lane === 'settled') {
		const section = page.getByRole('button', { name: /^Settled/ }).first();
		if (await section.getAttribute('aria-expanded') === 'false') await section.click();
	}
	try {
		await page.waitForFunction(({ selector, lane }) => document.querySelector(selector)?.closest('[data-group]')?.getAttribute('data-group') === lane,
			{ selector: CARD(id), lane }, { timeout });
	} catch {
		throw new Error(`the row never reached the ${lane} lane; it is in ${await laneOf(page, id)}`);
	}
}

/** The row's status word as the user reads it. */
// A quiet row shows no status word; its screen-reader details always start with it.
const statusWord = async (page, id) => (await page.locator(`${CARD(id)} .details`).first().textContent())?.split(' · ')[0].trim();

async function waitStatus(page, id, word, timeout = 60_000) {
	await showSidebar(page);
	try {
		await page.waitForFunction(({ selector, word }) => document.querySelector(`${selector} .details`)?.textContent?.split(' · ')[0].trim() === word,
			{ selector: CARD(id), word }, { timeout });
	} catch {
		throw new Error(`the row never said "${word}"; it says "${await statusWord(page, id).catch(() => '(no row)')}"`);
	}
}

/** A real chat with one finished turn, on the given agent, staged from the new-session screen. */
async function makeChat(ctx, label, { agent = null, model = null, access = 'Bypass', first = 'hello', again = false } = {}) {
	const { page } = ctx;
	if (again) await backToNew(page);
	else await openNewChat(ctx);
	if (agent) {
		const hero = page.getByRole('region', { name: 'New chat' });
		const menu = page.getByRole('menu', { name: 'Agent selection' });
		await pick(hero.getByRole('button', { name: /^Agent:/ }), menu, menu.getByRole('button', { name: agent, exact: true }), hero.getByRole('button', { name: `Agent: ${agent}` }));
	}
	if (model) {
		// The agent does not choose the model, and an earlier journey on this worker can
		// leave a native one saved (#1869). The stable id, not a versioned Sonnet.
		const picker = page.getByRole('dialog', { name: 'Choose model' });
		await openPopup(page.getByRole('button', { name: /^Model: / }).filter({ visible: true }), picker);
		await picker.getByRole('option').and(picker.locator(`[data-value="${model}"]`)).click();
		if (await picker.isVisible()) await page.keyboard.press('Escape');
		await picker.waitFor({ state: 'hidden' });
	}
	await pickAccess(page, access);
	const token = `${label}-${uniq()}`;
	await typeAndSend(page, `${first} ${token}`);
	await waitTurnSettled(page);
	const id = await chatIdByToken(page, token);
	return { id, token };
}

async function backToNew(page) {
	await showSidebar(page);
	await page.getByRole('navigation', { name: 'Workspace' }).getByRole('button', { name: 'New chat', exact: true }).click();
	await waitChat(page, { surface: 'new' });
}

/**
 * Open a row's chat and wait until the view has moved to it. `reopen` is for the
 * chat that is already open (a reload comes back to it): the view stays put, and
 * on a phone the tap still closes the drawer.
 */
async function openRow(page, id, { reopen = false } = {}) {
	const from = reopen ? null : (await chatState(page)).session;
	await showSidebar(page);
	await page.locator(CARD(id)).getByRole('button').first().click();
	await page.waitForFunction((from) => {
		const el = document.querySelector('[data-ui-state="chat"]');
		return el && el.getAttribute('data-ui-session') !== from && el.getAttribute('data-ui-loading') === 'false' && el.getAttribute('data-ui-surface') === 'active';
	}, from, { timeout: 60_000 });
}

/** The element is drawn in the theme's danger colour, whatever the theme makes that. */
async function expectDangerColour(locator, what, log = () => {}) {
	// A status mark is a drawn shape, so its colour is its fill; a word's is its text.
	const { colour, danger } = await locator.evaluate((el) => {
		const probe = document.createElement('span');
		probe.style.color = 'var(--destructive)';
		document.body.append(probe);
		const danger = getComputedStyle(probe).color;
		probe.remove();
		const style = getComputedStyle(el);
		return { colour: el.classList.contains('pip') ? style.backgroundColor : style.color, danger };
	});
	log(`${what}: ${colour}`);
	expect(colour === danger, `${what} is in the danger colour (${colour}, the theme's is ${danger})`);
}

/**
 * Everything a failed row must say: the sign, the word for assistive tech, the
 * lane, and agreement after a reload. The open chat (`open`) does not change
 * section under the user: it stays in Active until they leave it, and a reload
 * places it in Needs you.
 */
async function expectFailedRow({ page, mark, log, variant }, id, { open = false } = {}) {
	await waitStatus(page, id, 'Failed');
	if (open) {
		await page.waitForTimeout(500);
		expect(await laneOf(page, id) === 'active', 'the open chat stays in Active while the user is on it');
	} else {
		await waitLane(page, id, 'needs-you');
	}
	await expectDangerColour(page.locator(`${CARD(id)} .lead .pip.warn.failed`), 'the row\'s sign', log);
	await mark('reload');
	await page.reload({ waitUntil: 'domcontentloaded' });
	// A new step once the recorder has seen the old page go: the reload itself
	// is not the app going backwards.
	await page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(() => done()))));
	await mark('page reloaded: the list read says the same');
	await page.locator('[data-ui-state="chat"]').waitFor({ timeout: 90_000 });
	await waitStatus(page, id, 'Failed');
	await waitLane(page, id, 'needs-you');
	if (inMobileShell(variant)) log('real /mobile/ shell');
}

async function failedSetup(ctx) {
	const { page, status, variant } = ctx;
	ctx.chat = await makeChat(ctx, 'failed');
	if (inMobileShell(variant)) {
		await page.goto(new URL(`/mobile/?session=${encodeURIComponent(ctx.chat.id)}`, status.urls.ui).toString());
		await waitChat(page, { surface: 'active', loading: 'false', messagesAtLeast: 1 }, { timeout: 60_000 });
	}
}

/** The user has seen the open chat's row in Active and is back in the chat.
 *  A narrow window's drawer is shut until something opens it, and a row the
 *  user never saw has no section to keep. */
async function seeOpenRow(page, id) {
	await waitLane(page, id, 'active');
	await openRow(page, id, { reopen: true });
}

const ANSWER_OPEN = {
	name: 'answer-open',
	viewports: ['desktop', 'phone'],
	throttles: ['fast'],
	async setup(ctx) {
		const { page, status, variant } = ctx;
		await openNewChat(ctx);
		await pickAccess(page, 'Bypass');
		const token = `answer-${uniq()}`;
		await typeAndSend(page, `decide ${token} ${scriptTag(variant, 'ask-question')}`);
		await page.getByText("I've asked in the question tray.", { exact: false }).last().waitFor();
		await waitChat(page, { streaming: 'false' });
		ctx.id = await chatIdByToken(page, token);
		// Start from the server's list of pending questions, then select that row.
		await backToNew(page);
		if (inMobileShell(variant)) await page.goto(new URL('/mobile/', status.urls.ui).toString());
		else await page.reload({ waitUntil: 'domcontentloaded' });
		await waitLane(page, ctx.id, 'needs-you');
		await openRow(page, ctx.id);
	},
	async act({ page, id, variant, mark }) {
		await mark('answer the open chat without leaving it');
		if (inMobileShell(variant)) {
			await page.getByRole('button', { name: /^Amber/ }).click();
		} else {
			const form = page.getByRole('form', { name: 'Answer questions' });
			await form.getByRole('radio', { name: /^Amber/ }).check();
			if (variant.viewport === 'desktop') {
				expect(await laneOf(page, id) === 'needs-you', 'opening and choosing do not answer the question');
			}
			await form.getByRole('button', { name: 'Send answer', exact: true }).click();
		}
		await waitTurnSettled(page, { text: 'Thanks. I received:', messagesAtLeast: 4 });
		await waitLane(page, id, 'active', 5000);
		expect(await page.locator(`${CARD(id)} [aria-current="true"]`).isVisible(), 'the answered chat is still selected');
	}
};

/** The number the tab title puts in front of the app's name (0 without one). */
const titleCount = async (page) => Number((await page.title()).match(/^\((\d+)\) /)?.[1] ?? 0);

async function expectTitleCount(page, want, what) {
	await page.waitForFunction((want) => Number(document.title.match(/^\((\d+)\) /)?.[1] ?? 0) === want, want, { timeout: 10_000 }).catch(() => {});
	// Late frames about the same prompt must not count it again.
	await page.waitForTimeout(1000);
	const got = await titleCount(page);
	expect(got === want, `${what}: the tab title counts ${want} (it counts ${got})`);
}

const LEAVE_WAITING = {
	name: 'leave-waiting',
	viewports: ['desktop', 'phone'],
	throttles: ['fast'],
	async setup(ctx) {
		const { page, variant } = ctx;
		await openNewChat(ctx);
		await pickAccess(page, 'Bypass');
		const token = `leave-${uniq()}`;
		await typeAndSend(page, `decide ${token} ${scriptTag(variant, 'ask-question', { latency_ms: 3000 })}`);
		ctx.asked = await chatIdByToken(page, token);
		// The chat exists, so the socket is up and has said what already waits.
		ctx.before = await titleCount(page);
		await page.getByRole('form', { name: 'Answer questions' }).waitFor({ timeout: 90_000 });
		await waitChat(page, { streaming: 'false' });
	},
	async act({ page, mark, variant, asked, before }) {
		await expectTitleCount(page, before + 1, 'the open chat asks');
		await mark('leave the question unanswered');
		await backToNew(page);
		await waitLane(page, asked, 'needs-you', 5000);
		await waitStatus(page, asked, 'Question', 5000);
		await expectTitleCount(page, before + 1, 'the question was left');

		// Under Ask first the Bash call waits on a permission; Bash needs a project.
		const runCommand = async (label, options) => {
			await backToNew(page);
			await mark(`send ${label}`);
			await chooseProject(page, page.getByRole('region', { name: 'New chat' }), PROJECT);
			await pickAccess(page, 'Ask first');
			const token = `${label}-${uniq()}`;
			await typeAndSend(page, `run it ${token} ${scriptTag(variant, 'tool-bash', options)}`);
			return token;
		};
		const permitted = await runCommand('permit');
		await page.locator('.permission-headline').waitFor({ timeout: 90_000 });
		const permitId = await chatIdByToken(page, permitted);
		await mark('leave the permission unanswered');
		await backToNew(page);
		await waitLane(page, permitId, 'needs-you', 5000);
		await expectTitleCount(page, before + 2, 'the permission was left');

		const late = await runCommand('late', { latency_ms: 5000 });
		await waitChat(page, { surface: 'active', streaming: 'true' });
		const lateId = await chatIdByToken(page, late);
		await mark('leave before the permission arrives');
		await backToNew(page);
		await waitLane(page, lateId, 'needs-you', 60_000);
		await expectTitleCount(page, before + 3, 'the permission arrived in the background');
	},
	allow: [{ kind: 'layout_shift', reason: 'a prompt comes and goes with its chat, which is what this case sets up' }]
};

const STOP_QUESTION = {
	name: 'stop-question',
	viewports: ['desktop'],
	throttles: ['fast'],
	async setup(ctx) {
		const { page } = ctx;
		// The fake CLI's AskUser blocks: under Ask it holds the turn until it is
		// answered, so Stop must retire it. Claude Code's real AskUserQuestion is
		// posted instead, holds nothing, and rightly survives a Stop.
		ctx.chat = await makeChat(ctx, 'stop-question', { agent: CLAUDE_AGENT, model: CLAUDE_MODEL, access: 'Ask first' });
		ctx.before = await titleCount(page);
		await typeAndSend(page, 'decide [script:ask-question]');
		await page.getByRole('form', { name: 'Answer questions' }).waitFor({ timeout: 90_000 });
	},
	async act({ page, mark, chat, before }) {
		const form = page.getByRole('form', { name: 'Answer questions' });
		await expectTitleCount(page, before + 1, 'the question waits');
		await mark('stop the turn that waits on the question');
		await stopButton(page).first().click();
		await waitChat(page, { streaming: 'false' }, { timeout: 30_000 });
		await form.waitFor({ state: 'detached', timeout: 10_000 });
		await expectTitleCount(page, before, 'the stopped question');

		await mark('reload');
		await page.reload({ waitUntil: 'domcontentloaded' });
		await page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(() => done()))));
		await mark('page reloaded: nothing waits');
		await waitLane(page, chat.id, 'active');
		await expectTitleCount(page, before, 'after a reload');
		expect(await form.count() === 0, 'the question did not come back');
	},
	allow: [{ kind: 'layout_shift', reason: 'the withdrawn question takes its tray away, which is what this case sets up' }]
};

const FAILED_OPEN = {
	name: 'failed-open',
	viewports: ['desktop'],
	throttles: ['fast'],
	async setup(ctx) {
		await failedSetup(ctx);
		await seeOpenRow(ctx.page, ctx.chat.id);
	},
	async act(ctx) {
		const { page, mark, variant, chat } = ctx;
		await mark('the provider fails the turn');
		await typeAndSend(page, `fail ${scriptTag(variant, 'error-500')}`);
		await errorRow(page, /HTTP 500/).first().waitFor({ timeout: 90_000 });
		await waitChat(page, { streaming: 'false' }, { timeout: 30_000 });
		await page.waitForTimeout(800);
		await expectFailedRow(ctx, chat.id, { open: true });

		await mark('a good turn clears it, and the row stays put while the chat is open');
		await openRow(page, chat.id, { reopen: true });
		await waitChat(page, { streaming: 'false' }, { timeout: 60_000 });
		await typeAndSend(page, `all good ${uniq()}`);
		await waitTurnSettled(page, { messagesAtLeast: 3 });
		await waitStatus(page, chat.id, 'Done');
		await page.waitForTimeout(500);
		expect(await laneOf(page, chat.id) === 'needs-you', 'the sent-again chat does not jump to its project while open');

		await mark('leave the chat: now it moves');
		if (inMobileShell(variant)) {
			// The phone shell has no New chat of its own: a reload places the row afresh.
			await page.reload({ waitUntil: 'domcontentloaded' });
			// A new step once the recorder has seen the old page go: the reload
			// itself is not the app going backwards.
			await page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(() => done()))));
			await mark('page reloaded: the row is placed afresh');
			await page.locator('[data-ui-state="chat"]').waitFor({ timeout: 90_000 });
		} else {
			await backToNew(page);
		}
		await waitLane(page, chat.id, 'active');
	},
	allow: [{ kind: 'layout_shift', reason: 'the error and the row changing lane both move the layout, which is what this case sets up' }]
};

const FAILED_CLAUDE = {
	name: 'failed-claude',
	viewports: ['desktop'],
	throttles: ['fast'],
	async setup(ctx) {
		ctx.chat = await makeChat(ctx, 'failed-claude', { agent: CLAUDE_AGENT, model: CLAUDE_MODEL });
		await seeOpenRow(ctx.page, ctx.chat.id);
	},
	async act(ctx) {
		const { page, mark, chat } = ctx;
		await mark('the delegated CLI reports an API error as the end of its turn');
		await typeAndSend(page, `fail [script:api-error]`);
		await page.getByRole('log', { name: 'Conversation messages' }).getByText(/API Error|overloaded/i).first().waitFor({ timeout: 90_000 });
		await waitChat(page, { streaming: 'false' }, { timeout: 30_000 });
		await page.waitForTimeout(800);
		await expectFailedRow(ctx, chat.id, { open: true });
	},
	allow: [{ kind: 'layout_shift', reason: 'the row changes lane, which is what this case sets up' }]
};

const STOPPED = {
	name: 'stopped',
	viewports: ['desktop'],
	throttles: ['fast'],
	setup: failedSetup,
	async act(ctx) {
		const { page, mark, variant, chat } = ctx;
		await mark('the user stops a turn');
		await typeAndSend(page, `go ${scriptTag(variant, 'slow', { tps: 2 })}`);
		await stopButton(page).first().waitFor({ timeout: 30_000 });
		await page.waitForTimeout(800);
		await stopButton(page).first().click();
		await waitChat(page, { streaming: 'false' }, { timeout: 30_000 });
		await page.waitForTimeout(1500);
		await showSidebar(page);
		const word = await statusWord(page, chat.id);
		expect(word !== 'Failed', 'stopping a turn on purpose is not a failure');
		expect(await laneOf(page, chat.id) === 'active', 'and it stays in Active');
	}
};

/**
 * A git repository with a remote, put under a project that has been working without
 * one: the app links the project to the remote the next time it looks. What a project
 * does the first time, every time, whatever else has run on this instance.
 */
function giveProjectARemote(status, projectId) {
	const dir = join(status.workspace_dir, projectId);
	const remote = join(status.scratch_dir, `${projectId}.git`);
	const git = (cwd, ...args) => execFileSync('git', ['-c', 'init.defaultBranch=main', '-c', 'commit.gpgsign=false', '-c', 'user.name=Journey', '-c', 'user.email=journey@example.invalid', ...args], { cwd, stdio: 'pipe' });
	mkdirSync(dir, { recursive: true });
	git(dir, 'init', '-q');
	writeFileSync(join(dir, 'README.md'), `# ${projectId}\n`);
	git(dir, 'add', 'README.md');
	git(dir, 'commit', '-q', '-m', 'First commit');
	git(status.scratch_dir, 'init', '-q', '--bare', remote);
	git(dir, 'remote', 'add', 'origin', pathToFileURL(remote).href);
	git(dir, 'push', '-q', '-u', 'origin', 'main');
}

const PROJECT_ALLOW = [
	{ kind: 'failed_requests', status: 409, url: /\/git\/(status|diff-stats|fetch)(\?|$)/, reason: 'the new-session screen asks a just-linked project for a checkout it has not got yet (see new-worktree-session)' },
	{ kind: 'errors', text: /No matching Git checkout exists/, reason: 'the same refused read, logged' },
	{ kind: 'layout_shift', reason: 'the first send moves the composer down' }
];

const noProjectChosen = (hero) => hero.getByRole('button', { name: /^No project/ });

/** Choose the project unless the screen already holds it (a new chat starts with none). */
async function chooseProject(page, hero, name) {
	// A phone keeps the project in the Setup sheet: pickProject opens it and does
	// nothing when the project is already chosen.
	if ((page.viewportSize()?.width ?? 1440) < 700) return pickProject(page, hero, name);
	// Wait for the row to show one or the other: just after New chat it may not be drawn yet.
	const chosen = hero.getByRole('button', { name: `Workspace folders: ${name}` });
	await noProjectChosen(hero).or(chosen).first().waitFor({ timeout: 10_000 });
	if (await noProjectChosen(hero).isVisible()) await pickProject(page, hero, name);
}

/**
 * A project that worked without a remote, a chat in it, then a remote: what the app
 * links the next time it looks. Leaves the new-session screen open with the project
 * chosen again there (a new chat starts with none): the choice under test.
 *
 * `rememberCatalogRow` stages the state #1078 needs instead of waiting for it to come
 * up by chance: a catalog load between the first chat and the link, which remembers
 * the project by the catalog row its remote then retires.
 *
 * "Remembered" is read from the composer's own stored choice. Journeys run on the
 * agent-preview listener, where the server refuses every preference write and the
 * app no longer sends one (#2130), so there is no request to watch.
 */
async function projectGainingARemote(ctx, { rememberCatalogRow = false } = {}) {
	const { page, status } = ctx;
	const hero = await openNewChat(ctx);
	const id = `linked-late-${uniq()}`.toLowerCase().replace(/[^a-z0-9-]/g, '-');
	const storedChoice = () => page.evaluate(() => localStorage.getItem('ai-shuffle-composer:project'));
	const byCatalogRow = (raw) => {
		try {
			const pick = JSON.parse(raw);
			return pick?.projectId === id && /^pv2-/.test(pick.projectV2Id || '');
		} catch { return false; }
	};
	ctx.project = { id, name: `Linked late ${id.slice(-6)}` };
	await api(page, 'POST', '/projects', { id, name: ctx.project.name });
	await pickProject(page, hero, ctx.project.name);
	await pickAccess(page, 'Bypass');
	ctx.older = `older-${uniq()}`;
	await typeAndSend(page, `a chat from before the link ${ctx.older}`);
	await waitTurnSettled(page);
	ctx.olderId = await chatIdByToken(page, ctx.older);

	if (rememberCatalogRow) {
		// Adding any project makes the app load the catalog again.
		ctx.nudge = `${id}-nudge`;
		let stored = await storedChoice();
		if (!byCatalogRow(stored)) await api(page, 'POST', '/projects', { id: ctx.nudge, name: `Nudge ${id.slice(-6)}` });
		const deadline = Date.now() + 15_000;
		while (!byCatalogRow(stored) && Date.now() < deadline) {
			await page.waitForTimeout(100);
			stored = await storedChoice();
		}
		if (!byCatalogRow(stored)) throw new Error(`the app never remembered the project by its catalog row (stored choice: ${stored})`);
	}

	await backToNew(page);
	await chooseProject(page, hero, ctx.project.name);
	giveProjectARemote(status, id);
}

/** The worktree toggle, a new branch, and the composer showing it. Drop gets its own error. */
async function chooseNewWorktreeBranch(page, hero, branch) {
	try {
		// A sentence word on a wide screen, a labelled switch in the Setup sheet on a phone.
		await withChatSetup(page, async () => {
			await hero.getByRole('button', { name: /Switch to a worktree$/ }).or(hero.locator('.wt-chip')).click({ timeout: 10_000 });
			await hero.getByRole('button', { name: /^Worktree branch:/ }).click({ timeout: 10_000 });
			const menu = page.getByRole('dialog', { name: 'Worktree branch' }).or(hero.locator('.branch-dropdown'));
			await menu.getByRole('button', { name: /New branch/ }).click({ timeout: 10_000 });
			await page.getByPlaceholder('Enter a branch name').fill(branch, { timeout: 10_000 });
			await page.getByRole('button', { name: 'Continue', exact: true }).click({ timeout: 10_000 });
			await hero.getByRole('button', { name: `Worktree branch: ${branch}` }).waitFor({ timeout: 10_000 });
		});
	} catch (error) {
		if (await noProjectChosen(hero).isVisible()) throw new Error(`the chosen project was dropped while choosing its worktree branch (#1078): ${error.message.split('\n')[0]}`);
		throw error;
	}
}

const PROJECT_ONCE = {
	name: 'project-once',
	viewports: ['desktop'],
	throttles: ['fast'],
	allow: PROJECT_ALLOW,
	setup: projectGainingARemote,
	async cleanup({ page, project }) {
		if (project) await api(page, 'DELETE', `/projects/${project.id}`).catch(() => {});
	},
	async act({ page, mark, log, project, olderId }) {
		const hero = page.getByRole('region', { name: 'New chat' });
		await mark('a worktree on a new branch, then the first message');
		await chooseProject(page, hero, project.name);
		await chooseNewWorktreeBranch(page, hero, `journey/${uniq()}`);
		const token = `once-${uniq()}`;
		await typeAndSend(page, `first message ${token}`);
		await waitTurnSettled(page, { timeout: 120_000 });
		const own = await chatIdByToken(page, token);
		await showSidebar(page);
		await page.locator(CARD(own)).waitFor({ timeout: 30_000 });

		await mark('the Filter lists the project once');
		const sessions = await showSidebar(page);
		await sessions.getByRole('button', { name: 'Filter', exact: true }).click();
		const sheet = page.getByRole('dialog', { name: 'Filter chats' });
		await sheet.waitFor({ timeout: 10_000 });
		const entries = sheet.getByRole('button', { name: project.name, exact: true });
		const count = await entries.count();
		const rows = await api(page, 'GET', '/sessions?limit=100');
		const named = rows.filter((r) => r.project_id === project.id);
		log(`project keys in the rows: ${JSON.stringify([...new Set(named.map((r) => `${r.link_group_id}|${r.origin}|${r.project_id}`))])}`);
		expect(count === 1, `"${project.name}" is listed once in the Filter (found ${count})`);

		await mark('filtering by it keeps every chat of the project');
		await entries.first().click();
		await page.waitForTimeout(300);
		const shown = await page.evaluate(() => [...document.querySelectorAll('[data-session-card]')].map((el) => el.getAttribute('data-session-card')));
		log(`rows under the filter: ${shown.length}`);
		expect(shown.includes(own) && shown.includes(olderId), 'the chat from before the link and the worktree chat are both under the project');
		await page.keyboard.press('Escape');
	}
};

await runJourney({
	name: 'sidebar-truth',
	allow: [...DEV_INSTANCE_NOISE],
	cases: [ANSWER_OPEN, LEAVE_WAITING, STOP_QUESTION, FAILED_OPEN, FAILED_CLAUDE, STOPPED, PROJECT_ONCE]
});
