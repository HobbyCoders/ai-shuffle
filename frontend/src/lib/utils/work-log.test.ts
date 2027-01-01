/**
 * Behavior tests for the transcript's turn grouping and settled disclosures.
 */
import { describe, it, expect } from 'vitest';
import type { ChatMessage } from '$lib/stores/types';
import type { SwarmSnapshot } from './swarm';
import producer from './__fixtures__/agent-delivery-producer.json';
import { deriveUserTurnNavigationItems } from './transcript-navigation';
import { deriveStatus, needsYouCount, openSessionNeeds } from '$lib/components/layout/session-card-data';
import { initialState, reduce, releaseMessages, type WireEvent } from '$lib/stores/session/v2/reducer';
import { agentDelivery } from './agent-delivery';
import { createAgentMessageProjection } from './agent-message-projection';
import { longTurn } from '$lib/components/chat/test-fixtures/long-turn';
import {
	buildDisplayItems,
	buildTranscriptModel,
	createTranscriptModelBuilder,
	summarizeWork,
	summarizeWorkCompact,
	turnDurationMs,
	parkedSendTurnId,
	isProtectedProse,
	isProtectedRow,
	type DisplayItem,
	type WorkLogEntry
} from './work-log';

describe('streaming model reuse', () => {
	it('invalidates the fast path on options, session, Swarm and metadata changes', () => {
		const build = createTranscriptModelBuilder();
		const messages = [user('Question'), msg({type:'text',content:'Hello',streaming:true})];
		const options = {isStreaming:true, groupingEnabled:true, sessionId:'s1'};
		for (const patch of [{sessionId:'s2'}, {groupingEnabled:false}, {latestTurnUnsettled:false},
			{swarms:[{id:'workflow',session_id:'s1',tasks:[]} as unknown as SwarmSnapshot]}]) {
			const before = build(messages, options);
			const changed = {...options,...patch};
			const actual = build([...messages.slice(0,-1), {...messages.at(-1)!,content:'updated'}], changed);
			expect(actual).toEqual(buildTranscriptModel([...messages.slice(0,-1), {...messages.at(-1)!,content:'updated'}], changed));
			// The tail fast path never handles an options change. The per-turn
			// cache may still reuse an unchanged prompt row, except when the
			// session or grouping changes: those discard every cached turn.
			if ('sessionId' in patch || 'groupingEnabled' in patch) expect(actual.items[0]).not.toBe(before.items[0]);
			expect(actual.items.at(-1)).not.toBe(before.items.at(-1));
		}
		build(messages, options);
		const metadata = [...messages.slice(0,-1), {...messages.at(-1)!,metadata:{input_tokens:123}}];
		expect(build(metadata, options)).toEqual(buildTranscriptModel(metadata, options));
		expect(build(metadata, options).lastAssistantMetadata).toEqual({input_tokens:123});
	});
	it.each([{ seq: 9, epoch: 'one' }, { seq: 11, epoch: 'two' }])(
		'rebuilds when a stream rewinds or changes epoch: %o', patch => {
			const build = createTranscriptModelBuilder();
			const prompt = user('Question');
			const tail = msg({ type: 'text', content: 'Hello', streaming: true, seq: 10, epoch: 'one' });
			const options = { isStreaming: true, groupingEnabled: true };
			const before = build([prompt, tail], options);
			const next = [prompt, { ...tail, content: 'Updated', ...patch }];
			const after = build(next, options);
			expect(after.rewindEligible).not.toBe(before.rewindEligible);
			expect(after).toEqual(buildTranscriptModel(next, options));
		}
	);
	it('rebuilds for historical changes, metadata and settlement', () => {
		const build = createTranscriptModelBuilder();
		let messages = [user('Question'), tool(), msg({type:'text',content:'Hello',streaming:true})];
		let options = {isStreaming:true, groupingEnabled:true};
		build(messages, options);
		for (const patch of [{content:'changed'}, {metadata:{input_tokens:123}}, {streaming:false}]) {
			messages = messages.map((m,i) => i === 1 ? {...m,toolResult:'late result'} : i === 2 ? {...m,...patch} : m);
			expect(build(messages, options)).toEqual(buildTranscriptModel(messages, options));
		}
		options = {...options, isStreaming:false};
		expect(build(messages, options)).toEqual(buildTranscriptModel(messages, options));
	});
});

describe('incremental model reuse (#1282)', () => {
	let n = 0;
	const event = (type: string, fields: Record<string, unknown> = {}): WireEvent => {
		n += 1;
		return { type, id: `ev-${n}`, seq: n, session_id: 's1', created_at: new Date(Date.UTC(2026, 9, 11, 0, 0, n)).toISOString(), ...fields } as WireEvent;
	};
	/** Three settled turns with a worker each, then a parked fourth with a running worker. */
	function history() {
		const events: WireEvent[] = [];
		for (let t = 0; t < 4; t++) {
			events.push(event('turn.started', { turn_id: `turn-${t}` }));
			events.push(event('message.user', { content: `Prompt ${t}`, turn_id: `turn-${t}` }));
			for (let k = 0; k < 3; k++) {
				events.push(event('tool.use', { tool_use_id: `tu-${t}-${k}`, name: 'Read', input: { file_path: `/f${k}` } }));
				events.push(event('tool.result', { tool_use_id: `tu-${t}-${k}`, output: 'ok' }));
			}
			events.push(event('subagent.started', { task_id: `task-${t}`, description: `Worker ${t}` }));
			events.push(event('assistant.text_delta', { text: t % 2 ? `Answer ${t}\n\n![a](/api/a${t}.png) ![b](/api/b${t}.png)` : `Answer ${t}` }));
			if (t < 3) {
				events.push(event('subagent.completed', { task_id: `task-${t}`, result: 'done' }));
				events.push(event('turn.completed', {}));
			}
		}
		let state = initialState();
		for (const e of events) state = reduce(state, e);
		return state;
	}

	it('matches a fresh build after every mixed update, including option flips', () => {
		const build = createTranscriptModelBuilder();
		let state = history();
		let options: Parameters<typeof buildTranscriptModel>[1] = { isStreaming: false, latestTurnUnsettled: true, groupingEnabled: true, sessionId: 's1', runningToolIds: new Set(['task-3']) };
		const steps: Array<() => void> = [
			() => { state = reduce(state, event('subagent.progress', { task_id: 'task-3', kind: 'chunk', note: 'working' })); },
			() => { state = reduce(state, event('subagent.progress', { task_id: 'task-3', kind: 'tool_use', payload: { name: 'Read', tool_use_id: 'c1' } })); },
			// A late update on a settled turn's worker re-opens it.
			() => { state = reduce(state, event('subagent.progress', { task_id: 'task-1', kind: 'chunk', note: 'late' })); },
			() => { options = { ...options, runningToolIds: new Set(['task-3', 'task-1']) }; },
			() => { state = reduce(state, event('subagent.progress', { task_id: 'task-1', kind: 'tool_use', payload: { name: 'Bash', tool_use_id: 'c2' } })); },
			() => { state = reduce(state, event('tool.use', { tool_use_id: 'main-1', name: 'Grep', input: {} })); },
			() => { state = reduce(state, event('tool.result', { tool_use_id: 'main-1', output: 'hit' })); },
			() => { state = reduce(state, event('subagent.completed', { task_id: 'task-1', result: 'done' })); },
			() => { options = { ...options, runningToolIds: new Set(['task-3']) }; },
			() => { options = { ...options, groupingEnabled: false }; },
			() => { state = reduce(state, event('subagent.progress', { task_id: 'task-3', kind: 'chunk', note: 'more' })); },
			() => { options = { ...options, groupingEnabled: true }; },
			() => { state = reduce(state, event('subagent.completed', { task_id: 'task-3', result: 'all done' })); },
			() => { options = { ...options, latestTurnUnsettled: false, runningToolIds: new Set() }; },
			() => { state = reduce(state, event('message.user', { content: 'Next', turn_id: 'turn-4' })); },
			() => { options = { ...options, sessionId: 's2' }; },
		];
		expect(build(releaseMessages(state), options)).toEqual(buildTranscriptModel(state.messages, options));
		for (const step of steps) {
			step();
			expect(build(releaseMessages(state), options)).toEqual(buildTranscriptModel(state.messages, options));
		}
	});

	it('takes the full path when a card changes anything grouping reads', () => {
		const build = createTranscriptModelBuilder();
		const prompt = user('go', undefined, 't1');
		const card = subagent({ toolId: 'w1', agentStatus: 'running', turnId: 't1' });
		const answer = text('done');
		const options = { isStreaming: false, latestTurnUnsettled: false, groupingEnabled: true };
		build([prompt, card, answer], options);
		for (const patch of [{ metadata: { duration_ms: 5000 } }, { timestamp: '2026-10-11T00:00:00Z' }, { toolId: 'w2' }, { toolStatus: 'error' as const }]) {
			const next = [prompt, { ...card, ...patch, agentChildren: [{ id: 'c', type: 'text' as const, content: 'x' }] }, answer];
			expect(build(next, options)).toEqual(buildTranscriptModel(next, options));
		}
	});
});

let seq = 0;
function msg(over: Partial<ChatMessage>): ChatMessage {
	return {
		id: `m-${seq++}`,
		role: 'assistant',
		content: '',
		...over
	} as ChatMessage;
}

function user(content: string, timestamp?: string, turnId?: string): ChatMessage {
	return msg({ role: 'user', content, timestamp, turnId });
}

function tool(over: Partial<ChatMessage> = {}): ChatMessage {
	return msg({
		type: 'tool_use',
		toolName: 'Bash',
		toolStatus: 'complete',
		toolInput: { command: 'ls' },
		...over
	});
}

function text(content: string, timestamp?: string): ChatMessage {
	return msg({ type: 'text', content, timestamp });
}

/** A reply the user stopped, as the reducer leaves it. */
function stoppedText(content: string, timestamp?: string): ChatMessage {
	return msg({ type: 'text', content, timestamp, metadata: { stopped: true } });
}

function subagent(over: Partial<ChatMessage> = {}): ChatMessage {
	return msg({ type: 'subagent', agentName: 'General Purpose', agentStatus: 'completed', ...over });
}

function retryCard(systemData: Record<string, unknown> | undefined = undefined): ChatMessage {
	return msg({
		role: 'system',
		type: 'system',
		systemSubtype: 'provider_retry',
		content: 'Retrying…',
		...(systemData ? { systemData } : {})
	});
}

function workEntries(messages: ChatMessage[]): WorkLogEntry[] {
	return messages.map((message, index) => ({ message, index }));
}

function collapsedVisibleMessages(items: DisplayItem[]): ChatMessage[] {
	return items.flatMap((item) => {
		if (item.kind === 'message') return [item.message];
		if (item.kind === 'system_group') return item.messages;
		if (item.sequence.length > 0) {
			return item.sequence
				.filter((entry) => !entry.hiddenWhenCollapsed && !entry.foldsInRun)
				.map((entry) => entry.message);
		}
		return item.tail.map((entry) => entry.message);
	});
}

/** Settled folds only: a live turn is one work log in live mode, never settled. */
/**
 * Settled groups that draw a disclosure. A settled turn with nothing to fold
 * keeps its group (so settling never remounts its rows) but shows no fold.
 */
function settledFolds(items: DisplayItem[]) {
	return items.filter((item) => item.kind === 'work_log' && item.mode === 'settled'
		&& (item.sequence.some((entry) => entry.hiddenWhenCollapsed) || (item.gallery?.length ?? 0) > 1));
}

/** The live turn's one work log, or undefined when the turn emitted none. */
function liveLog(items: DisplayItem[]) {
	return items.find((item): item is Extract<DisplayItem, { kind: 'work_log' }> =>
		item.kind === 'work_log' && item.mode === 'live');
}

const SETTLED = { isStreaming: false, groupingEnabled: true };
const LIVE = { isStreaming: true, groupingEnabled: true };

