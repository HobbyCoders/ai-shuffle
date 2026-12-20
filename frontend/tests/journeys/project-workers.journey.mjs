// Journey: cross-worker project sync. The Projects page shows which workers
// hold each project and sets it up on the ones that lack it; a new chat on a
// worker without the project sets it up there before it sends.
//
// The dev instance is one worker, so the other workers and their states are
// simulated in the page (`simulateWorkers`): the installs list gains three
// peers (Studio, Desktop, an offline Laptop) and /projects/overview,
// /projects/workers, /projects/setup and its cancel answer from an in-page
// model that moves a setup forward on reads, at most one step per 0.7 s. In the page, not
// page.route: the built app's service worker makes the requests page.route
// would see (see withoutSavedAgentPick in lib/app.mjs).
//
// Cases:
//   fail-open           an older worker (the overview answers 404): the plain
//                       list it always was, no Workers tab, no filter.
//   row-sets-up         Desktop's row on "Dev sandbox" opens that worker's
//                       details under it, whose Set up starts a setup there;
//                       the row's status shows the progress, then reads ready.
//   remote-only-detail  "couch-cash" is on other workers only: still listed,
//                       opens on the Workers tab and says it isn't here yet;
//                       its one "Set up here" sets it up here.
//   filter-before-overview  the overview answers late (it asks every online
//                       peer): the worker filter is already above the list
//                       when the Projects page shows, so the list does not
//                       jump down when the overview lands (#1210).
//   filter-before-registry, filter-space-unsupported, remote-only-bootstrap,
//   registry-fails-then-overview, revisit-after-failed-overview,
//   stalled-requests, late-long-worker-name
//                       the same rule through a slow or failing registry, an
//                       older worker, a worker with no projects of its own, a
//                       revisit and stalled requests (#1210 review).
//   new-chat-fails      a new chat on Desktop: the Runs-on row says "not set up
//                       · set up" (selectable), offline Laptop is blocked; the
//                       callout shows, Send reads "Set up & send", the setup
//                       fails and the reason shows with the draft kept.
import { runJourney } from './runner.mjs';
import { PROJECT, expect, gotoApp, isPhone, openNewChat, showSidebar, uniq, waitChat, withChatSetup } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

/**
 * Simulate three peer workers and the projects overview. Call before the
 * page loads. `failOn` names `<project_v2_id>:<install_id>` setups that fail.
 * `holdOverview` keeps every /projects/overview answer back until the case
 * calls `window.__releaseOverview()`, like a peer that is slow to answer.
 * `holdInstalls` does the same for the install registry until
 * `window.__releaseInstalls()` (a cold registry). `overviewStatus` answers the
 * overview with that error status while the peers stay in the registry (an
 * older worker that has approved peers). `noLocalProjects` leaves this
 * worker with no projects of its own, so every project is on a peer.
 * `installsStatus` answers the install registry with that error status.
 * `overviewFailFirst` answers the first overview request with a 500 at once
 * and holds the later ones (with `holdOverview`), like a peer that was down
 * on the first visit. `selfName` is this worker's name in the overview.
 * `holdDeadline` hands the Projects page's filter deadline to the case, which
 * passes it with `window.__passFilterDeadline()` (startFilterDeadline), so a
 * slow runner cannot reach it before the case measures.
 */
