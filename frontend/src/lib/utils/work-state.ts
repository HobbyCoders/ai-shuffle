import type { WorkState } from '$lib/components/ui/StateIcon.svelte';

/** The words tools, agents, swarms, plans and git steps use for where they stand. */
const STATES: Record<string, WorkState> = {
	pending: 'idle',
	queued: 'idle',
	waiting: 'idle',
	starting: 'handoff',
	running: 'active',
	in_progress: 'active',
	complete: 'done',
	completed: 'done',
	done: 'done',
	error: 'failed',
	failed: 'failed',
	blocked: 'blocked',
	cancelled: 'cancelled',
	interrupted: 'cancelled',
	killed: 'cancelled',
	skipped: 'cancelled',
	stopped: 'cancelled'
};

/** The glyph for a status word. One the app does not know draws as not started. */
export function workState(status: string | null | undefined): WorkState {
	return STATES[status ?? ''] ?? 'idle';
}
