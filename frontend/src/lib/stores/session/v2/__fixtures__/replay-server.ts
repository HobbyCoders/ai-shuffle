/**
 * The `/events` replay for tests: one stored log, answered the way the server
 * answers it (app/core/transcript_replay.py, app/db/session_events.py). `replay-frames.json` is made by
 * the real server code and pins this copy (feed-controller-window.test.ts,
 * tests/api/test_events_sse_replay_frames_contract.py).
 */

export type StoredEvent = Record<string, unknown> & { seq: number; type: string };

const isObject = (v: unknown): v is Record<string, unknown> => !!v && typeof v === 'object';

/** The text a chunk row of a subagent adds; null for a row that is not one. */
function progressText(row: StoredEvent): string | null {
	if (row.type !== 'subagent.progress' || row.kind === 'tool_use' || row.kind === 'tool_result') return null;
	const inner = isObject(row.payload) ? row.payload : {};
	const value = row.note ?? inner.text ?? inner.content;
	return typeof value === 'string' ? value : '';
}

/** What joins `row` to a run of its neighbours, or null when it stands alone. */
function runKey(row: StoredEvent): string | null {
	if (progressText(row) !== null) return `progress|${row.task_id}`;
	if (row.type === 'assistant.text_delta' || row.type === 'assistant.thinking_delta') {
		return `${row.type}|${row.turn_id}`;
	}
	return row.type === 'tool.input_delta' ? `${row.type}|${row.turn_id}|${row.tool_use_id}` : null;
}

function merged(run: StoredEvent[]): StoredEvent {
	const seq = run[run.length - 1].seq;
	if (run[0].type === 'subagent.progress') {
		if (run.length === 1) return run[0];
		const first = run.find((row) => progressText(row)) ?? run[0];
		const { text: _text, ...inner } = isObject(first.payload) ? first.payload : {};
		const row: StoredEvent = { ...first, payload: { ...inner, content: run.map(progressText).join('') }, seq };
		delete row.note;
		return row;
	}
	const field = run[0].type === 'tool.input_delta' ? 'partial_json' : 'text';
	const name = run.find((row) => row.name)?.name;
	return { ...run[0], [field]: run.map((row) => row[field] ?? '').join(''), ...(name ? { name } : {}), seq };
}

/** The frames a replay of `log` past `from` sends. */
export function replayFrames(log: readonly StoredEvent[], from: number): StoredEvent[] {
	const toolUse = new Map<string, number>();
	for (const row of log) if (row.type === 'tool.use') toolUse.set(`${row.turn_id}|${row.tool_use_id}`, row.seq);
	const frames: StoredEvent[] = [];
	let run: StoredEvent[] = [];
	let key: string | null = null;
	const close = () => {
		if (run.length) frames.push(merged(run));
		run = [];
		key = null;
	};
	for (const row of log) {
		if (row.seq <= from) continue;
		if (row.type === 'tool.input_delta' && row.seq < (toolUse.get(`${row.turn_id}|${row.tool_use_id}`) ?? 0)) {
			if (run[0]?.type !== 'subagent.progress') close();
			continue;
		}
		const next = runKey(row);
		if (next === null || next !== key) close();
		if (next === null) {
			frames.push(row);
		} else {
			run.push(row);
			key = next;
		}
	}
	close();
	return frames;
}

/** The seqs a window may open at: the first start of every turn that still
 *  shows its own prompt (`get_tail_window_start`, for any size). */
export function windowStarts(log: readonly StoredEvent[]): number[] {
	const cuts = log.filter((e) => e.type === 'transcript.rewound').map((e) => [e.seq, e.from_seq as number]);
	const survives = (seq: number) => !cuts.some(([at, from]) => seq < at && seq >= from);
	const seen = new Set<unknown>();
	return log.filter((e, i) => {
		if (e.type !== 'turn.started' || seen.has(e.turn_id)) return false;
		seen.add(e.turn_id);
		if (!survives(e.seq) || String(e.turn_id).startsWith('voice-')) return false;
		for (const next of log.slice(i + 1)) {
			if (next.type === 'turn.started') return false;
			if (next.type === 'message.user' && next.turn_id === e.turn_id && next.checkpoint_backed !== false) {
				return survives(next.seq);
			}
		}
		return false;
	}).map((e) => e.seq);
}