describe('agent deliveries in settled work', () => {
	const peer = (sender = 'reviewer') => user(`[agent\x20message from='${sender}' — a message from another agent in this session, delivered once at this position; not part of the tool output, and not a new message when re-read from history]\nReview complete.\n[/agent\x20message]`);
	const receipt = () => msg({ role: 'system', type: 'system', systemSubtype: 'agent_message',
		systemData: { sender: 'tester', content: 'Tests pass.', delivery: 'delivered' } });
	const held = () => reduce(initialState(), {
		type: 'message.user', id: 'held', seq: 1, session_id: 'delivery-test',
		created_at: '2026-10-08T10:00:00Z', content: producer.prompts.promotion
	} as WireEvent).messages;

	it('folds both forms and reducer-produced held messages in their original order', () => {
		const prompt = user('Review the change');
		const deliveries = [receipt(), peer(), ...held()];
		const answer = text('All done');
		const messages = [prompt, tool({ toolName: 'Read' }), deliveries[0], tool(), ...deliveries.slice(1), answer];
		const items = buildDisplayItems(messages, SETTLED);
		expect(items.map(item => item.kind)).toEqual(['message', 'work_log']);
		expect(collapsedVisibleMessages(items)).toEqual([prompt, answer]);
		const group = items[1];
		if (group.kind !== 'work_log') throw new Error('expected work log');
		expect(group.sequence.map(entry => entry.message)).toEqual(messages.slice(1));
		expect(group.folded.map(entry => entry.message)).toEqual(messages.slice(1, -1));
		expect(group.summary).toBe('Read 1 file, ran 1 command, and got 4 agent messages');
		expect(group.compactSummary).toBe('Read 1 · Ran 1 · Msgs 4');
	});

	it.each([LIVE, { ...SETTLED, latestTurnUnsettled: true }, { ...SETTLED, groupingEnabled: false }])(
		'keeps deliveries visible while live/parked until prose follows, or when grouping is disabled (%j)', options => {
			const messages = [user('Review'), receipt(), peer(), ...held()];
			expect(collapsedVisibleMessages(buildDisplayItems(messages, options))).toEqual(messages);
		}
	);

	it.each([LIVE, { ...SETTLED, latestTurnUnsettled: true }])(
		'folds live deliveries into the run the agent\'s next prose ends (%j)', options => {
			const prompt = user('Review');
			const deliveries = [receipt(), peer(), ...held()];
			const done = text('Done');
			const items = buildDisplayItems([prompt, ...deliveries, done], options);
			expect(collapsedVisibleMessages(items)).toEqual([prompt, done]);
			expect(liveLog(items)!.runs!.map((run) => run.summary)).toEqual(['Got 4 agent messages']);
		}
	);

	it.each([receipt, peer, held])('folds an agent-initiated wake with no human prompt (%#)', make => {
		const deliveries = [make()].flat();
		const answer = text('Follow-up complete');
		const messages = [...deliveries, tool(), answer];
		const model = buildTranscriptModel(messages, SETTLED);
		expect(model.items).toHaveLength(1);
		expect(model.items[0].kind).toBe('work_log');
		expect(collapsedVisibleMessages(model.items)).toEqual([answer]);
		const group = model.items[0];
		if (group.kind !== 'work_log') throw new Error('expected work log');
		expect(group.sequence.map(entry => entry.message)).toEqual(messages);
		expect(group.key).toBe(`wl-turn-${deliveries[0].id}`);
		expect(model.latestUserTurnId).toBeNull();
		expect([...model.itemIndexByTurnId]).toEqual([]);
		expect(model.rewindEligible.every(eligible => !eligible)).toBe(true);
		// Live, the answer ends the run of deliveries and tools before it.
		expect(collapsedVisibleMessages(buildDisplayItems(messages, LIVE))).toEqual([answer]);
		// Before it, the finished tool is the latest call and keeps its line; the
		// deliveries, sent in for the reader, stay until prose ends the run.
		expect(collapsedVisibleMessages(buildDisplayItems(messages.slice(0, -1), LIVE))).toEqual(messages.slice(0, -1));
	});

	it('unsent rows have a restore action', () => {
		const messages = [user('again', undefined, 'first'),
			{...user('again', undefined, 'stopped'), metadata:{not_sent:true}, checkpointBacked:false},
			user('again', undefined, 'next')];
		const model = buildTranscriptModel(messages, SETTLED);
		expect(model.rewindEligible[1]).toBe(true);
	});
	it('is no human checkpoint and no turn to navigate to', () => {
		const delivery = { ...peer(), turnId: 'next', checkpointBacked: true, jsonlUuid: 'not-a-human-checkpoint' };
		const prompt = user('again', undefined, 'first');
		const next = user('again', undefined, 'next');
		const messages = [prompt, delivery, receipt(), ...held(), text('Done'), next, tool(), text('Done again')];
		const model = buildTranscriptModel(messages, SETTLED);
		expect(model.rewindEligible[1]).toBe(false);
		expect(model.rewindEligible[6]).toBe(true);
		expect(model.latestUserTurnId).toBe(next.id);
		expect([...model.itemIndexByTurnId.keys()]).toEqual([prompt.id, next.id]);
		expect(deriveUserTurnNavigationItems(messages).map(item => item.id)).toEqual([prompt.id, next.id]);
	});

	it.each(['idle_single', 'promotion', 'urgent_with_held'] as const)(
		'keeps a previous final answer outside the new idle wake fold (%s)', form => {
			let state = initialState();
			let seq = 0;
			const apply = (type: string, fields: Record<string, unknown> = {}) => {
				state = reduce(state, { type, id: `wake-${++seq}`, seq, session_id: 'wake-test',
					created_at: '2026-10-08T10:00:00Z', ...fields } as WireEvent);
			};
			apply('turn.started', { turn_id: 'human-turn', source: 'user' });
			apply('message.user', { turn_id: 'human-turn', content: 'Review' });
			apply('message.assistant', { content: 'Original final answer' });
			apply('turn.completed');
			apply('turn.started', { turn_id: 'idle-wake', source: form === 'promotion' ? 'promotion' : 'agent_message' });
			apply('message.user', { turn_id: 'idle-wake', content: producer.prompts[form] });
			const live = buildTranscriptModel(state.messages, LIVE);
			expect(collapsedVisibleMessages(live.items).some(m => m.content === 'Original final answer')).toBe(true);
			apply('message.assistant', { content: 'Wake final answer' });
			apply('turn.completed');
			const model = buildTranscriptModel(state.messages, SETTLED);
			expect(collapsedVisibleMessages(model.items).map(m => m.content)).toEqual([
				'Review', 'Original final answer', 'Wake final answer'
			]);
			const group = model.items.at(-1)!;
			if (group.kind !== 'work_log') throw new Error('expected wake work log');
			expect(group.folded).toHaveLength(form === 'idle_single' ? 1 : form === 'promotion' ? 2 : 3);
			expect(group.sequence.at(-1)?.message.content).toBe('Wake final answer');
			expect(model.latestUserTurnId).toBe(state.messages[0].id);
		});

	it.each([
		['live', 'idle_single'], ['parked', 'idle_single'],
		['live', 'promotion'], ['parked', 'promotion']
	] as const)('groups a %s peer wake (%s) according to recipient activity', (lifecycle, form) => {
		let state = initialState();
		let seq = 0;
		const apply = (type: string, fields: Record<string, unknown> = {}) => {
			state = reduce(state, { type, id: `ongoing-${++seq}`, seq, session_id: 'wake-test',
				created_at: '2026-10-08T10:00:00Z', ...fields } as WireEvent);
		};
		apply('turn.started', { turn_id: 'human-turn', source: 'user' });
		apply('message.user', { turn_id: 'human-turn', content: 'Review' });
		apply('message.assistant', { content: 'Waiting for agents' });
		if (lifecycle === 'parked') {
			apply('turn.completed');
			apply('turn.parked');
		}
		apply('turn.started', { turn_id: 'peer-wake', source: form === 'promotion' ? 'promotion' : 'agent_message' });
		apply('message.user', { turn_id: 'peer-wake', content: producer.prompts[form] });
		apply('message.assistant', { content: 'Final answer' });
		apply('turn.completed');
		const model = buildTranscriptModel(state.messages, SETTLED);
		if (lifecycle === 'parked') {
			expect(model.items.filter(item => item.kind === 'work_log')).toHaveLength(2);
			expect(collapsedVisibleMessages(model.items).map(m => m.content)).toEqual([
				'Review', 'Waiting for agents', 'Final answer'
			]);
		} else {
			expect(model.items.filter(item => item.kind === 'work_log')).toHaveLength(1);
			expect(collapsedVisibleMessages(model.items).map(m => m.content)).toEqual(['Review', 'Final answer']);
		}
	});
});

describe('Swarm workflow visibility', () => {
 it.each(['Swarm', 'mcp__fluid__Swarm'])('keeps %s outside settled work folds', (toolName) => {
  const workflow = tool({ toolName });
  const messages = [user('Review release'), tool(), workflow, text('Agents are working.')];
  expect(collapsedVisibleMessages(buildDisplayItems(messages, SETTLED))).toContain(workflow);
 });
});

describe('Swarm child deduplication', () => {
	const snapshot: SwarmSnapshot = {
		id: 'swarm-1', session_id: 'session-1', title: 'Review', status: 'running',
		created_at: '2026-09-07T10:00:00Z', updated_at: '2026-09-07T10:01:00Z',
		tasks: [{ id: 'review', title: 'Review', agent: 'General Purpose', depends_on: [], status: 'running',
			task_id: 'task-1', worker_session_id: 'worker-1' }]
	};
	const allRows = (items: DisplayItem[]) => items.flatMap((item) =>
		item.kind === 'work_log' ? item.sequence.map((entry) => entry.message)
			: item.kind === 'system_group' ? item.messages : [item.message]);

	it.each([LIVE, SETTLED, { ...SETTLED, groupingEnabled: false }])(
		'hides owned cards and Task/Agent rows, not standalone agents in mixed turns (%j)', (options) => {
			const workflow = tool({ toolName: 'mcp__fluid__Swarm', toolId: 'swarm-launch', toolResult: JSON.stringify({ swarm: snapshot }) });
			const children = [
				subagent({ toolId: 'task-1', agentStatus: 'running' }),
				subagent({ toolId: 'other-task', agentSessionId: 'worker-1', agentStatus: 'completed', agentLaunchToolUseId: 'child-launch' }),
				subagent({ toolId: 'early-worker', agentLaunchToolUseId: 'swarm-launch' }),
				tool({ toolName: 'Task', toolId: 'task-1', toolStatus: 'running' }),
				tool({ toolName: 'mcp__fluid__Agent', toolId: 'child-launch' }),
				msg({ type: 'tool_result', toolId: 'task-1', content: 'child done' })
			];
			const standalone = subagent({ toolId: 'standalone', agentLaunchToolUseId: 'standalone-launch' });
			const standaloneTool = tool({ toolName: 'Task', toolId: 'standalone-launch' });
			const messages = [user('Review'), standaloneTool, workflow, ...children, standalone, text('Done'), user('Review'), subagent()];
			const model = buildTranscriptModel(messages, { ...options, sessionId: snapshot.session_id });
			const rows = allRows(model.items);
			for (const child of children) expect(rows).not.toContain(child);
			expect(rows).toEqual(messages.filter((message) => !children.includes(message)));
			expect(model.items[model.itemIndexByTurnId.get(messages[messages.length - 2].id)!]).toMatchObject({ message: messages[messages.length - 2] });
			for (const item of model.items) {
				const entries = item.kind === 'work_log' ? [...item.sequence, ...item.folded, ...item.tail]
					: item.kind === 'message' ? [item] : item.messages.map((message, i) => ({ message, index: item.indices[i] }));
				for (const entry of entries) expect(messages[entry.index]).toBe(entry.message);
			}
		}
	);

	it('uses live/hydrated worker IDs before the Swarm tool result and keeps the raw transcript intact', () => {
		const workflow = tool({ toolName: 'Swarm', toolId: 'launch', toolStatus: 'running', toolInput: { tasks: snapshot.tasks } });
		const child = subagent({ toolId: 'unknown-task', agentSessionId: 'worker-1' });
		const messages = [user('Review'), workflow, child];
		expect(allRows(buildDisplayItems(messages, LIVE))).toContain(child);
		for (const status of ['running', 'completed'] as const) {
			const rows = allRows(buildDisplayItems(messages, { ...LIVE, sessionId: snapshot.session_id, swarms: [{ ...snapshot, status }] }));
			expect(rows).toEqual([messages[0], workflow]);
		}
		expect(messages).toContain(child);
	});

	it('uses the aggregate launch ID even with a truncated result and no snapshot yet', () => {
		const workflow = tool({ toolName: 'Swarm', toolId: 'launch', toolResult: '{"swarm":' });
		const child = subagent({ toolId: 'worker', agentLaunchToolUseId: 'launch' });
		const standalone = subagent({ toolId: 'independent', agentLaunchToolUseId: 'other-launch' });
		expect(allRows(buildDisplayItems([workflow, child, standalone], LIVE))).toEqual([workflow, standalone]);
	});

	it('does not infer ownership from task labels, malformed payloads, unrelated tools or other sessions', () => {
		const children = [subagent({ toolId: 'review', agentName: 'General Purpose' }), subagent({ toolId: 'task-1' }), subagent()];
		const unrelated = tool({ toolName: 'Bash', toolId: 'task-1' });
		for (const workflow of [
			tool({ toolName: 'Swarm', toolResult: '{"swarm":', toolInput: {} }),
			tool({ toolName: 'Swarm', toolResult: JSON.stringify({ ...snapshot, tasks: [{ task_id: 'task-1' }] }) }),
			tool({ toolName: 'SwarmStatus', toolResult: JSON.stringify(snapshot) }),
			tool({ toolName: 'Swarm', toolResult: JSON.stringify({ ...snapshot, session_id: 'other-session' }) })
		]) {
			const messages = [workflow, unrelated, ...children];
			expect(allRows(buildDisplayItems(messages, { ...LIVE, sessionId: snapshot.session_id,
				swarms: [{ ...snapshot, session_id: 'other-session' }] }))).toEqual(messages);
		}
		const workflow = tool({ toolName: 'Swarm', toolResult: JSON.stringify(snapshot) });
		expect(allRows(buildDisplayItems([workflow, unrelated, children[0]], LIVE))).toEqual([workflow, unrelated, children[0]]);
	});

	it('excludes duplicate results from settled group summaries and keeps original indices', () => {
		const workflow = tool({ toolName: 'Swarm', toolId: 'launch', toolResult: JSON.stringify(snapshot) });
		const read = tool({ toolName: 'Read', toolInput: { file_path: '/tmp/a' } });
		const standalone = tool({ toolName: 'Agent', toolId: 'independent' });
		const duplicate = tool({ toolName: 'Task', toolId: 'task-1' });
		const messages = [user('Review'), read, workflow, duplicate, subagent({ toolId: 'task-1' }), standalone, text('Done')];
		const work = buildDisplayItems(messages, SETTLED).find((item) => item.kind === 'work_log');
		expect(work?.kind).toBe('work_log');
		if (work?.kind !== 'work_log') return;
		expect(work.folded).toEqual([{ message: read, index: 1 }]);
		expect(work.summary).toBe('Read 1 file');
		// One short sentence fits a phone's row, so it is not condensed.
		expect(work.compactSummary).toBeNull();
		expect(work.sequence.map((entry) => entry.index)).toEqual([1, 2, 5, 6]);
	});
});