async function simulateWorkers(page, { overview404 = false, failOn = {}, holdOverview = false, holdInstalls = false, overviewStatus = 0, noLocalProjects = false, installsStatus = 0, overviewFailFirst = false, selfName = 'This worker', holdDeadline = false } = {}) {
	await page.addInitScript(
		({ overview404, failOn, holdOverview, holdInstalls, overviewStatus, noLocalProjects, installsStatus, overviewFailFirst, selfName, holdDeadline }) => {
			if (holdDeadline) {
				const passes = [];
				window.__projectsFilterDeadline = (pass) => passes.push(pass);
				window.__passFilterDeadline = () => { for (const pass of passes.splice(0)) pass(); };
			}
			const original = window.fetch.bind(window);
			const json = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });
			const pathOf = (input) => {
				try {
					return new URL(typeof input === 'string' ? input : input.url, location.href);
				} catch {
					return null;
				}
			};
			if (overview404) {
				window.fetch = async (input, init) => {
					const url = pathOf(input);
					if (url?.pathname === '/api/v1/projects/overview') return json({ detail: 'Not Found' }, 404);
					return original(input, init);
				};
				return;
			}
			let selfId = null;
			const peers = [
				{ install_id: 'studio', device_name: 'Studio', online: true },
				{ install_id: 'Desktop', device_name: 'Desktop', online: true },
				{ install_id: 'laptop', device_name: 'Laptop', online: false }
			];
			const workers = () => [
				{ install_id: selfId, device_name: selfName, is_self: true, online: true, approved: true },
				...peers.map((p) => ({ ...p, is_self: false, approved: true }))
			];
			const P = [
				{ id: 'pv2-sandbox', local: 'dev-sandbox', name: 'Dev sandbox', kind: 'git', remote: failOn['pv2-sandbox:Desktop']?.[0] === 'git_auth' ? 'git.example.com/team/dev-sandbox' : 'github.com/example/dev-sandbox',
					st: { self: 'ready', studio: 'ready', 'Desktop': 'missing', laptop: 'offline_missing' } },
				{ id: 'pv2-couch', local: null, name: 'couch-cash', kind: 'git', remote: 'github.com/example/couch-cash',
					st: { self: 'missing', studio: 'ready', 'Desktop': 'failed', laptop: 'offline_has' } }
			];
			if (noLocalProjects) for (const p of P) { p.local = null; p.st.self = 'missing'; }
			const setup = { 'pv2-couch:Desktop': { op_id: 'op-0', status: 'error', progress: null, error_code: 'network', error: "Desktop couldn't reach the repository." } };
			let ops = 0;
			window.__projectSetups = [];
			const overviewGate = new Promise((resolve) => { window.__releaseOverview = resolve; });
			const installsGate = new Promise((resolve) => { window.__releaseInstalls = resolve; });
			const key = (id) => (id === selfId ? 'self' : id);
			// A running setup moves at most one step per STEP_MS, however often the
			// page reads (one action can read the overview and the list several times).
			const STEP_MS = 700;
			const advance = () => {
				const now = Date.now();
				for (const p of P) for (const id of Object.keys(p.st)) {
					const s = setup[`${p.id}:${id}`];
					if (!s || p.st[id] !== 'setting_up') continue;
					if (s.status === 'queued') { s.status = 'running'; s.progress = 0; s.at = now; continue; }
					if (now - (s.at ?? 0) < STEP_MS) continue;
					s.at = now;
					const fail = failOn[`${p.id}:${id === 'self' ? 'self' : id}`];
					if (fail) { p.st[id] = 'failed'; Object.assign(s, { status: 'error', progress: null, error_code: fail[0], error: fail[1] }); continue; }
					s.progress = Math.min(100, s.progress + 50);
					if (s.progress >= 100) { p.st[id] = 'ready'; s.status = 'done'; }
				}
			};
			const row = (p, w, detail) => {
				const state = p.st[key(w.install_id)];
				const out = { ...w, state, setup: setup[`${p.id}:${key(w.install_id)}`] ?? null };
				if (detail) Object.assign(out, {
					folder: state === 'ready' || state === 'offline_has' ? `/workspace/${p.name}` : null,
					suggested_folder: `/workspace/${p.name}`, branch: state === 'ready' ? 'main' : null,
					dirty: false, changed_files: 0, last_seen: new Date().toISOString()
				});
				return out;
			};
			window.fetch = async (input, init) => {
				const url = pathOf(input);
				const path = url?.pathname ?? '';
				const method = (init?.method || (typeof input === 'object' && input.method) || 'GET').toUpperCase();
				if (noLocalProjects && path === '/api/v1/projects' && method === 'GET') return json([]);
				if (path === '/api/v1/cluster/installs' && method === 'GET') {
					if (holdInstalls) await installsGate;
					window.__installsAnswers = (window.__installsAnswers ?? 0) + 1;
					if (installsStatus) return json({ detail: 'Internal Server Error' }, installsStatus);
					const res = await original(input, init);
					const body = await res.clone().json().catch(() => null);
					const self = body?.installs?.find((i) => i.is_self);
					if (!self) return res;
					selfId = self.id;
					return json({
						...body,
						installs: [self, ...peers.map((p) => ({ ...self, id: p.install_id, device_id: p.install_id, legacy_instance_id: null, device_name: p.device_name, is_self: false, online: p.online, approved: true }))]
					});
				}
				if (!selfId && path.startsWith('/api/v1/projects/')) {
					// The overview names this worker by its install id: learn it first.
					const res = await original('/api/v1/cluster/installs', { credentials: 'include' }).catch(() => null);
					const body = await res?.json().catch(() => null);
					selfId = body?.installs?.find((i) => i.is_self)?.id ?? 'self-install';
				}
				if (path === '/api/v1/projects/overview' && method === 'GET') {
					if (overviewFailFirst && !window.__overviewFailed) {
						window.__overviewFailed = true;
						window.__overviewAnswers = (window.__overviewAnswers ?? 0) + 1;
						return json({ detail: 'Internal Server Error' }, 500);
					}
					if (holdOverview) await overviewGate;
					window.__overviewAnswers = (window.__overviewAnswers ?? 0) + 1;
					if (overviewStatus) return json({ detail: 'Not Found' }, overviewStatus);
					advance();
					return json({ projects: P.map((p) => ({ project_v2_id: p.id, local_project_id: p.local, name: p.name, kind: p.kind, remote: p.remote, default_branch: 'main', session_count: 1, workers: workers().map((w) => row(p, w, false)) })) });
				}
				if (path === '/api/v1/projects/workers' && method === 'GET') {
					advance();
					const id = url.searchParams.get('project_v2_id');
					const lid = url.searchParams.get('project_id');
					const p = P.find((x) => x.id === id || (lid && x.local === lid));
					// A local project the simulated overview leaves out (the seed's other
					// project): this worker answers by its local id, as a real one does.
					if (!p && lid) return original(input, init);
					if (!p) return json({ detail: 'Project not found' }, 404);
					return json({ project_v2_id: p.id, name: p.name, kind: p.kind, remote: p.remote, default_folder: p.name, workers: workers().map((w) => row(p, w, true)) });
				}
				if (path === '/api/v1/projects/setup' && method === 'POST') {
					const body = JSON.parse(init.body);
					window.__projectSetups.push(body);
					const p = P.find((x) => x.id === body.project_v2_id || (body.project_id && x.local === body.project_id));
					const k = key(body.install_id);
					const op = `op-${++ops}`;
					if (!p) return json({ op_id: op, install_id: body.install_id, status: 'queued' }, 202);
					const peer = peers.find((x) => x.install_id === body.install_id);
					if (peer && !peer.online) {
						p.st[k] = 'queued_offline';
						setup[`${p.id}:${k}`] = { op_id: op, status: 'queued_offline', progress: null };
						return json({ op_id: op, install_id: body.install_id, status: 'queued_offline' }, 202);
					}
					p.st[k] = 'setting_up';
					setup[`${p.id}:${k}`] = { op_id: op, status: 'queued', progress: null };
					return json({ op_id: op, install_id: body.install_id, status: 'queued' }, 202);
				}
				if (/^\/api\/v1\/projects\/setup\/[^/]+\/cancel$/.test(path) && method === 'POST') return json({ status: 'cancelled' });
				return original(input, init);
			};
		},
		{ overview404, failOn, holdOverview, holdInstalls, overviewStatus, noLocalProjects, installsStatus, overviewFailFirst, selfName, holdDeadline }
	);
}

