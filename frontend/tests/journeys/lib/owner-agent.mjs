// The always-on agent (#2261) simulated in the page for UI journeys.
//
// The journeys of a CI shard share one dev instance, and a real agent leaves
// set-aside state behind even once retired: a live one would add a row above every later
// journey's lanes and take the start entry out of every Runs on menu. So the
// page sees an agent instead: `GET /api/v1/owner/agent` answers with one whose
// conversation is a seeded chat, and `deliverAgentPost` appends a post to that
// chat's open event feed as the server would send it (a `system.note` frame
// with subtype `agent_post`). Everything else (the sidebar, the chat, the
// reducer, the card) is the real app. `PATCH /api/v1/owner/agent` renames the
// simulated agent, and `DELETE` retires it, after which the page sees none. In the page, not page.route: the built
// app's service worker makes the requests page.route would see.
import { seededChatId } from './app.mjs';

export const AGENT_NAME = 'Journey agent';

/**
 * Make the page see an owner agent whose conversation is seeded chat
 * `conversation`, or the chat `conversationId`. Call before the page loads.
 *
 * `waiting` is the count of actions waiting for the owner; `needsReply` says a
 * post waits for the owner's answer. `setSimulatedAgent` changes either later.
 *
 * `actions` (optional): the agent's pending actions, answered by the actions
 * API in the page (`GET .../owner/agent/actions`, `POST .../{id}/decide`) the
 * way the server answers it: a decision needs the row's current hash, an
 * approval with an edit sends the edited body. Each decision is recorded in
 * `window.__agentDecisions`. Without it those calls reach the real server.
 */
