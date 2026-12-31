import type { Session } from '$lib/api/sessions';
import type { Task } from '$lib/stores/types';

interface OpenChat { sessionId: string | null; isStreaming: boolean; activeTasks: readonly Task[] }

const atWork = (state: OpenChat) => state.isStreaming || state.activeTasks.some(task => task.status === 'running');

/** The open chat's row. A key's chat, opened from Settings, is listed apart
 * from the sidebar's. */
export function openChatRow(sessionId: string | null | undefined, listed?: readonly Session[], ofApiUsers?: readonly Session[]): Session | undefined {
	const mine = (row: Session) => row.id === sessionId;
	return listed?.find(mine) ?? ofApiUsers?.find(mine);
}

/** When the open chat wakes itself (`next_wake_at`), while that is all it waits
 * for: its turn is over and nothing of it runs. The running-tasks list shows
 * the wake-up and cancels it; the composer offers no Stop for it, which would
 * say the chat still works. Null once anything runs, and Stop covers both. */
export function scheduledWake(
	state: OpenChat,
	row?: Pick<Session, 'id' | 'is_remote' | 'remote_runtime_state' | 'start_queued' | 'parked_task_kind' | 'next_wake_at'>
): string | null {
	if (atWork(state) || !state.sessionId || row?.id !== state.sessionId) return null;
	if (row.start_queued || row.parked_task_kind) return null;
	if (row.is_remote && row.remote_runtime_state !== 'parked') return null;
	return row.next_wake_at ?? null;
}

/** Stop is session-scoped: foreground streaming is not the only live work.
 * Network runtime summaries deliberately do not populate local execution tables
 * or mutate the transcript reducer. Use them only to expose the control. */
export function hasStoppableWork(
	state: OpenChat,
	row?: Pick<Session, 'id' | 'is_remote' | 'controllable' | 'remote_runtime_state' | 'has_running_tasks' | 'start_queued' | 'parked_task_kind' | 'next_wake_at'>
): boolean {
	if (atWork(state)) return true;
	if (!state.sessionId || row?.id !== state.sessionId || row.controllable === false) return false;
	if (scheduledWake(state, row)) return false;
	if (row.has_running_tasks || row.start_queued) return true;
	if (!row.is_remote) return false;
	return row.remote_runtime_state === 'working'
		|| row.remote_runtime_state === 'parked'
		|| row.remote_runtime_state === 'permission'
		|| row.remote_runtime_state === 'question';
}