/** Open the Projects page from the workspace rail (the drawer on a phone). */
async function openProjects(page, variant) {
	if (isPhone(variant)) await showSidebar(page);
	await page.getByRole('navigation', { name: 'Workspace' }).getByRole('button', { name: 'Projects', exact: true }).click();
	// K1 moves the phone title/create action into the top bar, without a list heading.
	await page.locator('[data-view-shell="Projects"]').filter({ visible: true }).waitFor({ timeout: 30_000 });
	await page.getByRole('button', { name: 'New project', exact: true }).filter({ visible: true }).waitFor();
}

const projectRow = (page, name) => page.getByRole('button', { name: new RegExp(`^Open ${name}( \\(|$)`) });

await runJourney({
	name: 'project-workers',
	// Rendering and polling, not a streaming race: one throttle is enough.
	throttles: ['fast'],
	cases: [
		{
			name: 'master-detail',
			async setup(ctx) { await gotoApp(ctx.page, ctx.status); },
			async act({ page, mark, variant }) {
				await mark('open Projects master/detail');
				await openProjects(page, variant);
				if (isPhone(variant)) {
					expect(await projectRow(page, PROJECT).isVisible(), 'phone starts on the project list');
				} else {
					await page.getByRole('heading', { level: 2 }).filter({ hasText: /^Dev / }).waitFor();
					expect(await projectRow(page, PROJECT).isVisible(), 'desktop detail keeps the project list visible');
				}
				await projectRow(page, PROJECT).click();
				await page.getByRole('heading', { level: 2, name: PROJECT, exact: true }).waitFor();
				await mark('open Resources > Memory and create or edit project instructions');
				await page.getByRole('tab', { name: 'Resources', exact: true }).click();
				// One switch at every width: MCP, Agents, Hooks, Memory.
				await page.locator('[data-ui-project-resources]').getByRole('button', { name: /^Memory( |$)/ }).click();
				const memory = page.getByRole('region', { name: 'Project memory', exact: true });
				await memory.waitFor();
				const create = memory.getByRole('button', { name: 'Create', exact: true });
				if (await create.count()) await create.click();
				else await memory.getByRole('button', { name: 'Edit', exact: true }).click();
				const text = 'Keep changes focused and run the affected tests.';
				await memory.getByRole('textbox', { name: 'Edit Project memory' }).fill(text);
				await memory.getByRole('button', { name: 'Save', exact: true }).click();
				await memory.getByRole('button', { name: text, exact: true }).waitFor();
				await mark('verify saved project memory through its read API');
				const files = await page.evaluate(async () => (await fetch('/api/v1/projects/dev-sandbox/memory')).json());
				expect(files.find(f => f.location === 'project')?.content === text, 'the UI saved the project memory on the worker');
				if (isPhone(variant)) {
					await mark('Back returns to Projects without opening the drawer');
					await page.getByRole('button', { name: 'Back to Projects', exact: true }).click();
					await projectRow(page, PROJECT).waitFor();
				}
				await mark('New project launches the shared modal');
				await page.getByRole('button', { name: 'New project', exact: true }).click();
				await page.getByRole('dialog').waitFor();
				await page.keyboard.press('Escape');
			}
		},
		{
			name: 'row-sets-up',
			viewports: ['desktop'],
			throttles: ['fast'],
			async setup(ctx) {
				await simulateWorkers(ctx.page);
				await gotoApp(ctx.page, ctx.status);
			},
			async act({ page, mark, variant }) {
				await mark('open Projects');
				await openProjects(page, variant);
				await page.locator('[data-ui-projects="overview"]').waitFor({ timeout: 30_000 });
				if (!isPhone(variant)) expect(await page.getByRole('group', { name: 'Show projects' }).isVisible(), 'the All workers / On this worker filter shows');
				await projectRow(page, PROJECT).click();
				const item = (id) => page.locator('.pw-item').filter({ has: page.locator(`[id="pw-row-${id}"]`) });
				await item('studio').waitFor({ timeout: 20_000 });
				expect((await item('Desktop').getAttribute('data-worker-state')) === 'missing', 'Desktop starts without the project');

				await mark("Desktop's row opens its details under it; Set up there");
				await page.locator('#pw-row-Desktop').click();
				const card = page.locator('#pw-card-Desktop');
				await card.waitFor();
				expect((await page.locator('.pw-card').count()) === 1, 'one worker is open at a time');
				await card.getByRole('button', { name: /^Set up / }).first().click();
				await item('Desktop').locator('.pw-status--busy').waitFor({ timeout: 10_000 });
				const started = await page.evaluate(() => window.__projectSetups.map((s) => s.install_id));
				expect(started.length === 1 && started[0] === 'Desktop', `one setup started on Desktop, got ${JSON.stringify(started)}`);
				// The 2 s poll carries it to ready.
				await page.locator('.pw-item[data-worker-state="ready"]').filter({ has: page.locator('#pw-row-Desktop') }).waitFor({ timeout: 20_000 });
				await page.waitForTimeout(1500);
			}
		},
		...[
			{ name: 'new-chat-fails', code: 'network', reason: "Desktop couldn't reach the repository." },
			{ name: 'git-access', code: 'git_auth', reason: 'This worker has no access to the repository.' }
		].map(({ name, code, reason }) => ({
			name,
			viewports: ['desktop'],
			throttles: ['fast'],
			async setup(ctx) {
				await simulateWorkers(ctx.page, { failOn: { 'pv2-sandbox:Desktop': [code, reason] } });
				await openNewChat(ctx, { project: PROJECT });
			},
			async act({ page, mark, variant }) {
				const hero = page.getByRole('region', { name: 'New chat' });
				await mark('open Runs on');
				await withChatSetup(page, async () => {
					// With a project, the Setup sheet uses the runner chip's name for the same control.
					await hero.getByRole('button', { name: /^(Runs on |Runner: )/ }).click();
					const menu = page.getByRole('menu', { name: /^(Where this session runs|Runner selection)$/ });
					const pop = menu.getByRole('menuitemradio', { name: 'Desktop not set up · set up' });
					await pop.waitFor({ timeout: 20_000 });
					expect(!(await pop.isDisabled()), 'a worker without the project stays selectable');
					expect(await menu.getByRole('menuitemradio', { name: 'Laptop offline' }).isDisabled(), 'an offline worker is blocked');

					await mark('pick Desktop');
					await pop.click();
					await page.locator('[data-ui-setup="needed"]').waitFor({ state: 'attached', timeout: 20_000 });
				});

				const text = `Summarise the README ${uniq()}`;
				const box = page.getByRole('textbox', { name: 'Message' });
				await box.click();
				await box.fill(text);
				await mark('Set up & send');
				await page.getByRole('button', { name: 'Set up & send' }).click();
				await page.locator('[data-ui-setup="failed"]').waitFor({ timeout: 20_000 });
				await page.getByText(reason).waitFor();
				await waitChat(page, { surface: 'new' });
				const kept = (await box.innerText()).trim();
				expect(kept === text, `the draft is kept after a failed setup, got ${JSON.stringify(kept)}`);
				await page.waitForTimeout(1500);
				if (code === 'git_auth') {
					await page.getByText('On Desktop, open Settings → Integrations → Git.', { exact: true }).waitFor();
					await mark('check the same failed setup in Workers');
					await openProjects(page, variant);
					await projectRow(page, PROJECT).click();
					await page.locator('#pw-row-Desktop').click();
					const card = page.locator('#pw-card-Desktop');
					await card.getByRole('button', { name: 'Set up Git access on Desktop' }).click();
					await card.getByText(/Settings → Integrations → Git and set up access/).waitFor();
				}
			},
			allow: [
				{
					kind: 'failed_requests',
					status: 500,
					url: /\/git\/status(\?|$)/,
					reason: 'the simulated peers make the branch badge ask for git status across a worker network this single dev instance never joined ("This worker has not joined a network"); the badge is outside this journey'
				},
				{
					kind: 'errors',
					message: /Failed to load git repository: .*not joined a network/,
					reason: 'the console line of that same git status refusal (simulated peers on a single dev instance)'
				}
			]
		}))
	],
	allow: [...DEV_INSTANCE_NOISE]
});