describe('buildDisplayItems — settled turns', () => {
	it('folds non-final commentary and routine work while keeping the final answer visible', () => {
		const messages = [
			user('do it'),
			tool(),
			tool(),
			text('progress so far'),
			tool(),
			tool(),
			text('done')
		];
		const items = buildDisplayItems(messages, SETTLED);

		expect(items.map((item) => item.kind)).toEqual(['message', 'work_log']);
		const fold = items[1];
		if (fold.kind !== 'work_log') throw new Error('expected a work_log');
		expect(fold.mode).toBe('settled');
		expect(fold.folded).toHaveLength(5);
		expect(fold.folded.some((entry) => entry.message.content === 'progress so far')).toBe(true);
		expect(fold.tail).toHaveLength(0);
		expect(fold.sequence.map((entry) => entry.message.content)).toEqual([
			'', '', 'progress so far', '', '', 'done'
		]);
		expect(collapsedVisibleMessages(items).at(-1)?.content).toBe('done');
	});

	it('normalizes the historical completed tool status at the presentation boundary', () => {
		const historical = tool({ toolStatus: 'completed' as never, streaming: false });
		const fold = buildDisplayItems([user('go'), historical, text('done')], SETTLED)
			.find((item) => item.kind === 'work_log');
		if (fold?.kind !== 'work_log') throw new Error('expected a work_log');
		expect(fold.folded.map((entry) => entry.message.id)).toContain(historical.id);
	});

	it('folds failures but never screenshots, running tools, or still-streaming reasoning', () => {
		const failed = tool({ toolStatus: 'error' });
		const screenshot = tool({ toolScreenshot: 'data:image/png;base64,x' });
		const running = tool({ toolStatus: 'running', streaming: true });
		const thinking = msg({ type: 'thinking', content: 'still reasoning', streaming: true });
		const items = buildDisplayItems(
			[user('go'), tool(), failed, screenshot, running, thinking, text('done')],
			SETTLED
		);
		const visible = collapsedVisibleMessages(items);
		expect(visible.some((item) => item.id === failed.id)).toBe(false);
		for (const message of [screenshot, running, thinking]) {
			expect(visible.some((item) => item.id === message.id)).toBe(true);
		}
	});

	it('keeps worker cards visible in every status (spec §3)', () => {
		const statuses = ['completed', 'error', 'stopped', 'running', 'pending'] as const;
		const cards = statuses.map((agentStatus) => subagent({ agentStatus }));
		const items = buildDisplayItems(
			[user('go'), tool({ toolName: 'Grep' }), ...cards, text('done')],
			SETTLED
		);
		const fold = items.find((item) => item.kind === 'work_log');
		if (fold?.kind !== 'work_log') throw new Error('expected a work_log');

		// The fold now describes the routine work only; the cards speak for themselves.
		expect(fold.summary).toBe('Searched code 1 time');
		for (const card of cards) {
			expect(fold.folded.map((entry) => entry.message.id)).not.toContain(card.id);
			expect(fold.sequence.find((entry) => entry.message.id === card.id)?.hiddenWhenCollapsed).toBe(false);
		}
		expect(collapsedVisibleMessages(items).filter((message) => message.type === 'subagent')).toEqual(cards);
	});

	it('never folds agent, todo, question, plan, or subagent surfaces', () => {
		const messages = [
			user('go'),
			tool(),
			msg({ type: 'subagent', agentName: 'General Purpose' }),
			tool({ toolName: 'TodoWrite' }),
			tool({ toolName: 'Task' }),
			tool({ toolName: 'Agent' }),
			tool({ toolName: 'AskUserQuestion' }),
			tool({ toolName: 'AskUser' }),
			text('done')
		];
		const visibleMessages = collapsedVisibleMessages(buildDisplayItems(messages, SETTLED));

		expect(visibleMessages.some((message) => message.type === 'subagent')).toBe(true);
		for (const name of ['TodoWrite', 'Task', 'Agent', 'AskUserQuestion', 'AskUser']) {
			expect(visibleMessages.some((message) => message.toolName === name)).toBe(true);
		}
	});

	it('folds Note tools into the work-log group instead of standalone rows', () => {
		const note = tool({ toolName: 'Note', toolInput: { action: 'add', text: 'step 1' } });
		const items = buildDisplayItems([user('go'), tool(), note, text('done')], SETTLED);
		const fold = items.find((item) => item.kind === 'work_log');
		if (fold?.kind !== 'work_log') throw new Error('expected a work_log');

		expect(fold.folded.map((entry) => entry.message.id)).toContain(note.id);
		expect(fold.sequence.find((entry) => entry.message.id === note.id)?.hiddenWhenCollapsed).toBe(true);
		expect(collapsedVisibleMessages(items).some((message) => message.id === note.id)).toBe(false);
		expect(fold.summary).toBe('Ran 1 command and took 1 note');
	});

	it('uses whole-turn duration and authoritative final metadata', () => {
		const messages = [
			user('go', '2026-08-19T10:00:00.000Z'),
			tool({ timestamp: '2026-08-19T10:00:30.000Z' }),
			text('done', '2026-08-19T10:02:14.000Z')
		];
		let fold = buildDisplayItems(messages, SETTLED).find((item) => item.kind === 'work_log');
		if (fold?.kind !== 'work_log') throw new Error('expected a work_log');
		expect(fold.durationLabel).toBe('Worked for 2m 14s');

		messages[2].metadata = { duration_ms: 9_000 };
		fold = buildDisplayItems(messages, SETTLED).find((item) => item.kind === 'work_log');
		if (fold?.kind !== 'work_log') throw new Error('expected a work_log');
		expect(fold.durationLabel).toBe('Worked for 9s');
	});

	it('anchors the duration at the turn start when a prompt is steered mid-turn', () => {
		// A message handed to a running turn carries THAT turn's id and lands
		// wherever the model received it — it must not re-anchor the fold.
		const messages = [
			user('go', '2026-08-19T10:00:00.000Z', 't1'),
			tool({ timestamp: '2026-08-19T10:00:30.000Z' }),
			user('also check the logs', '2026-08-19T10:02:46.000Z', 't1'),
			tool({ timestamp: '2026-08-19T10:02:48.000Z' }),
			text('done', '2026-08-19T10:02:52.000Z')
		];
		const folds = buildDisplayItems(messages, SETTLED).filter((item) => item.kind === 'work_log');

		// One turn, one fold: the steer does not cut it, the duration shows once
		// and the summary counts the whole turn.
		expect(folds).toHaveLength(1);
		expect(folds.map((fold) => fold.durationLabel)).toEqual(['Worked for 2m 52s']);
		expect(folds.map((fold) => fold.summary)).toEqual(['Ran 2 commands']);
		expect(folds[0].sequence.map((entry) => entry.message))
			.toEqual([messages[1], messages[2], messages[3], messages[4]]);
		// The steer is a protected row inside the sequence, in time order.
		expect(folds[0].sequence.filter((entry) => !entry.hiddenWhenCollapsed).map((entry) => entry.message))
			.toEqual([messages[2], messages[4]]);
		const model = buildTranscriptModel(messages, SETTLED);
		expect(model.items.map((item) => item.kind)).toEqual(['message', 'work_log']);
		expect(model.itemIndexByTurnId.get(messages[2].id!)).toBe(1);
		// The steered prompt still shows: it is the user talking, not folded work.
		const visible = collapsedVisibleMessages(buildDisplayItems(messages, SETTLED));
		expect(visible.filter((message) => message.role === 'user')).toHaveLength(2);
	});

	it('keeps the true span of an interrupted turn that received a steer', () => {
		const messages = [
			user('go', '2026-08-19T10:00:00.000Z', 't1'),
			tool({ timestamp: '2026-08-19T10:00:30.000Z' }),
			user('stop and summarize', '2026-08-19T10:02:46.000Z', 't1'),
			stoppedText('half an answer', '2026-08-19T10:02:52.000Z')
		];
		const fold = buildDisplayItems(messages, SETTLED).find((item) => item.kind === 'work_log');
		if (fold?.kind !== 'work_log') throw new Error('expected a work_log');

		expect(fold.durationLabel).toBe('You stopped after 2m 52s');
	});

	it('still opens a turn for a user message belonging to a different turn', () => {
		const messages = [
			user('first', '2026-08-19T10:00:00.000Z', 't1'),
			text('one', '2026-08-19T10:00:09.000Z'),
			user('second', '2026-08-19T10:01:00.000Z', 't2'),
			tool({ timestamp: '2026-08-19T10:01:02.000Z' }),
			text('two', '2026-08-19T10:01:39.000Z')
		];
		const folds = settledFolds(buildDisplayItems(messages, SETTLED));

		expect(folds).toHaveLength(1);
		if (folds[0].kind !== 'work_log') throw new Error('expected a work_log');
		expect(folds[0].durationLabel).toBe('Worked for 39s');
	});

	it('omits a settled retry card even from expanded work', () => {
		const settledRetry = retryCard({ settled: true, attempt: 3 });
		const items = buildDisplayItems([user('go'), tool(), settledRetry, text('done')], SETTLED);
		const fold = items.find((item) => item.kind === 'work_log');
		if (fold?.kind !== 'work_log') throw new Error('expected a work_log');

		expect(fold.folded.map((entry) => entry.message.id)).not.toContain(settledRetry.id);
		expect(fold.sequence.find((entry) => entry.message.id === settledRetry.id)).toBeUndefined();
		expect(collapsedVisibleMessages(items).some((message) => message.id === settledRetry.id))
			.toBe(false);
		expect(items.some((item) => item.kind === 'message' && item.message.id === settledRetry.id))
			.toBe(false);
	});

	it('keeps an exhausted retry card visible while it still owns the Retry button', () => {
		const exhausted = retryCard({ exhausted: true, attempt: 10 });
		const items = buildDisplayItems([user('go'), tool(), exhausted, text('done')], SETTLED);
		const fold = items.find((item) => item.kind === 'work_log');
		if (fold?.kind !== 'work_log') throw new Error('expected a work_log');

		expect(fold.folded.map((entry) => entry.message.id)).not.toContain(exhausted.id);
		expect(fold.sequence.find((entry) => entry.message.id === exhausted.id)?.hiddenWhenCollapsed)
			.toBe(false);
		expect(collapsedVisibleMessages(items).some((message) => message.id === exhausted.id)).toBe(true);
	});

	it('folds an exhausted retry card once it is superseded or recovered', () => {
		for (const outcome of [{ superseded: true }, { recovered: true }]) {
			const retired = retryCard({ exhausted: true, ...outcome });
			const items = buildDisplayItems([user('go'), tool(), retired, text('done')], SETTLED);
			const fold = items.find((item) => item.kind === 'work_log');
			if (fold?.kind !== 'work_log') throw new Error('expected a work_log');

			expect(fold.folded.map((entry) => entry.message.id)).toContain(retired.id);
			expect(collapsedVisibleMessages(items).some((message) => message.id === retired.id))
				.toBe(false);
		}
	});

	it('keeps a superseded rate-limit or server-error card that holds the failure as the turn\'s record', () => {
		for (const refusal of [
			{ cause: 'rate_limited', reason: 'HTTP 429' },
			{ cause: 'provider_error', reason: 'HTTP 500' },
			// In-stream retries spent, then a typed HTTP refusal ended the turn.
			{ cause: 'provider_error', reason: 'in-stream server_error', api_error_status: 429 },
		]) {
			const failed = retryCard({ exhausted: true, superseded: true, error: 'provider returned HTTP 500', ...refusal });
			const items = buildDisplayItems([user('go'), tool(), failed, user('next'), text('done')], SETTLED);
			expect(collapsedVisibleMessages(items).some((message) => message.id === failed.id)).toBe(true);
		}
		const recovered = retryCard({ exhausted: true, recovered: true, error: 'x', cause: 'rate_limited', reason: 'HTTP 429' });
		const items = buildDisplayItems([user('go'), tool(), recovered, text('done')], SETTLED);
		expect(collapsedVisibleMessages(items).some((message) => message.id === recovered.id)).toBe(false);
	});
});

describe('buildDisplayItems — live turn', () => {
	it('folds each completed tool as it finishes, leaving only the running one', () => {
		const messages = [user('go'), tool(), tool(), tool({ toolStatus: 'running', streaming: true })];
		const items = buildDisplayItems(messages, LIVE);
		expect(settledFolds(items)).toEqual([]);
		expect(collapsedVisibleMessages(items)).toEqual([messages[0], messages[3]]);
		expect(liveLog(items)!.runs!.map((run) => run.folded.map((entry) => entry.message)))
			.toEqual([[messages[1], messages[2]]]);
	});

	it('keeps live prose and streaming reasoning visible', () => {
		const prose = text('working on it');
		const thinking = msg({ type: 'thinking', content: 'active thought', streaming: true });
		const items = buildDisplayItems([user('go'), tool(), prose, thinking], LIVE);
		expect(collapsedVisibleMessages(items)).toContain(prose);
		expect(collapsedVisibleMessages(items)).toContain(thinking);
	});

	it('keeps the latest call on its own line after it finishes, until the next call replaces it', () => {
		const prompt = user('go');
		const first = tool({ toolStatus: 'running', streaming: true });
		const firstDone = { ...first, toolStatus: 'complete' as const, streaming: false };
		const thought = msg({ type: 'thinking', content: 'next step', streaming: false });
		const second = tool({ toolStatus: 'running', streaming: true });
		// Running: the call shows and nothing is folded yet.
		expect(collapsedVisibleMessages(buildDisplayItems([prompt, first], LIVE))).toEqual([prompt, first]);
		// Finished: it stays on screen rather than folding straight away.
		expect(collapsedVisibleMessages(buildDisplayItems([prompt, firstDone], LIVE))).toEqual([prompt, firstDone]);
		// Thinking after it folds, but does not take the call's place.
		const thinking = buildDisplayItems([prompt, firstDone, thought], LIVE);
		expect(collapsedVisibleMessages(thinking)).toEqual([prompt, firstDone]);
		expect(liveLog(thinking)!.runs!.map((run) => run.folded.map((entry) => entry.message))).toEqual([[thought]]);
		// The next call arrives: the finished one folds and the new one takes the line.
		const replaced = buildDisplayItems([prompt, firstDone, thought, second], LIVE);
		expect(collapsedVisibleMessages(replaced)).toEqual([prompt, second]);
		expect(liveLog(replaced)!.runs!.map((run) => run.folded.map((entry) => entry.message))).toEqual([[firstDone, thought]]);
	});

	it('shows a streaming code-mode cell as the live tail instead of going silent', () => {
		const cell = tool({ toolName: 'run_python', toolStatus: 'running', streaming: true });
		// A turn whose only work is the streaming cell keeps the cell itself visible.
		const lone = buildDisplayItems([user('go'), cell], LIVE);
		expect(collapsedVisibleMessages(lone)).toContain(cell);

		// Once the cell executes inner calls, only those calls need visible rows.
		const executing = tool({ toolName: 'run_python', toolStatus: 'running', streaming: false });
		const inner = tool({ toolName: 'Read', toolStatus: 'running', streaming: true });
		const prompt = user('go');
		const items = buildDisplayItems([prompt, executing, inner], LIVE);
		expect(settledFolds(items)).toEqual([]);
		expect(collapsedVisibleMessages(items)).toEqual([prompt, inner]);
	});

	it('never lets a still-streaming cell mask the long-running tool it dispatched', () => {
		// The cell's input finished streaming but its result is minutes away while
		// the video generation inside it runs. The visible row must be the real
		// work — never the enclosing Python cell.
		const cell = tool({ toolName: 'run_python', toolStatus: 'running', streaming: true });
		const video = tool({ toolName: 'mcp__builtins__generateVideo', toolStatus: 'running', streaming: true });
		const items = buildDisplayItems([user('go'), cell, video], LIVE);
		const visible = collapsedVisibleMessages(items);
		expect(visible.some((m) => m.id === video.id)).toBe(true);
		expect(visible.some((m) => m.id === cell.id)).toBe(false);
	});

	it('settles earlier turns while the final turn streams', () => {
		const messages = [user('one'), tool(), text('answer'), user('two'), tool({ toolStatus: 'running' })];
		const folds = buildDisplayItems(messages, LIVE).filter((item) => item.kind === 'work_log');
		expect(folds.map((fold) => fold.kind === 'work_log' && fold.mode)).toEqual(['settled', 'live']);
	});
	it('folds live work behind each completed prose, then folds once after the final response', () => {
		const messages = [
			user('go'), tool(), tool(), text('progress'),
			msg({ type: 'thinking', content: 'reasoning', streaming: false }),
			msg({ role: 'system', type: 'system', systemSubtype: 'hook_started' }),
			msg({ role: 'system', type: 'system', systemSubtype: 'hook_response' }),
			tool(), tool(), text('done')
		];
		// Check every arrival, including final prose before turn.completed.
		for (let length = 1; length <= messages.length; length++) {
			const prefix = messages.slice(0, length);
			const live = buildDisplayItems(prefix, LIVE);
			expect(settledFolds(live)).toEqual([]);
			// The prompt and the latest prose stay on screen, and so does the
			// newest call after that prose; the rest of the routine work folds.
			const latest = prefix.findLastIndex((m) => m.type === 'text');
			const lastCall = prefix.findLastIndex((m) => m.type === 'tool_use');
			const expected = [prefix[0], ...(latest < 0 ? [] : [prefix[latest]]), ...(lastCall > latest ? [prefix[lastCall]] : [])];
			expect(collapsedVisibleMessages(live)).toEqual(expected);
		}
		const settled = buildDisplayItems(messages, SETTLED);
		expect(settled.filter((item) => item.kind === 'work_log')).toHaveLength(1);
		expect(collapsedVisibleMessages(settled)).toEqual([messages[0], messages.at(-1)]);
	});

});