export async function simulateOwnerAgent(page, status, { conversation, conversationId = null, waiting = 0, needsReply = false, state = 'idle', actions = null }) {
	const id = conversationId ?? seededChatId(status, conversation);
	await page.addInitScript(
		({ id, name, waiting, needsReply, state, actions }) => {
			const original = window.fetch.bind(window);
			const encoder = new TextEncoder();
			window.__agentFeeds = [];
			const pathOf = (input) => {
				try {
					return new URL(typeof input === 'string' ? input : input.url, location.href).pathname;
				} catch {
					return '';
				}
			};
			const agent = {
				id: 'journey-agent', name, conversation_session_id: id, home_device_id: null,
				status: state, waiting_count: waiting, needs_reply: needsReply
			};
			window.__simulatedAgent = agent;
			window.__deliverAgentPost = (event) => {
				// No `id:` line: the feed's resume cursor stays on the real log.
				const frame = encoder.encode(`event: system.note\ndata: ${JSON.stringify(event)}\n\n`);
				for (const feed of window.__agentFeeds) {
					try {
						feed.enqueue(frame);
					} catch {
						/* a closed feed was replaced by a newer one */
					}
				}
				return window.__agentFeeds.length;
			};
			const json = (body, status = 200) =>
				new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });
			const rows = actions ? new Map(actions.map((a) => [a.id, structuredClone(a)])) : null;
			window.__agentDecisions = [];
			const NEEDS_OWNER = ['waiting', 'handed', 'unsure'];
			const OPEN = [...NEEDS_OWNER, 'approved', 'executing'];
			const listActions = (input) => {
				const q = new URL(typeof input === 'string' ? input : input.url, location.href).searchParams;
				const ids = q.get('ids')?.split(',');
				const want = q.get('state') === 'needs_owner' ? NEEDS_OWNER : q.get('state') === 'open' ? OPEN : null;
				const list = [...rows.values()]
					.filter((a) => (!ids || ids.includes(a.id)) && (!want || want.includes(a.status)))
					.sort((a, b) => b.created_at.localeCompare(a.created_at));
				return json({ agent_id: 'journey-agent', actions: list, remote: false });
			};
			const decideAction = (actionId, body) => {
				const row = rows.get(actionId);
				if (!row) return json({ detail: { code: 'not_found', message: 'That action does not exist.', action: null } }, 404);
				window.__agentDecisions.push({ id: actionId, ...body });
				const refuse = (code, message) => json({ detail: { code, message, action: row } }, 409);
				if (body.expected_hash !== row.payload_hash) return refuse('needs_card', 'This changed since you saw it.');
				const allowed = row.status === 'handed' ? ['done', 'dismiss']
					: row.status === 'waiting' ? ['approve', 'skip'] : row.status === 'unsure' ? ['done', 'dismiss', 'send_again'] : [];
				if (!allowed.includes(body.decision)) return refuse('refused', 'That decision does not fit this action now.');
				// As the server: a send again names the attempt count its card showed.
				if (body.decision === 'send_again' && body.expected_attempts !== (row.attempts ?? 0))
					return refuse('needs_card', 'This was already sent again since that card was shown; look at it again.');
				const now = new Date().toISOString();
				Object.assign(row, { decision: body.decision, decided_via: 'app', decided_at: now, updated_at: now });
				if (body.decision === 'approve') {
					if (body.edited_payload) {
						row.original_payload = row.payload;
						row.payload = body.edited_payload;
						row.card = { ...row.card, body: body.edited_payload.body };
						row.payload_hash = 'e'.repeat(64);
						row.edited = true;
					}
					// The app's executor sends it at once here.
					Object.assign(row, { status: 'done', executed_at: now, attempts: 1 });
				} else if (body.decision === 'send_again') {
					row.status = 'approved';
				} else {
					row.status = body.decision === 'done' ? 'done' : 'skipped';
				}
				return json({ action: row, already: false });
			};
			window.fetch = async (input, init) => {
				const method = (init?.method || (typeof input === 'object' && input.method) || 'GET').toUpperCase();
				const path = pathOf(input);
				if (method === 'PUT' && path === `/api/v1/sessions/${id}/permission-mode`) {
					// Never change the shared seed if a click on the checked default regresses.
					window.__agentPermissionWrite = true;
					return json({ permission_mode: JSON.parse(init.body).permission_mode });
				}
				if (rows && path === '/api/v1/owner/agent/actions' && method === 'GET') return listActions(input);
				const decide = rows && method === 'POST' && path.match(/^\/api\/v1\/owner\/agent\/actions\/([^/]+)\/decide$/);
				if (decide) return decideAction(decodeURIComponent(decide[1]), JSON.parse(init?.body || '{}'));
				if (path === '/api/v1/owner/agent' && method === 'PATCH') {
					agent.name = JSON.parse(init.body).name;
					return json(agent);
				}
				if (path === '/api/v1/owner/agent' && (method === 'GET' || method === 'DELETE')) {
					// Retiring sets the simulated agent aside as the server would:
					// from then on the page sees no agent.
					const body = method === 'DELETE'
						? { retired: !window.__agentRetired }
						: (window.__agentRetired ? null : agent);
					if (method === 'DELETE') window.__agentRetired = true;
					return new Response(JSON.stringify(body), { status: 200, headers: { 'content-type': 'application/json' } });
				}
				const response = await original(input, init);
				if (path !== `/api/v1/sessions/${id}/events` || !response.ok || !response.body) return response;
				const reader = response.body.getReader();
				const body = new ReadableStream({
					start(controller) {
						window.__agentFeeds.push(controller);
					},
					async pull(controller) {
						const { value, done } = await reader.read();
						if (done) controller.close();
						else controller.enqueue(value);
					},
					cancel(reason) {
						return reader.cancel(reason);
					}
				});
				return new Response(body, { status: response.status, statusText: response.statusText, headers: response.headers });
			};
		},
		{ id, name: AGENT_NAME, waiting, needsReply, state, actions }
	);
	return id;
}

/** Change the simulated agent's answer (`waiting_count`, `needs_reply`, …) and have the page ask again now. */
export function setSimulatedAgent(page, change) {
	return page.evaluate((change) => {
		Object.assign(window.__simulatedAgent, change);
		document.dispatchEvent(new Event('visibilitychange'));
	}, change);
}

/** Append one agent post to the conversation's open feed; the number of feeds it reached. */
export function deliverAgentPost(page, conversationId, data, { seq = 1_000_000 } = {}) {
	const event = {
		type: 'system.note',
		subtype: 'agent_post',
		id: `agent-post:${data.post_id}`,
		// Past any real row, so the reducer never treats it as already seen;
		// posts delivered one after another each take the next `seq`.
		seq,
		session_id: conversationId,
		created_at: new Date().toISOString(),
		data
	};
	return page.evaluate((event) => window.__deliverAgentPost(event), event);
}

/** The pinned agent row (sidebar or phone drawer). */
export const agentRow = (sessions) => sessions.getByRole('button', { name: new RegExp(`^${AGENT_NAME}, `) });
