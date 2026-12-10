// The always-on agent (#2261) simulated in the page for UI journeys.
//
// The journeys of a CI shard share one dev instance, and a real agent leaves
// set-aside state behind even once retired: a live one would add a row above every later
// journey's lanes and take the start entry out of every Runs on menu. So the
// page sees an agent instead: `GET /api/v1/owner/agent` answers with one whose
// conversation is a seeded chat, and `deliverAgentPost` appends a post to that
// chat's open event feed as the server would send it (a `system.note` frame
// with subtype `agent_post`). Everything else (the sidebar, the chat, the
// reducer, the card) is the real app. `DELETE /api/v1/owner/agent` retires the
// simulated agent, after which the page sees none. In the page, not page.route: the built
// app's service worker makes the requests page.route would see.
import { seededChatId } from './app.mjs';

export const AGENT_NAME = 'Journey agent';

/**
 * Make the page see an owner agent whose conversation is seeded chat
 * `conversation`. Call before the page loads.
 */
export async function simulateOwnerAgent(page, status, { conversation, waiting = 0, state = 'idle' }) {
	const id = seededChatId(status, conversation);
	await page.addInitScript(
		({ id, name, waiting, state }) => {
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
				status: state, waiting_count: waiting
			};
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
			window.fetch = async (input, init) => {
				const method = (init?.method || (typeof input === 'object' && input.method) || 'GET').toUpperCase();
				const path = pathOf(input);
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
		{ id, name: AGENT_NAME, waiting, state }
	);
	return id;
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