describe('provider retries from wire events', () => {
	it.each([true, false])('hides automatic retries with grouping=%s but keeps terminal errors', (groupingEnabled) => {
		let state = initialState();
		let seq = 0;
		const apply = (type: string, fields: Record<string, unknown> = {}) => {
			state = reduce(state, {
				type, id: `retry-event-${++seq}`, seq, session_id: 'retry-test',
				created_at: '2026-09-11T10:00:00Z', ...fields
			} as WireEvent);
			return buildDisplayItems(state.messages, { isStreaming: state.isStreaming, groupingEnabled });
		};
		apply('message.user', { content: 'go', turn_id: 'turn-1' });
		apply('turn.started', { turn_id: 'turn-1' });
		const retry = (attempt: number) => apply('system.note', {
			subtype: 'provider_retry',
			data: { attempt, max_attempts: 10, reason: 'empty response from provider', delay_seconds: 1 }
		});
		expect(retry(1)).toHaveLength(1);
		expect(retry(2)).toHaveLength(1);
		expect(state.messages.some((m) => m.systemSubtype === 'provider_retry')).toBe(true);
		apply('assistant.text_delta', { text: 'Done.' });
		const completed = apply('turn.completed');
		expect(completed).toHaveLength(2);
		expect(collapsedVisibleMessages(completed).map((m) => m.content)).toEqual(['go', 'Done.']);
		// Reload uses the same retained messages, with no retry-only disclosure.
		expect(buildDisplayItems(structuredClone(state.messages), { isStreaming: false, groupingEnabled }))
			.toEqual(completed);

		apply('message.user', { content: 'again', turn_id: 'turn-2' });
		apply('turn.started', { turn_id: 'turn-2' });
		retry(10);
		const failed = apply('turn.aborted', { reason: 'error', message: 'empty response, giving up' });
		expect(collapsedVisibleMessages(failed).some((m) => m.systemData?.exhausted === true)).toBe(true);
	});
});

describe('work folds from wire events', () => {
	it('waits for turn completion rather than each assistant text segment', () => {
		let state = initialState();
		let seq = 0;
		const events: Array<[string, Record<string, unknown>]> = [
			['message.user', { content: 'Check two files', turn_id: 'turn-1' }],
			['turn.started', { turn_id: 'turn-1' }],
			['assistant.text_delta', { text: 'Checking the first file.' }],
			['tool.use', { tool_use_id: 'read-1', name: 'Read', input: { file_path: 'one.txt' } }],
			['tool.result', { tool_use_id: 'read-1', content_preview: 'one', is_error: false }],
			['message.user', { content: 'Also check the second file', turn_id: 'turn-1' }],
			['message.user', { content: 'And summarize it', turn_id: 'turn-1' }],
			['assistant.text_delta', { text: 'Now the second file.' }],
			['tool.use', { tool_use_id: 'read-2', name: 'Read', input: { file_path: 'two.txt' } }],
			['tool.result', { tool_use_id: 'read-2', content_preview: 'two', is_error: false }],
			['assistant.text_delta', { text: 'Both files checked.' }]
		];
		const apply = (type: string, fields: Record<string, unknown> = {}) => {
			const event: WireEvent = {
				type, id: `event-${++seq}`, seq, session_id: 'work-fold-test',
				created_at: '2026-09-10T10:00:00Z', ...fields
			};
			state = reduce(state, event);
			return buildDisplayItems(state.messages, {
				isStreaming: state.isStreaming,
				latestTurnUnsettled: state.isStreaming || Boolean(state.liveTurnId),
				groupingEnabled: true
			});
		};
		for (const [type, fields] of events) {
			const items = apply(type, fields);
			expect(settledFolds(items)).toEqual([]);
			// Every prompt and the latest prose stay; earlier work folds per run.
			const visible = collapsedVisibleMessages(items);
			for (const m of state.messages.filter((m) => m.role === 'user')) expect(visible).toContain(m);
			const latestProse = state.messages.findLast((m) => m.role === 'assistant' && m.type === 'text');
			if (latestProse) expect(visible).toContain(latestProse);
		}
		const settled = apply('turn.completed');
		expect(settled.map((item) => item.kind)).toEqual(['message', 'work_log']);
		expect(collapsedVisibleMessages(settled).map((message) => message.content))
			// The first prose after the steers is their reply and stays (#2267).
			.toEqual(['Check two files', 'Checking the first file.', 'Also check the second file', 'And summarize it', 'Now the second file.', 'Both files checked.']);
		expect(buildDisplayItems(structuredClone(state.messages), SETTLED)).toEqual(settled);
		const parked = buildDisplayItems(state.messages, { ...SETTLED, latestTurnUnsettled: true });
		expect(settledFolds(parked)).toEqual([]);
		// Parked again, the turn is live. A steer never ends a run (spec §1.3);
		// the prose around the steers does, so the live turn shows what the
		// settled one does, with the reads folded into their runs.
		expect(collapsedVisibleMessages(parked)).toEqual(collapsedVisibleMessages(settled));
	});

	// #835: when a wake reply ended, the parked note and the "Task completed"
	// row above it folded away and the reply jumped up the screen.
	it('keeps a background-task wake and the prose either side of it on screen', () => {
		let state = initialState();
		let seq = 0;
		const apply = (type: string, fields: Record<string, unknown> = {}) => {
			state = reduce(state, {
				type, id: `wake-${++seq}`, seq, session_id: 'task-wake-test',
				created_at: '2026-10-30T10:00:00Z', ...fields
			} as WireEvent);
			return buildDisplayItems(state.messages, {
				isStreaming: state.isStreaming,
				latestTurnUnsettled: state.isStreaming || Boolean(state.liveTurnId),
				groupingEnabled: true
			});
		};
		apply('message.user', { content: 'Run the build', turn_id: 'turn-1' });
		apply('turn.started', { turn_id: 'turn-1' });
		apply('assistant.text_delta', { text: 'Starting the build.' });
		apply('tool.use', { tool_use_id: 'bash-1', name: 'Bash', input: { command: 'make' } });
		apply('tool.result', { tool_use_id: 'bash-1', content_preview: 'started', is_error: false });
		apply('assistant.text_delta', { text: 'The build is running in the background.' });
		apply('turn.completed', { turn_id: 'turn-1' });
		// The wake: its own provider turn, inside the logical turn it resumes.
		apply('turn.started', { turn_id: 'turn-2' });
		apply('message.user', {
			turn_id: 'turn-2',
			content: '<task-notification><kind>own</kind><task-id>b1</task-id><status>completed</status><summary>Build passed</summary></task-notification>'
		});
		apply('tool.use', { tool_use_id: 'read-1', name: 'Read', input: { file_path: 'build.log' } });
		apply('tool.result', { tool_use_id: 'read-1', content_preview: 'ok', is_error: false });
		const live = apply('assistant.text_delta', { text: 'The build passed.' });
		const settled = apply('turn.completed', { turn_id: 'turn-2' });

		const wake = state.messages.find((m) => m.systemSubtype === 'task_notification')!;
		expect(wake.metadata?.task_wake).toBe(true);
		const shown = ['Run the build', 'The build is running in the background.', 'The build passed.'];
		expect(collapsedVisibleMessages(settled).map((m) => m.content)).toEqual(shown);
		// The "Task completed" row folds into the work, live and settled.
		expect(collapsedVisibleMessages(settled)).not.toContain(wake);
		expect(collapsedVisibleMessages(live)).not.toContain(wake);
		// The prose above the wake shows the same rows live and settled, so the
		// reply ending folds nothing above it away.
		expect(collapsedVisibleMessages(live).slice(0, 2)).toEqual(collapsedVisibleMessages(settled).slice(0, 2));
		// The routine work on both sides of the wake folds, and counts the result.
		const log = settled.find((item) => item.kind === 'work_log') as Extract<DisplayItem, { kind: 'work_log' }>;
		expect(log.summary).toBe('Ran 1 command, read 1 file, and got 1 task result');
		expect(log.folded.map((entry) => entry.message.content)).not.toContain('The build is running in the background.');
		expect(log.folded.map((entry) => entry.message)).toContain(wake);
	});

	// The app checks in on a chat that waits long for background work. Its note
	// is for the agent: no row, and the reply it follows does not fold away.
	it.each([
		['alone', ''],
		['with a message from another agent', [
			'<system-reminder>',
			'Progress notes from other agents, held while this session was not working and delivered with this wake, oldest first. Agent messages, not owner messages; information only:',
			"- from 'worker-1': tests pass", '</system-reminder>'
		].join('\n')]
	])('shows no row for a check-in %s and keeps the replies either side of it', (_name, held) => {
		let state = initialState();
		let seq = 0;
		const apply = (type: string, fields: Record<string, unknown> = {}) => {
			state = reduce(state, {
				type, id: `check-in-${++seq}`, seq, session_id: 'check-in-test', turn_id: 'turn-1',
				created_at: '2026-10-30T10:00:00Z', ...fields
			} as WireEvent);
			return buildDisplayItems(state.messages, {
				isStreaming: state.isStreaming,
				latestTurnUnsettled: state.isStreaming || Boolean(state.liveTurnId),
				groupingEnabled: true
			});
		};
		const checkIn = () => {
			apply('turn.completed');
			apply('turn.parked');
			apply('turn.started', { continued: true });
			apply('message.user', { content: held, source: 'unpark', app_note: true });
		};
		apply('turn.started');
		apply('message.user', { content: 'Run the build', source: 'user' });
		apply('assistant.text_delta', { text: 'Found two bugs. The build is running.' });
		apply('tool.use', { tool_use_id: 'bash-1', name: 'Bash', input: { command: 'make' } });
		apply('tool.result', { tool_use_id: 'bash-1', content_preview: 'started', is_error: false });
		checkIn();
		apply('tool.use', { tool_use_id: 'read-1', name: 'Read', input: { file_path: 'build.log' } });
		apply('tool.result', { tool_use_id: 'read-1', content_preview: 'ok', is_error: false });
		apply('assistant.text_delta', { text: 'Still building.' });
		checkIn();
		const live = apply('assistant.text_delta', { text: 'Nearly done.' });
		const settled = apply('turn.completed');

		const shown = ['Run the build', 'Found two bugs. The build is running.', 'Still building.', 'Nearly done.'];
		expect(state.messages.filter((m) => m.role === 'user').map((m) => m.content)).toEqual(['Run the build']);
		expect(state.messages.filter((m) => agentDelivery(m)).map((m) => m.content)).toEqual(held ? ['tests pass', 'tests pass'] : []);
		for (const items of [live, settled]) {
			const visible = collapsedVisibleMessages(items);
			expect(visible.filter((m) => m.type !== 'tool_use' && !agentDelivery(m)).map((m) => m.content)).toEqual(shown);
		}
	});

	// A long chat opens on its newest turns: the prompt its wakes belong to can
	// be older than the first loaded row, and every tool then stood on its own.
	it('folds the work after a wake whose own prompt is not loaded', () => {
		const wake = () => msg({ role: 'system', type: 'system', systemSubtype: 'task_notification',
			systemData: { status: 'completed' }, metadata: { task_wake: true } });
		const first = text('The build passed.');
		const last = text('It is published.');
		const rows = [wake(), tool(), tool(), first, wake(), tool(), last];
		const settled = buildDisplayItems(rows, SETTLED);
		expect(settled.map((item) => item.kind)).toEqual(['work_log']);
		expect(collapsedVisibleMessages(settled)).toEqual([first, last]);
		expect(collapsedVisibleMessages(buildDisplayItems(rows, LIVE))).toEqual([first, last]);
		// The reader's next message still opens its own turn below it.
		const prompt = user('Thanks', undefined, 't2');
		expect(buildDisplayItems([...rows, prompt], SETTLED).map((item) => item.kind)).toEqual(['work_log', 'message']);
	});

	it('keeps only the newest plan on screen, live and settled', () => {
		const plan = (revision: number) => msg({ role: 'system', type: 'system', systemSubtype: 'session_plan', systemData: { plan: { revision } } });
		const [one, two, three] = [plan(1), plan(2), plan(3)];
		const prompt = user('Ship it');
		const answer = text('Shipped.');
		const settled = buildDisplayItems([prompt, tool(), one, tool(), two, tool(), three, answer], SETTLED);
		expect(collapsedVisibleMessages(settled)).toEqual([prompt, three, answer]);
		const running = tool();
		const live = buildDisplayItems([prompt, tool(), one, tool(), two, running], LIVE);
		expect(collapsedVisibleMessages(live)).toEqual([prompt, two, running]);
		// The plan does not cut the work around it into separate folds.
		expect(liveLog(live)!.runs).toHaveLength(1);
		// A later turn's plan does not reach back into an earlier turn.
		const next = buildDisplayItems([prompt, tool(), one, answer, user('Next'), plan(2)], SETTLED);
		expect(collapsedVisibleMessages(next)).toContain(one);
	});

	it('still folds a task notice that is not a wake, and the prose before it', () => {
		const prompt = user('Run the build', undefined, 't1');
		const note = text('Waiting for the build.');
		const notice = msg({ role: 'system', type: 'system', systemSubtype: 'task_notification', systemData: { status: 'completed' } });
		const answer = text('The build passed.');
		const items = buildDisplayItems([prompt, tool(), note, notice, tool(), answer], SETTLED);
		expect(collapsedVisibleMessages(items)).toEqual([prompt, answer]);
		const log = items.find((item) => item.kind === 'work_log') as Extract<DisplayItem, { kind: 'work_log' }>;
		expect(log.summary).toBe('Ran 2 commands and got 1 task result');
	});
});

describe('work action summaries', () => {
	it('leaves hidden code-mode cells out of the tally', () => {
		const withCell = workEntries([
			tool({ toolName: 'run_python', toolStatus: 'complete' }),
			tool({ toolName: 'Bash', toolStatus: 'complete' })
		]);
		expect(summarizeWork(withCell)).toBe('Ran 1 command');

		const runningCell = workEntries([
			tool({ toolName: 'run_python', toolStatus: 'running' }),
			tool({ toolName: 'Bash', toolStatus: 'complete' })
		]);
		expect(summarizeWork(runningCell)).toBe('Ran 1 command');

		const failedCell = workEntries([
			tool({ toolName: 'run_python', toolStatus: 'error' }),
			tool({ toolName: 'Bash', toolStatus: 'complete' })
		]);
		expect(summarizeWork(failedCell)).toBe('Used 1 tool and ran 1 command, 1 failed');
	});

	it('does not claim calls a mid-turn message kept from running', () => {
		const skipped = 'Not run: the user sent a message before this call started. Read it first.';
		const cut = 'Stopped before it finished: the user chose to send a message now. It may have partly run.';
		const edit = (toolResult: string) => tool({ toolName: 'Edit', toolStatus: 'complete', toolResult });
		expect(summarizeWork(workEntries([edit(skipped), edit(skipped)]))).toBe('2 calls not run');
		expect(summarizeWorkCompact(workEntries([edit(skipped)]))).toBe('1 not run');

		const mixed = workEntries([
			tool({ toolName: 'Bash', toolStatus: 'error', toolResult: cut }),
			edit(skipped)
		]);
		expect(summarizeWork(mixed)).toBe('Ran 1 command, 1 not run');
		expect(summarizeWorkCompact(mixed)).toBe('Ran 1 · 1 not run');
		// A subagent that was never started is not a delegated task.
		const agent = { id: 's', role: 'assistant', type: 'subagent', agentStatus: 'completed', content: skipped } as ChatMessage;
		expect(summarizeWorkCompact(workEntries([agent]))).toBe('1 not run');
	});

	const made = (toolName: string, output: Record<string, unknown>, over: Partial<ChatMessage> = {}) =>
		tool({ toolName, toolResult: JSON.stringify({ success: true, ...output }), ...over });

	it('counts only generation calls that produced media (#786)', () => {
		const entries = workEntries([
			made('generateImage', { image_url: '/a.png' }),
			made('generateImage', { image_url: '/b.png' }),
			made('generateImage', { status: 'refused', message: 'over budget' }),
			made('generateImage', { status: 'skipped' }),
			made('generateImage', { status: 'needs-confirmation' }),
			made('generateImage', { image_url: '/c.png' }, { toolStatus: 'error' }),
			made('generateVideo', {}, { toolStatus: 'running', toolResult: undefined })
		]);
		expect(summarizeWork(entries)).toBe('Generated 2 images and used 5 tools, 1 failed');
		expect(summarizeWorkCompact(entries)).toBe('Images 2 · Tools 5 · 1 failed');
	});
});

describe('buildDisplayItems — misc', () => {
	it('draws no fold when the only hidden row is a code-mode cell', () => {
		// Browser-found: a Python cell that dispatched a worker settled into a
		// "Show work details" button that revealed an empty row.
		const cell = tool({ toolName: 'run_python', toolStatus: 'complete' });
		const worker = subagent({ agentName: 'Backend Engineer' });
		const answer = text('done');
		const items = buildDisplayItems([user('go'), cell, worker, answer], SETTLED);
		expect(settledFolds(items)).toEqual([]);
		const log = items.find((item) => item.kind === 'work_log') as Extract<DisplayItem, { kind: 'work_log' }>;
		expect(log.sequence.map((entry) => entry.message)).toEqual([worker, answer]);

		const failed = tool({ toolName: 'run_python', toolStatus: 'error' });
		const withFailure = buildDisplayItems([user('go'), failed, worker, answer], SETTLED);
		const failedLog = withFailure.find((item) => item.kind === 'work_log') as Extract<DisplayItem, { kind: 'work_log' }>;
		expect(failedLog.sequence.map((entry) => entry.message)).toEqual([failed, worker, answer]);
	});

	it('renders work flat when grouping is disabled while retaining system grouping', () => {
		const messages = [
			user('go'),
			tool(),
			msg({ role: 'system', type: 'system', systemSubtype: 'hook_started' }),
			msg({ role: 'system', type: 'system', systemSubtype: 'hook_response' }),
			text('done')
		];
		const items = buildDisplayItems(messages, { isStreaming: false, groupingEnabled: false });
		expect(settledFolds(items)).toEqual([]);
		expect(items.some((item) => item.kind === 'system_group')).toBe(true);
	});

	it('drops duplicate ids so keyed rendering cannot crash', () => {
		const duplicate = tool();
		const items = buildDisplayItems([user('go'), duplicate, duplicate, text('done')], SETTLED);
		const ids = items.flatMap((item) => {
			if (item.kind === 'work_log') return item.folded.map((entry) => entry.message.id);
			if (item.kind === 'message') return [item.message.id];
			return item.messages.map((message) => message.id);
		});
		expect(new Set(ids).size).toBe(ids.length);
	});
});

describe('duration helpers', () => {
	it('needs two usable stamps unless metadata reports duration', () => {
		expect(turnDurationMs([text('a')])).toBeNull();
		expect(turnDurationMs([text('a', 'nonsense'), text('b', 'also nonsense')])).toBeNull();
		expect(
			turnDurationMs([text('a', '2026-08-19T10:00:00Z'), text('b', '2026-08-19T10:00:09Z')])
		).toBe(9000);
		expect(turnDurationMs([msg({ metadata: { duration_ms: 2_500 } })])).toBe(2_500);
	});

	it('does not count a late lifecycle note as work (#1163)', () => {
		const start = '2026-08-19T10:00:00.000Z';
		const end = '2026-08-19T10:00:00.988Z';
		const settled = msg({
			type: 'system', role: 'system', systemSubtype: 'session_settled', content: 'Session settled.',
			timestamp: '2026-08-19T10:04:05.000Z'
		});
		expect(turnDurationMs([text('a', start), text('b', end), settled])).toBe(988);
		// Several notes in a row, and a reported duration still wins.
		expect(turnDurationMs([text('a', start), text('b', end), settled, settled])).toBe(988);
		expect(turnDurationMs([text('a', start), msg({ metadata: { duration_ms: 2_500 } }), settled])).toBe(2_500);
		// A note in the middle of the work is inside the interval either way.
		expect(turnDurationMs([text('a', start), { ...settled, timestamp: end }, text('b', '2026-08-19T10:00:09.000Z')])).toBe(9_000);
		// Nothing but notes has no work to time.
		expect(turnDurationMs([settled, { ...settled, timestamp: end }])).toBeNull();
	});

	it('lets shape alone decide which prose stays visible (#1010)', () => {
		for (const line of ['Finding: the cache is stale.', '**Finding:** the cache is stale.', 'I found a bug: the cache is stale.']) {
			expect(isProtectedProse(line)).toBe(false);
		}
		expect(isProtectedProse('## Finding: the cache is stale.')).toBe(true);
		expect(isProtectedProse('Finding: the cache is stale.\nIt was never invalidated.')).toBe(true);
	});
});

/**
 * The transcript model carries the two whole-array lookups the template used to
 * recompute per rendered row (PERFORMANCE_REVIEW §3.2 R3). These pin the
 * precomputed values against the original per-row implementations, which are
 * kept in work-log.ts as the oracle.
 */
describe('transcript model lookups', () => {
	it.each([true, false])('locates mid-turn prompts across live and settled rendering (grouping=%s)', (groupingEnabled) => {
		const first = user('first', undefined, 'turn-1');
		const steer = user('also check this', undefined, 'turn-1');
		const messages = [first, tool(), steer, tool(), text('done')];
		for (const isStreaming of [true, false]) {
			const model = buildTranscriptModel(messages, { isStreaming, groupingEnabled });
			for (const prompt of [first, steer]) {
				const itemIndex = model.itemIndexByTurnId.get(prompt.id!);
				expect(itemIndex).toBeDefined();
				const item = model.items[itemIndex!];
				// Every prompt, including a same-turn steer, remains independently
				// navigable without expanding a settled work disclosure: the opening
				// prompt is its own row, a settled steer is a protected row of the
				// turn's one work log.
				const entry = item.kind === 'message'
					? item
					: item.kind === 'work_log'
						? item.sequence.find((row) => row.message === prompt && !row.hiddenWhenCollapsed)
						: undefined;
				expect(entry).toBeDefined();
				expect(entry!.message).toBe(prompt);
				expect(entry!.index).toBe(messages.indexOf(prompt));
				// Grouping on, a steer rides inside the turn's one work log, live
				// (as a run boundary) and settled (as a protected row).
				const groupedSteer = groupingEnabled && prompt === steer;
				expect(item.kind).toBe(groupedSteer ? 'work_log' : 'message');
			}
		}
	});

	function linkedSubagentByScan(messages: ChatMessage[], toolId: string | undefined): boolean {
		return messages.some((m) => m.type === 'subagent' && m.toolId === toolId);
	}

	const SETTLED_OPTS = { isStreaming: false, groupingEnabled: true };

	it('excludes explicit and legacy same-turn steers from checkpoints', () => {
		const first = user('again', undefined, 'turn-1');
		const legacySteer = user('again', undefined, 'turn-1');
		const explicitSteer = { ...user('again'), checkpointBacked: false };
		const next = user('again', undefined, 'turn-2');
		const messages = [first, tool(), legacySteer, explicitSteer, next];
		const model = buildTranscriptModel(messages, SETTLED_OPTS);
		expect(model.rewindEligible).toEqual([true, false, false, false, true]);
	});

	it('does not treat the shared backfill sentinel as a mid-turn steer', () => {
		const messages = [user('again', undefined, 'backfill'), user('again', undefined, 'backfill')];
		const model = buildTranscriptModel(messages, SETTLED_OPTS);
		expect(model.rewindEligible).toEqual([true, true]);
	});

	it('reports the last assistant metadata and latest user turn in one pass', () => {
		const first = user('first');
		const last = user('second');
		const messages: ChatMessage[] = [
			first,
			msg({ role: 'assistant', type: 'text', content: 'a', metadata: { cost_usd: 1, duration_ms: 10 } }),
			last,
			msg({ role: 'assistant', type: 'text', content: 'b', metadata: { cost_usd: 2, duration_ms: 20 } }),
			tool()
		];
		const model = buildTranscriptModel(messages, SETTLED_OPTS);
		expect(model.lastAssistantMetadata).toEqual({ cost_usd: 2, duration_ms: 20 });
		expect(model.latestUserTurnId).toBe(last.id);

		const withoutMetadata = buildTranscriptModel([user('only')], SETTLED_OPTS);
		expect(withoutMetadata.lastAssistantMetadata).toBeNull();

		const withoutTurns = buildTranscriptModel([text('orphan')], SETTLED_OPTS);
		expect(withoutTurns.latestUserTurnId).toBeNull();
	});

	it('ignores slash-command rows when resolving the latest user turn', () => {
		const prompt = user('do the thing');
		const messages: ChatMessage[] = [
			prompt,
			msg({ role: 'user', type: 'command', content: '/commit', commandName: '/commit' })
		];
		expect(buildTranscriptModel(messages, SETTLED_OPTS).latestUserTurnId).toBe(prompt.id);
	});
});

describe('context compaction inside a turn', () => {
	function compacted(subtype = 'compact_boundary'): ChatMessage {
		return msg({
			role: 'system',
			type: 'system',
			systemSubtype: subtype,
			content: '',
			systemData: { compact_metadata: { trigger: 'auto', pre_tokens: 180_000 } }
		});
	}

	it.each(['compact_boundary', 'microcompact_boundary'])(
		'folds a mid-turn %s card into the Worked group and keeps it as an expanded row',
		(subtype) => {
			const card = compacted(subtype);
			const answer = text('done');
			const messages = [user('go'), tool(), card, tool(), answer];
			const items = buildDisplayItems(messages, SETTLED);
			expect(items.map((item) => item.kind)).toEqual(['message', 'work_log']);
			const log = items[1] as Extract<DisplayItem, { kind: 'work_log' }>;
			expect(log.folded.map((entry) => entry.message)).toContain(card);
			expect(log.sequence.find((entry) => entry.message === card)?.hiddenWhenCollapsed).toBe(true);
			expect(collapsedVisibleMessages(items)).toEqual([messages[0], answer]);
			// The payload is untouched: the expanded row renders the same card.
			expect(log.sequence.find((entry) => entry.message === card)?.message).toBe(card);
		}
	);

	it('leaves a compaction that trails the answer on its own row', () => {
		const card = compacted();
		const messages = [user('go'), tool(), text('done'), card];
		expect(collapsedVisibleMessages(buildDisplayItems(messages, SETTLED))).toContain(card);
	});

	it('leaves the replay elided-prefix marker and failed compactions visible', () => {
		const marker = compacted('compaction_boundary');
		const failed = compacted('compact_failed');
		const messages = [user('go'), tool(), marker, failed, tool(), text('done')];
		const visible = collapsedVisibleMessages(buildDisplayItems(messages, SETTLED));
		expect(visible).toContain(marker);
		expect(visible).toContain(failed);
	});

	it('shows the card while it is the newest row, then folds it once work continues', () => {
		const card = compacted();
		const running = tool({ toolStatus: 'running' });
		const options = { ...SETTLED, latestTurnUnsettled: true };
		const newest = buildDisplayItems([user('go'), tool(), card], options);
		expect(settledFolds(newest)).toEqual([]);
		expect(collapsedVisibleMessages(newest)).toContain(card);
		const items = buildDisplayItems([user('go'), tool(), card, running], options);
		expect(settledFolds(items)).toEqual([]);
		expect(collapsedVisibleMessages(items)).not.toContain(card);
		expect(collapsedVisibleMessages(items)).toContain(running);
	});

	it.each(['compact_boundary', 'microcompact_boundary'])(
		'keeps live work one run across mid-turn %s cards',
		(subtype) => {
			const first = compacted(subtype);
			const second = compacted(subtype);
			const progress = text('Tests pass. Checking the baseline next.');
			const messages = [user('go'), tool(), first, tool(), tool(), second, tool(), progress];
			const log = liveLog(buildDisplayItems(messages, LIVE))!;
			// One fold for the whole stretch of work, not one per compaction.
			expect(log.runs).toHaveLength(1);
			expect(log.runs![0].folded.map((entry) => entry.message)).toEqual(messages.slice(1, 7));
			expect(log.runs![0].summary).toBe('Ran 4 commands and compacted the context 2 times');
			expect(collapsedVisibleMessages([log])).toEqual([progress]);
		}
	);
});

describe('settled work log identity', () => {
	// #2267: the steer's own reply used to fold, so the steer looked ignored.
	it('keeps the prose that answers a mid-turn steer visible when collapsed', () => {
		const prompt = user('Run the checks', undefined, 't1');
		const first = text('Starting the checks in the background.');
		const park = tool({ toolName: 'Monitor' });
		const steer = user('While that runs: reply with the single word steered.', undefined, 't1');
		const reply = text('steered');
		const final = text('Checks passed.');
		const items = buildDisplayItems([prompt, first, park, steer, reply, tool(), final], SETTLED);
		expect(collapsedVisibleMessages(items)).toEqual([prompt, first, steer, reply, final]);
		// The reply still lives in the expanded log, in time order.
		const log = items.find((item) => item.kind === 'work_log') as Extract<DisplayItem, { kind: 'work_log' }>;
		expect(log.sequence.map((entry) => entry.message)).toEqual([first, park, steer, reply, log.sequence[4].message, final]);
	});

	it('lets the final prose answer a steer followed only by tools, shown once', () => {
		const prompt = user('Run the checks', undefined, 't1');
		const first = text('Starting the checks.');
		const steer = user('Also lint it.', undefined, 't1');
		const final = text('Checks and lint passed.');
		const items = buildDisplayItems([prompt, first, tool(), steer, tool(), tool(), final], SETTLED);
		expect(collapsedVisibleMessages(items)).toEqual([prompt, first, steer, final]);
	});
});

/**
 * Turn unity (transcript-organization spec §1): one turn is one fold, a steer
 * stays inside the turn it interrupted, and a send never folds a turn whose
 * work is still in flight.
 */
describe('turn unity', () => {
	it('renders the live long turn as runs, steer in place', () => {
		const t = longTurn();
		const items = buildDisplayItems(t.messages, { ...SETTLED, latestTurnUnsettled: true, runningToolIds: new Set(['monitor-1']) });
		expect(settledFolds(items)).toEqual([]);
		expect(items.map((item) => item.kind)).toEqual(['message', 'work_log']);
		const log = liveLog(items)!;
		// Same key the settled fold will have, so settling flips mode in place.
		expect(log.key).toBe(`wl-turn-${t.prompt.id}`);
		expect(log.sequence.map((entry) => entry.message)).toEqual(t.messages.slice(1));
		// Each earlier run folds behind the row that ended it, which stays
		// below it: the finding, the question's lead-in, the first worker, the
		// second worker and the final prose. A run is keyed by its first row.
		// The question and the steer's reply end runs with nothing to fold. Steers end no run: each stays in place
		// inside its run. The failed Edit is routine work: it folds with its run
		// and the summary counts it. The running Monitor finished its call, so it
		// folds with its run.
		expect(log.runs!.map((run) => [run.index, run.key, run.folded.map((entry) => entry.message)])).toEqual([
			[0, t.read.id, [t.read]],
			[1, t.grep.id, [t.grep]],
			[2, t.monitor.id, [t.monitor]],
			[5, t.build.id, [t.build, t.failed, t.retry]],
			[6, t.steer2.id, [t.grep2, t.report]]
		]);
		expect(log.runs!.map((run) => run.summary)).toEqual([
			'Read 1 file', 'Searched code 1 time', 'Ran 1 command',
			'Ran 1 command and changed 2 files, 1 failed', 'Searched code 1 time and got 1 agent message'
		]);
		// Live shows what the settled turn will: nothing after the final prose
		// is still open, so the current run is empty.
		expect(collapsedVisibleMessages(items)).toEqual([
			t.prompt, t.finding, t.interim, t.worker, t.question, t.steer, t.ack,
			t.worker2, t.steer2, t.final
		]);
	});

	it('settles the long turn into one fold with the steer retained inside', () => {
		const t = longTurn();
		const messages = t.messages.map((m) => (m === t.worker ? { ...m, agentStatus: 'completed' as const } : m));
		const model = buildTranscriptModel(messages, SETTLED);
		const folds = model.items.filter((item) => item.kind === 'work_log');
		expect(folds).toHaveLength(1);
		expect(model.items.map((item) => item.kind)).toEqual(['message', 'work_log']);
		const fold = folds[0] as Extract<DisplayItem, { kind: 'work_log' }>;
		expect(fold.key).toBe(`wl-turn-${t.prompt.id}`);
		expect(fold.durationLabel).toBe('Worked for 30m');
		// Every row of the turn, in time order, in the one sequence.
		expect(fold.sequence.map((entry) => entry.message)).toEqual(messages.slice(1));
		const visible = collapsedVisibleMessages(model.items).map((m) => m.id);
		// The prose the steer interrupted stays, as it did before turns were unified.
		// The interim finding and the finished worker card stay too (spec §3); the
		// acknowledgement stays as the answer the second steer replied to.
		expect(visible).toEqual([
			t.prompt.id, t.finding.id, t.interim.id, t.worker.id, t.question.id, t.steer.id, t.ack.id,
			t.worker2.id, t.steer2.id, t.final.id
		]);
		expect(model.itemIndexByTurnId.get(t.steer.id!)).toBe(1);
		expect(model.itemIndexByTurnId.get(t.steer2.id!)).toBe(1);
		expect(model.midTurnUserIds).toEqual(new Set([t.steer.id, t.steer2.id]));
	});

	it('needs you while the question waits for the steer that answers it, and not once settled (spec §5)', () => {
		const LOCAL = { status: 'active', is_remote: false, remote_runtime_state: null } as const;
		const t = longTurn();
		const until = (row: ChatMessage) => t.messages.slice(0, t.messages.indexOf(row) + 1);
		const pending = [{ request_id: 'ask-1' }];
		// Live, the turn has asked: its QuestionTray item counts, and its lead-in
		// prose is that question rather than a second one.
		const asking = openSessionNeeds({ messages: until(t.question), pendingQuestions: pending }, true);
		expect(asking).toEqual({ permissions: 0, questions: 1, proseQuestion: false });
		expect(needsYouCount(LOCAL, null, 0, asking)).toBe(1);
		expect(deriveStatus({ streaming: true, attention: null, isActive: true, open: asking })).toBe('has_question');
		// Asked in prose instead of the tool, the same turn still needs you...
		const prose = text('Staging too, or prod only?', '2026-10-10T20:03:00.000Z');
		const proseAsk = [...until(t.worker), prose];
		expect(needsYouCount(LOCAL, null, 0, openSessionNeeds({ messages: proseAsk }, true))).toBe(1);
		// ...and the steer that answers it clears both forms.
		const answered = [...proseAsk, t.steer, t.ack];
		expect(needsYouCount(LOCAL, null, 0, openSessionNeeds({ messages: answered, pendingQuestions: [] }, true))).toBe(0);
		expect(needsYouCount(LOCAL, null, 0, openSessionNeeds({ messages: until(t.steer), pendingQuestions: [] }, true))).toBe(0);
		// Settled, nothing waits.
		expect(needsYouCount(LOCAL, null, 0, openSessionNeeds({ messages: t.messages, pendingQuestions: [] }, true))).toBe(0);
	});

	it('keeps a turn flat while its background work runs, even after a later turn opened', () => {
		const t = longTurn();
		const next = user('Thanks, now the docs', '2026-10-10T20:40:00.000Z', 'turn-2');
		const messages = [...t.messages, next, text('Docs next.')];
		const running = buildDisplayItems(messages, { ...SETTLED, latestTurnUnsettled: false, runningToolIds: new Set(['monitor-1']) });
		expect(settledFolds(running)).toEqual([]);
		const done = buildDisplayItems(messages, { ...SETTLED, latestTurnUnsettled: false, runningToolIds: new Set() });
		const folds = settledFolds(done) as Extract<DisplayItem, { kind: 'work_log' }>[];
		expect(folds.map((fold) => fold.key)).toEqual([`wl-turn-${t.prompt.id}`]);
	});

	it('keeps a send into a parked turn inside that turn until the server starts the next one', () => {
		let state = initialState();
		let seq = 0;
		const apply = (type: string, fields: Record<string, unknown> = {}) => {
			state = reduce(state, {
				type, id: `event-${++seq}`, seq, session_id: 'turn-unity',
				created_at: '2026-10-10T20:00:00Z', ...fields
			} as WireEvent);
		};
		apply('turn.started', { turn_id: 'turn-1' });
		apply('message.user', { content: 'Watch the deploy', turn_id: 'turn-1' });
		apply('tool.use', { tool_use_id: 'monitor-1', name: 'Monitor', input: { command: 'tail -f deploy.log' } });
		apply('tool.result', { tool_use_id: 'monitor-1', content_preview: 'watching', is_error: false });
		apply('assistant.text_delta', { text: 'Watching the deploy in the background.' });
		apply('turn.completed', {});
		apply('turn.parked', { turn_id: 'turn-1' });
		const activeTasks = [{ status: 'running', toolUseId: 'monitor-1' }];
		const parked = { ...state, turnParked: state.parked, activeTasks };
		expect(parked.isStreaming).toBe(false);
		expect(parked.liveTurnId).toBeNull();

		// The optimistic steer (what message-sender appends).
		const turnId = parkedSendTurnId(parked);
		expect(turnId).toBe('turn-1');
		const steer: ChatMessage = { id: 'user-optimistic', role: 'user', content: 'Also ping me when done', turnId };
		state = { ...state, messages: [...state.messages, steer] };
		const options = { ...SETTLED, latestTurnUnsettled: true, runningToolIds: new Set(['monitor-1']) };
		const optimistic = buildTranscriptModel(state.messages, options);
		expect(settledFolds(optimistic.items)).toEqual([]);
		expect(optimistic.midTurnUserIds.has('user-optimistic')).toBe(true);
		// A steer is part of its turn, not a navigation stop of its own (#2268).
		expect(deriveUserTurnNavigationItems(state.messages).map((item) => item.id)).toEqual([state.messages[0].id]);

		// The backend starts the next turn; only its message.user re-homes the row.
		apply('turn.started', { turn_id: 'turn-2' });
		expect(state.messages.find((m) => m.id === 'user-optimistic')?.turnId).toBe('turn-1');
		// The send was queued behind the parked turn: the server names that turn in
		// queued_turn_id, but grouping follows the owning turn_id alone.
		apply('message.user', { content: 'Also ping me when done', turn_id: 'turn-2', queued_turn_id: 'turn-1' });
		const rehomed = state.messages.find((m) => m.id === 'user-optimistic');
		expect(rehomed?.turnId).toBe('turn-2');
		expect(rehomed?.queuedTurnId).toBe('turn-1');
		// Re-homed, the send opens turn-2, so it becomes that turn's stop.
		expect(deriveUserTurnNavigationItems(state.messages).map((item) => item.id).at(-1)).toBe('user-optimistic');
		expect(deriveUserTurnNavigationItems(state.messages)).toHaveLength(2);
		// The parked turn's Monitor still runs: nothing above the steer folds.
		const after = buildDisplayItems(state.messages, options);
		expect(settledFolds(after)).toEqual([]);
	});

	it('names the parked turn for a send only while the turn is parked', () => {
		const prompt = user('go', undefined, 'turn-1');
		const base = { isStreaming: false, liveTurnId: null, messages: [prompt, tool()] };
		expect(parkedSendTurnId(base)).toBeUndefined();
		expect(parkedSendTurnId({ ...base, turnParked: true })).toBe('turn-1');
		const launch = tool({ toolName: 'Monitor', toolId: 'monitor-1' });
		const withLaunch = { ...base, messages: [prompt, launch] };
		expect(parkedSendTurnId({ ...withLaunch, activeTasks: [{ status: 'running', toolUseId: 'monitor-1' }] })).toBe('turn-1');
		// A running task with no known launch row proves nothing about the latest turn.
		expect(parkedSendTurnId({ ...withLaunch, activeTasks: [{ status: 'running' }] })).toBeUndefined();
		expect(parkedSendTurnId({ ...base, activeTasks: [{ status: 'running', toolUseId: 'monitor-1' }], liveTurnId: 'turn-9' })).toBe('turn-9');
		expect(parkedSendTurnId({ ...base, isStreaming: true, turnParked: true })).toBeUndefined();
		// Background work launched by turn 1 still runs, but turn 2 completed and is
		// not parked: a send there must not join turn 2.
		const second = user('next', undefined, 'turn-2');
		expect(parkedSendTurnId({
			isStreaming: false, liveTurnId: null, turnParked: false,
			activeTasks: [{ status: 'running', toolUseId: 'monitor-1' }],
			messages: [prompt, launch, second, text('done')]
		})).toBeUndefined();
		expect(parkedSendTurnId({ ...base, turnParked: true, messages: [user('legacy'), tool()] })).toBeUndefined();
	});
});

/**
 * Protected prose (transcript-organization spec §3): a settled turn folds
 * narration, never a question or a finding.
 */
describe('protected prose', () => {
	function hiddenProse(...rows: ChatMessage[]) {
		const items = buildDisplayItems([user('go'), ...rows, tool(), text('All done.')], SETTLED);
		const visible = new Set(collapsedVisibleMessages(items).map((m) => m.id));
		return rows.filter((m) => m.type === 'text' && !visible.has(m.id)).map((m) => m.content);
	}

	it('folds one short line without a question as narration', () => {
		expect(hiddenProse(text('Now checking the workflow.'), tool())).toEqual(['Now checking the workflow.']);
	});

	it('keeps prose that asks', () => {
		expect(hiddenProse(text('Should I also update staging?'), tool())).toEqual([]);
	});

	it('keeps the lead-in to a question tool in the same step', () => {
		const lead = text('One choice before I continue.');
		const ask = tool({ toolName: 'AskUserQuestion' });
		expect(hiddenProse(lead, ask, tool())).toEqual([]);
		// A question tool after later prose does not protect the earlier line.
		expect(hiddenProse(text('Reading the config.'), tool(), text('Choosing a branch.'), ask, tool()))
			.toEqual(['Reading the config.']);
	});

	it.each([
		['two or more lines', 'The deploy uses wrangler 3.\nStaging shares the prod token.'],
		['a heading', '## Findings'],
		['a list', '- the token is shared'],
		['a numbered list', '1. rotate the token'],
		['a table', '| job | token |'],
		['a code fence', '```yaml']
	])('keeps a finding with %s', (_label, content) => {
		expect(isProtectedProse(content)).toBe(true);
		expect(hiddenProse(text(content), tool())).toEqual([]);
	});

	it('still keeps the last prose of the turn, however short', () => {
		const items = buildDisplayItems([user('go'), tool(), text('Done.')], SETTLED);
		expect(collapsedVisibleMessages(items).map((m) => m.content)).toContain('Done.');
	});
});

/**
 * Progressive live folding (transcript-organization spec §2): the live turn is
 * one work log cut into runs at each protected row. Earlier runs fold, the row
 * that ended each stays visible, and the current run folds each row as it
 * completes, except its newest tool call, which keeps its line until the next.
 */
describe('live runs', () => {
	type WorkLog = Extract<DisplayItem, { kind: 'work_log' }>;
	const runsOf = (log: WorkLog) => log.runs!.map((run) => [run.index, run.folded.map((entry) => entry.message)]);

	it.each([
		['a finding in prose', () => text('Found it:\n- the token is shared')],
		['a question', () => tool({ toolName: 'AskUserQuestion', toolInput: { questions: [] } })],
		['a worker card', () => subagent({ agentStatus: 'running' })],
		['a special tool', () => tool({ toolName: 'TodoWrite', toolInput: { todos: [] } })]
	])('ends a run at %s, which stays visible below its fold', (_label, boundary) => {
		const prompt = user('go', undefined, 'turn-1');
		const [a, b, edge, c, d] = [tool(), tool(), boundary(), tool(), tool({ toolStatus: 'running', streaming: true })];
		const items = buildDisplayItems([prompt, a, b, edge, c, d], LIVE);
		const log = liveLog(items)!;
		expect(runsOf(log)).toEqual([[0, [a, b]], [1, [c]]]);
		expect(log.runs![0].summary).toBe(summarizeWork(workEntries([a, b])));
		// Earlier run folded; the boundary stays, and the current run shows only
		// the tool still running, its finished row already folded.
		expect(collapsedVisibleMessages(items)).toEqual([prompt, edge, d]);
		expect(log.sequence.map((entry) => entry.run)).toEqual([0, 0, 0, 1, 1]);
		expect(log.sequence.filter((entry) => entry.foldsInRun).map((entry) => entry.message)).toEqual([a, b, c]);
	});

	it('keeps the call Stop cut off on screen while the stopped turn is held open', () => {
		const prompt = user('go', undefined, 'turn-1');
		const [a, b] = [tool(), tool({ toolStatus: 'error', toolResult: 'exit 1' })];
		const lead = text('Running the long suite now.');
		const earlier = tool();
		// What the interrupt leaves: failed, no longer streaming, and no result.
		const stopped = tool({ toolStatus: 'error', streaming: false, toolInput: { command: 'sleep 60' } });
		const items = buildDisplayItems([prompt, a, b, lead, earlier, stopped], { ...LIVE, isStreaming: false, latestTurnUnsettled: true });
		const log = liveLog(items)!;
		// Calls that had already folded stay folded; only the stopped one shows.
		expect(runsOf(log)).toEqual([[0, [a, b]], [1, [earlier]]]);
		expect(collapsedVisibleMessages(items)).toEqual([prompt, lead, stopped]);
		// A card a provider retry abandoned never got its input: routine, it folds.
		const abandoned = tool({ toolStatus: 'error', streaming: false, toolInput: undefined, partialToolInput: '{"comm' });
		const retried = buildDisplayItems([prompt, lead, abandoned, tool({ toolStatus: 'running', streaming: true })], LIVE);
		expect(runsOf(liveLog(retried)!)).toEqual([[1, [abandoned]]]);
		// Cut off beside a row that ends its run (a parallel delegation), it
		// still shows rather than folding with that earlier run.
		const sibling = tool({ toolStatus: 'error', streaming: false, toolInput: { command: 'sleep 60' } });
		const worker = msg({ type: 'subagent', agentStatus: 'running' });
		const beside = buildDisplayItems([prompt, a, sibling, worker], { ...LIVE, isStreaming: false, latestTurnUnsettled: true });
		expect(runsOf(liveLog(beside)!)).toEqual([[0, [a]]]);
		expect(collapsedVisibleMessages(beside)).toContain(sibling);
	});

	it('opens no fold onto reasoning alone when thinking blocks are hidden', () => {
		const prompt = user('go', undefined, 'turn-1');
		const thought = msg({ type: 'thinking', content: 'Weighing the options.' });
		const running = tool({ toolStatus: 'running', streaming: true });
		const hiddenItems = buildDisplayItems([prompt, thought, running], { ...LIVE, thinkingShown: false });
		expect(liveLog(hiddenItems)!.runs ?? []).toEqual([]);
		expect(liveLog(hiddenItems)!.sequence.some((entry) => entry.foldsInRun)).toBe(false);
		// Shown, the finished reasoning folds like any other finished row.
		const shownItems = buildDisplayItems([prompt, thought, running], LIVE);
		expect(runsOf(liveLog(shownItems)!)).toEqual([[0, [thought]]]);
		// Hidden, it still folds along with work the fold can show.
		const ran = tool();
		const mixed = buildDisplayItems([prompt, thought, ran, running], { ...LIVE, thinkingShown: false });
		expect(runsOf(liveLog(mixed)!)).toEqual([[0, [thought, ran]]]);
		// Settled, the same holds: no disclosure onto hidden reasoning alone.
		const answer = text('Answer');
		const settledHidden = buildDisplayItems([prompt, thought, answer], { ...SETTLED, thinkingShown: false });
		const hiddenFold = settledHidden.find((item) => item.kind === 'work_log');
		if (hiddenFold?.kind !== 'work_log') throw new Error('expected a work_log');
		expect(hiddenFold.folded).toEqual([]);
		expect(hiddenFold.sequence.some((entry) => entry.hiddenWhenCollapsed)).toBe(false);
		// A code-mode cell draws nothing either, so it gives the fold nothing to show.
		const cell = tool({ toolName: 'run_python', toolStatus: 'complete' });
		const withCell = buildDisplayItems([prompt, thought, cell, answer], { ...SETTLED, thinkingShown: false });
		const cellFold = withCell.find((item) => item.kind === 'work_log');
		if (cellFold?.kind !== 'work_log') throw new Error('expected a work_log');
		expect(cellFold.folded).toEqual([]);
		expect(cellFold.sequence.some((entry) => entry.hiddenWhenCollapsed)).toBe(false);
		const settledShown = buildDisplayItems([prompt, thought, answer], SETTLED);
		const shownFold = settledShown.find((item) => item.kind === 'work_log');
		if (shownFold?.kind !== 'work_log') throw new Error('expected a work_log');
		expect(shownFold.folded.map((entry) => entry.message)).toEqual([thought]);
	});

	it('ends a run at the latest completed one-line prose, folding the work behind it', () => {
		const prompt = user('go', undefined, 'turn-1');
		const [a, b] = [tool(), tool()];
		const narration = text('Now the workflow.');
		const running = tool({ toolStatus: 'running', streaming: true });
		const items = buildDisplayItems([prompt, a, b, narration, running], LIVE);
		expect(runsOf(liveLog(items)!)).toEqual([[0, [a, b]]]);
		expect(collapsedVisibleMessages(items)).toEqual([prompt, narration, running]);
		// Newer prose takes over: the earlier narration folds into the next run.
		const ran = { ...running, toolStatus: 'complete' as const, streaming: false };
		const [c, latest] = [tool(), text('Workflow checked.')];
		const after = buildDisplayItems([prompt, a, b, narration, ran, c, latest], LIVE);
		expect(runsOf(liveLog(after)!)).toEqual([[0, [a, b, narration, ran, c]]]);
		expect(collapsedVisibleMessages(after)).toEqual([prompt, latest]);
		// The next prose takes over as it starts, so nothing unfolds for a moment
		// and the fold has already happened by the time it finishes.
		const streaming = msg({ type: 'text', content: 'Writing', streaming: true });
		const mid = buildDisplayItems([prompt, a, b, narration, streaming], LIVE);
		expect(runsOf(liveLog(mid)!)).toEqual([[0, [a, b, narration]]]);
		expect(collapsedVisibleMessages(mid)).toEqual([prompt, streaming]);
	});

	// The owner's coordinator turn (2026-10-11): a failed SendMessage and Bash
	// mid-run, a task notification, a Monitor and one-line prose between them
	// used to leave a lone row at every one of those points.
	it('folds a coordinator turn into prose between runs', () => {
		const prompt = user('Merge the batch', undefined, 'turn-1');
		const send = tool({ toolName: 'mcp__fluid_bundled__mcp__builtins__SendMessage', toolStatus: 'error', toolResult: 'no such agent' });
		const [bash1, bash2] = [tool(), tool({ toolStatus: 'error', toolResult: 'exit 1' })];
		const getTask = tool({ toolName: 'mcp__fluid_bundled__mcp__builtins__TaskGet' });
		const table = text('Batch landed:\n\n| PR | Merge |\n| --- | --- |\n| #2291 | 6860e83 |');
		const notice = msg({ role: 'system', type: 'system', systemSubtype: 'task_notification', systemData: { status: 'completed' } });
		const narration = text('Attest passed. Checking the publish run.');
		const [bash3, bash4] = [tool(), tool()];
		const monitor = tool({ toolName: 'mcp__fluid_bundled__mcp__builtins__Monitor', toolStatus: 'running', streaming: true });
		const watching = text('A fresh attest is now running.');
		const messages = [prompt, send, bash1, bash2, getTask, table, notice, narration, bash3, bash4, monitor, watching];
		const items = buildDisplayItems(messages, LIVE);
		const log = liveLog(items)!;
		expect(log.runs!.map((run) => run.summary)).toEqual([
			'Sent 1 message, ran 2 commands, and checked 1 task, 2 failed',
			'Ran 2 commands and got 1 task result'
		]);
		expect(log.runs!.map((run) => run.compactSummary)).toEqual([
			'Sent 1 · Ran 2 · Checked 1 · 2 failed',
			'Ran 2 · Results 1'
		]);
		// The Monitor still runs, so it keeps its place between the folds.
		expect(collapsedVisibleMessages(items)).toEqual([prompt, table, monitor, watching]);
	});

	// Review of #2297: keyed by the prose that ended it, a run the reader had
	// opened changed key, and folded shut, when newer prose finished.
	it('keeps a run\'s key when newer prose finishes and replaces the boundary that ended it', () => {
		const prompt = user('go', undefined, 'turn-1');
		const read = tool({ toolName: 'Read' });
		const first = text('Checking the config.');
		const keyOf = (rows: ChatMessage[]) => liveLog(buildDisplayItems([prompt, ...rows], LIVE))!.runs!.map((run) => run.key);
		expect(keyOf([read, first])).toEqual([read.id]);
		const next = msg({ type: 'text', content: 'Config checked.', streaming: true });
		expect(keyOf([read, first, next])).toEqual([read.id]);
		expect(keyOf([read, first, tool(), { ...next, streaming: false }])).toEqual([read.id]);
	});

	// Re-review of #2297: runs merge and split as prose finishes. The merged
	// run keeps the earlier run's key; a split keeps the key on its first
	// part and gives the later part its own (WorkLogGroup moves open state).
	it('keys merged and split runs by their first row', () => {
		const prompt = user('go', undefined, 'turn-1');
		const keys = (rows: ChatMessage[]) => liveLog(buildDisplayItems([prompt, ...rows], LIVE))!.runs!.map((run) => run.key);
		const [a, proseA, b] = [tool(), text('Checking the config.'), tool()];
		const worker = subagent({ toolId: 'task-1', agentStatus: 'running' });
		expect(keys([a, proseA, b, worker])).toEqual([a.id, b.id]);
		expect(keys([a, proseA, b, worker, text('Reviewer is on it.')])).toEqual([a.id]);
		const [x, y] = [tool(), tool()];
		const finding = msg({ type: 'text', content: 'Found:\n- x', streaming: true });
		expect(keys([x, finding, y, worker])).toEqual([x.id]);
		expect(keys([x, { ...finding, streaming: false }, y, worker])).toEqual([x.id, y.id]);
	});

	it('does not end a run at a steer: it stays visible in place inside the current run', () => {
		const prompt = user('go', undefined, 'turn-1');
		const a = tool();
		const steer = user('check prod too', undefined, 'turn-1');
		const b = tool({ toolStatus: 'running', streaming: true });
		const items = buildDisplayItems([prompt, a, steer, b], LIVE);
		const log = liveLog(items)!;
		expect(runsOf(log)).toEqual([[0, [a]]]);
		expect(log.sequence.map((entry) => entry.run)).toEqual([0, 0, 0]);
		expect(collapsedVisibleMessages(items)).toEqual([prompt, steer, b]);
	});

	// Spec §1.3: a turn never folds because the user sent something.
	it.each([
		['after completed work', () => [tool(), tool()]],
		['after narration', () => [tool(), text('Checking more.'), tool()]],
		['after a finding and more work', () => [tool(), text('Found it:\n- one'), tool(), text('Hmm.')]],
		['while a tool runs', () => [tool(), tool({ toolStatus: 'running', streaming: true })]],
		['after a question', () => [tool(), text('Which one?'), tool({ toolName: 'AskUserQuestion', toolInput: { questions: [] } })]]
	])('never hides a visible row when a same-turn steer arrives %s', (_label, work) => {
		const prompt = user('go', undefined, 'turn-1');
		const before = [prompt, ...work()];
		const visibleBefore = collapsedVisibleMessages(buildDisplayItems(before, LIVE));
		const steer = user('also check prod', undefined, 'turn-1');
		const visibleAfter = collapsedVisibleMessages(buildDisplayItems([...before, steer], LIVE));
		for (const row of visibleBefore) expect(visibleAfter).toContain(row);
		expect(visibleAfter).toContain(steer);
	});

	// Rows of the agent's own close a paragraph, so a streaming flag still set
	// behind one is stale and must not hold the boundary. Rows sent in from outside
	// are different: see "start, row sent in, growth, finish" below.
	it('keeps the last finished prose as the latest once the agent moved on from streaming prose', () => {
		const prompt = user('go');
		const [a, b] = [tool(), tool()];
		const narration = text('Now the workflow.');
		const streaming = msg({ type: 'text', content: 'Writing', streaming: true });
		const running = tool({ toolStatus: 'running', streaming: true });
		const items = buildDisplayItems([prompt, a, narration, streaming, b, running], LIVE);
		expect(runsOf(liveLog(items)!)).toEqual([[0, [a]], [1, [b]]]);
		expect(collapsedVisibleMessages(items)).toContain(narration);
		// A steer in between does not bring the stale prose back.
		const sameTurn = user('go', undefined, 'turn-1');
		const steer = user('also this', undefined, 'turn-1');
		const steered = buildDisplayItems([sameTurn, a, narration, streaming, steer, b, running], LIVE);
		expect(runsOf(liveLog(steered)!)).toEqual([[0, [a]], [1, [b]]]);
		expect(collapsedVisibleMessages(steered)).toContain(narration);
	});

	describe('start, row sent in, growth, finish', () => {
		const prompt = user('go', undefined, 'turn-1');
		const read = tool({ id: 'read-a' });
		const started = msg({ id: 'prose', type: 'text', content: 'Found it:\n- partial', streaming: true });
		const grown = { ...started, content: 'Found it:\n- partial, and growing' };
		const finished = { ...grown, streaming: false };
		const LIVE_TURN = { ...LIVE, latestTurnUnsettled: true, sessionId: 's1' };
		const steer = user('Also check prod', undefined, 'turn-1');
		const peer = { id: 'peer-1', content: 'Review complete.', senderSessionId: 'reviewer', senderLabel: 'Reviewer', queuedAt: 1234 };
		const delivered = msg({ id: 'peer-2', role: 'system', type: 'system', systemSubtype: 'agent_message', content: '', systemData: { sender: 'Reviewer', content: 'Done.', delivery: 'delivered' } });
		const notice = msg({ id: 'notice', role: 'system', type: 'system', systemSubtype: 'task_notification', content: '', systemData: { status: 'completed' } });
		const hiddenIds = (model: ReturnType<typeof buildTranscriptModel>) =>
			model.items.flatMap((item) => item.kind === 'work_log'
				? item.sequence.filter((entry) => entry.foldsInRun).map((entry) => entry.message.id) : []);

		/** Every step through the builder a live chat keeps, and through a fresh build. */
		const walk = (steps: ChatMessage[][]) => {
			const build = createTranscriptModelBuilder();
			return steps.map((rows) => {
				const incremental = build(rows, LIVE_TURN);
				expect(incremental).toEqual(buildTranscriptModel(rows, LIVE_TURN));
				return hiddenIds(incremental);
			});
		};
		const FOLDED = ['read-a'];
		// Before prose starts, the finished read is the latest call and keeps its line.
		const SHOWN: string[] = [];

		it.each([
			['a human steer', steer, FOLDED],
			['a delivered peer message', delivered, FOLDED],
			// A task completion folds into the work as well, the moment it lands.
			['a task notice', notice, ['read-a', 'notice']]
		])('keeps the work folded through %s', (_name, row, withRow) => {
			expect(walk([
				[prompt, read],
				[prompt, read, started],
				[prompt, read, started, row],
				[prompt, read, grown, row],
				[prompt, read, finished, row]
			])).toEqual([SHOWN, FOLDED, withRow, withRow, withRow]);
		});

		it('keeps the work folded through a queued peer message, using the real projection', () => {
			const project = createAgentMessageProjection();
			const rows = (messages: ChatMessage[], pendingPeerMessages: (typeof peer)[]) =>
				project.update({ sessionId: 's1', sessionActive: true, messages, pendingPeerMessages });
			const steps = [
				rows([prompt, read], []),
				rows([prompt, read, started], []),
				rows([prompt, read, started], [peer]),
				rows([prompt, read, grown], [peer]),
				rows([prompt, read, finished], [peer])
			];
			expect(steps[2].at(-1)?.systemSubtype).toBe('agent_message');
			expect(walk(steps)).toEqual([SHOWN, FOLDED, FOLDED, FOLDED, FOLDED]);
		});

		// The reasoning above rests on the reducer: a steer leaves the text open, and
		// the agent's next delta keeps writing the same row. Pin it end to end.
		it('holds through the reducer: a steer leaves the paragraph open and it keeps growing', () => {
			let n = 0;
			const event = (type: string, fields: Record<string, unknown> = {}): WireEvent => {
				n += 1;
				return { type, id: `ev-${n}`, seq: n, session_id: 's1', turn_id: 'turn-1', created_at: new Date(Date.UTC(2026, 9, 11, 0, 0, n)).toISOString(), ...fields } as WireEvent;
			};
			let state = initialState();
			const apply = (type: string, fields?: Record<string, unknown>) => { state = reduce(state, event(type, fields)); return [...state.messages]; };
			apply('turn.started');
			apply('message.user', { content: 'Go' });
			apply('tool.use', { tool_use_id: 'read-1', name: 'Read', input: { file_path: '/a' } });
			const before = apply('tool.result', { tool_use_id: 'read-1', output: 'ok' });
			const start = apply('assistant.text_delta', { text: 'Found it:' });
			const steered = apply('message.user', { content: 'Also check prod' });
			const growing = apply('assistant.text_delta', { text: ' more' });
			const prose = growing.findLast((row) => row.role === 'assistant' && row.type === 'text');
			expect(prose?.streaming).toBe(true);
			expect(prose?.content).toBe('Found it: more');
			expect(growing.at(-1)?.role).toBe('user');
			const hidden = walk([before, start, steered, growing]);
			// The finished read keeps its line until prose starts, then folds.
			expect(hidden[0]).toEqual([]);
			expect(hidden[1]).toHaveLength(1);
			expect(hidden[2]).toEqual(hidden[1]);
			expect(hidden[3]).toEqual(hidden[1]);
		});

		it('keeps the latest call on screen without started prose, and the steer changes nothing', () => {
			expect(walk([[prompt, read], [prompt, read, steer]])).toEqual([SHOWN, SHOWN]);
		});

		it('keeps a protected row protected, and the prior finding on screen', () => {
			const finding = text('Found:\n- a shared token');
			const worker = msg({ id: 'worker', type: 'subagent', role: 'assistant', agentName: 'Reviewer', agentStatus: 'running', toolId: 'task-1' });
			const rows = [prompt, read, finding, worker, started, steer];
			const shown = collapsedVisibleMessages(buildDisplayItems(rows, LIVE));
			expect(shown).toEqual([prompt, finding, worker, started, steer]);
		});
	});
});

describe('a page shown with ShowPage', () => {
	const call = (over: Partial<ChatMessage>) => tool({
		toolName: 'mcp__builtins__ShowPage', toolInput: { title: 'Weekly signups' }, ...over
	});
	const page = () => call({ toolStatus: 'complete', toolResult: JSON.stringify({ success: true, page_id: 'a'.repeat(64) }) });

	it('stays in view beside the answer, live and settled, while the work around it folds', () => {
		const prompt = user('How did signups go?');
		const [shown, answer] = [page(), text('Signups doubled.')];
		const failed = call({ toolStatus: 'error', toolResult: '{"success": false}' });
		expect(isProtectedRow(shown)).toBe(true);
		expect(isProtectedRow(failed)).toBe(false);
		for (const options of [LIVE, SETTLED]) {
			const items = buildDisplayItems([prompt, tool(), failed, shown, tool(), answer], options);
			expect(collapsedVisibleMessages(items).filter((m) => m !== prompt)[0], JSON.stringify(options)).toBe(shown);
			expect(collapsedVisibleMessages(items)).toContain(answer);
		}
	});

	it('stays in view when it ends the turn', () => {
		const shown = page();
		const items = buildDisplayItems([user('Chart it'), tool(), text('Signups doubled.'), shown], SETTLED);
		expect(collapsedVisibleMessages(items)).toContain(shown);
	});
});

describe('hand-off: one transcript row', () => {
	const handOff = () => tool({
		toolName: 'mcp__fluid_bundled__mcp__builtins__HandOffSession',
		toolInput: { worker: 'DesktopWorker', note: 'Finish the review' },
		toolResult: JSON.stringify({ queued: true, worker: 'DesktopWorker', message: 'Hand-off to DesktopWorker is queued.' })
	});
	const record = (status: string, content: string) => msg({
		role: 'system', type: 'system', content, systemSubtype: 'handoff',
		systemData: { status, worker: 'DesktopWorker', content }
	});
	/** Every row the transcript draws, in or out of a work log. */
	const drawn = (items: DisplayItem[]) => items.flatMap((item) =>
		item.kind === 'message' ? [item.message]
		: item.kind === 'system_group' ? item.messages
		: item.sequence.map((entry) => entry.message));

	it('draws the call once and none of the later records, live or settled', () => {
		const call = handOff();
		const started = record('started', 'Handing off to DesktopWorker.');
		const moved = record('moved', 'Handed off to DesktopWorker. This chat continues there on the same branch.');
		const messages = [user('Hand this off'), tool(), call, text('Wrapping up here.'), started, moved];
		for (const isStreaming of [true, false]) {
			const model = buildTranscriptModel(messages, { isStreaming, groupingEnabled: true });
			const rows = drawn(model.items);
			expect(rows).toContain(call);
			expect(rows).not.toContain(started);
			expect(rows).not.toContain(moved);
			expect(model.handoffs.byAnchor.get(call)?.phase).toBe('done');
		}
	});

	it('the call never folds behind a settled work log', () => {
		const call = handOff();
		const model = buildTranscriptModel([user('go'), tool(), call, text('Done.')], { isStreaming: false, groupingEnabled: true });
		const log = model.items.find((item) => item.kind === 'work_log');
		const entry = log?.kind === 'work_log' ? log.sequence.find((e) => e.message === call) : undefined;
		expect(entry?.hiddenWhenCollapsed).toBe(false);
	});
});

describe('generated media outside the fold (#784)', () => {
	const art = (hash: string) => `/api/v1/artifacts/${hash}?session_id=s-784`;
	const price = { currency: 'USD', amount: '0.04', total: '0.04', status: 'estimated' };
	// The unified tools' envelope (app/core/generation_resolver.py).
	const unified = (output: Record<string, unknown>) =>
		JSON.stringify({ status: 'completed', success: true, price, result: { success: true, ...output } });
	const generation = (result: string, over: Partial<ChatMessage> = {}) =>
		tool({ toolName: 'mcp__ai-tools__generateImage', toolInput: { prompt: 'a lighthouse' }, toolResult: result, ...over });
	const settled = (messages: ChatMessage[]) => {
		const fold = settledFolds(buildDisplayItems(messages, SETTLED))[0];
		if (fold?.kind !== 'work_log') throw new Error('expected a settled work log');
		return fold;
	};
	const entryOf = (fold: ReturnType<typeof settled>, message: ChatMessage) =>
		fold.sequence.find((entry) => entry.message.id === message.id)!;

	it('keeps a single generated image visible, out of the collapsed fold', () => {
		const made = generation(unified({ image_url: art('one') }));
		const fold = settled([user('draw it'), tool(), made, text('Done.')]);
		expect(entryOf(fold, made).hiddenWhenCollapsed).toBe(false);
		expect(fold.folded.map((entry) => entry.message.id)).not.toContain(made.id);
		expect(fold.gallery).toEqual([]);
	});

	it('keeps the old top-level result shape visible too', () => {
		const made = generation(JSON.stringify({ success: true, image_url: '/api/generated-images/by-path?path=/w/cat.png' }));
		const fold = settled([user('draw it'), tool(), made, text('Done.')]);
		expect(entryOf(fold, made).hiddenWhenCollapsed).toBe(false);
	});

	it('puts two or more generated images in the gallery and folds their rows', () => {
		const a = generation(unified({ image_url: art('a') }));
		const b = generation(unified({ image_url: art('b'), images: [{ image_url: art('b') }, { image_url: art('c') }] }));
		const fold = settled([user('draw three'), a, b, text('Here they are.')]);
		expect(fold.gallery?.map((item) => item.src)).toEqual([art('a'), art('b'), art('c')]);
		for (const row of [a, b]) {
			expect(entryOf(fold, row).hiddenWhenCollapsed).toBe(true);
			expect(entryOf(fold, row).inGallery).toBe(true);
		}
	});

	it('shows an image the reply also embeds only once: the reply keeps it, the row folds', () => {
		const made = generation(unified({ image_url: art('one') }));
		const answer = text(`Here is your lighthouse.\n\n![Lighthouse](${art('one')})`);
		const fold = settled([user('draw it'), made, answer]);
		// One source, so no gallery: the visible reply shows it.
		expect(fold.gallery).toEqual([]);
		expect(entryOf(fold, answer).hiddenWhenCollapsed).toBe(false);
		expect(entryOf(fold, made).hiddenWhenCollapsed).toBe(true);
		// Expanded, the row leaves the same picture to the reply.
		expect(entryOf(fold, made).mediaInProse).toEqual({ collapsed: [art('one')], open: [art('one')] });
	});

	it('keeps the row visible when the only embed is in prose that folds', () => {
		const made = generation(unified({ image_url: art('one') }));
		const narration = text(`Made it: ![x](${art('one')})`);
		const fold = settled([user('draw it'), made, narration, tool(), text('All done.')]);
		expect(entryOf(fold, narration).hiddenWhenCollapsed).toBe(true);
		expect(entryOf(fold, made).hiddenWhenCollapsed).toBe(false);
		// Collapsed, nothing else shows it; opened, the narration does.
		expect(entryOf(fold, made).mediaInProse).toEqual({ collapsed: [], open: [art('one')] });
	});

	it.each([
		['refused', { status: 'refused', success: false, price, reason: 'image_provider_restricted' }],
		['skipped', { status: 'skipped', success: false, price, reason: 'needs_confirmation' }],
		['needs-confirmation', { status: 'needs-confirmation', success: false, price, confirmation_token: 'tok' }]
	])('folds a %s generation call with no media', (_label, body) => {
		const refused = generation(JSON.stringify(body));
		const fold = settled([user('draw it'), refused, text('It was refused.')]);
		expect(entryOf(fold, refused).hiddenWhenCollapsed).toBe(true);
		expect(fold.gallery).toEqual([]);
	});

	it('folds an errored generation and never treats a running one as media', () => {
		const failed = generation(unified({ image_url: art('x') }), { toolStatus: 'error' });
		const fold = settled([user('draw it'), failed, text('Failed.')]);
		expect(entryOf(fold, failed).hiddenWhenCollapsed).toBe(true);
		const running = generation(unified({ image_url: art('y') }), { toolStatus: 'running', streaming: true });
		const live = buildDisplayItems([user('draw it'), running], LIVE);
		expect(live.some((item) => item.kind === 'work_log' && item.gallery?.length)).toBe(false);
	});

	it('leaves the picture to the reply on a flat row when grouping is off (#792)', () => {
		const made = generation(unified({ image_url: art('one') }));
		const answer = text(`Here it is: ![Lighthouse](${art('one')} "Lighthouse")`);
		const items = buildDisplayItems([user('draw it'), made, answer], { ...SETTLED, groupingEnabled: false });
		const row = items.find((item) => item.kind === 'message' && item.message.id === made.id);
		expect(row?.kind === 'message' && [...(row.hiddenMedia ?? [])]).toEqual([art('one')]);
		// The reply is the one copy, and it renders flat (always visible).
		expect(items.some((item) => item.kind === 'message' && item.message.id === answer.id)).toBe(true);
	});

	it('keeps the picture on a flat row when no finished prose shows it (#792)', () => {
		const made = generation(unified({ image_url: art('one') }));
		const streaming = { ...text(`![x](${art('one')})`), streaming: true };
		for (const rows of [[user('draw it'), made, text('Done.')], [user('draw it'), made, streaming]]) {
			const items = buildDisplayItems(rows, { ...SETTLED, groupingEnabled: false });
			const row = items.find((item) => item.kind === 'message' && item.message.id === made.id);
			expect(row?.kind === 'message' && row.hiddenMedia).toBeFalsy();
		}
	});

	it('leaves the picture to the reply in a turn with no prompt (#792)', () => {
		const made = generation(unified({ image_url: art('one') }));
		const answer = text(`![Lighthouse](<${art('one')}>)`);
		for (const options of [SETTLED, LIVE]) {
			const items = buildDisplayItems([made, answer], options);
			const row = items.find((item) => item.kind === 'message' && item.message.id === made.id);
			expect(row?.kind === 'message' && [...(row.hiddenMedia ?? [])]).toEqual([art('one')]);
		}
	});

	it('hands a live picture to folded prose only through the run that folds it (#792)', () => {
		const made = generation(unified({ image_url: art('one') }));
		const narration = text(`Made it: ![x](${art('one')})`);
		const log = liveLog(buildDisplayItems([user('draw it'), made, narration, tool(), text('Next step.'), tool()], LIVE))!;
		const narrated = log.sequence.find((entry) => entry.message.id === narration.id)!;
		expect(narrated.foldsInRun).toBe(true);
		const entry = log.sequence.find((e) => e.message.id === made.id)!;
		// Folded, nothing else shows it: the row keeps it. Opened, the run's prose does.
		expect(entry.foldsInRun).toBeFalsy();
		expect(entry.mediaInProse?.collapsed).toEqual([]);
		expect(entry.mediaInProse?.runs).toEqual({ [narrated.run!]: [art('one')] });
		expect(log.runs?.some((run) => run.index === narrated.run)).toBe(true);
	});
});
