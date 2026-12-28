import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, createEvent, fireEvent, render, screen } from '@testing-library/svelte';
import { platform } from '$lib/stores/platform.svelte';

const mocks = vi.hoisted(() => {
	function store<T>(initial: T) {
		let value = initial;
		const subscribers = new Set<(next: T) => void>();
		return {
			get current() { return value; },
			subscribe(run: (next: T) => void) {
				run(value);
				subscribers.add(run);
				return () => subscribers.delete(run);
			},
			set(next: T) {
				value = next;
				for (const run of subscribers) run(value);
			},
		};
	}

	return {
		activeSession: store({ sessionId: null as string | null }),
		setSessionActive: vi.fn(),
		setSessionArchived: vi.fn(),
		banner: vi.fn((..._args: unknown[]) => 'banner-1'),
		dismissLive: vi.fn(),
		deleteSession: vi.fn(),
		renameSession: vi.fn(),
		loadSessions: vi.fn(),
		forkSession: vi.fn(),
		newChat: vi.fn(),
		setTitle: vi.fn(),
		toastPush: vi.fn(),
		remember: vi.fn(),
		gitCurrent: {
			hydrated: true,
			sessionId: null as string | null,
			projectId: null as string | null,
			worktreeId: null as string | null,
			status: null as Record<string, unknown> | null,
			diffStats: null as Record<string, unknown> | null,
		},
		watch: vi.fn(() => () => {}),
		getSessionGit: vi.fn(() => null as Record<string, unknown> | null),
		getProviders: vi.fn((): { id: string; provider_type: string; name: string; auth_mode?: string }[] => []),
	};
});

vi.mock('$lib/stores/app-data.svelte', () => ({
	appData: {
		setSessionActive: mocks.setSessionActive,
		setSessionArchived: mocks.setSessionArchived,
		deleteSession: mocks.deleteSession,
		renameSession: mocks.renameSession,
		loadSessions: mocks.loadSessions,
	},
}));

vi.mock('$lib/stores/active-session', () => ({
	activeSession: Object.assign(mocks.activeSession, {
		newChat: mocks.newChat,
		setTitle: mocks.setTitle,
	}),
}));

vi.mock('$lib/constants/models', async (importOriginal) => ({
	...await importOriginal<typeof import('$lib/constants/models')>(),
	getProviders: mocks.getProviders,
}));

vi.mock('$lib/api/client', () => ({
	forkSession: mocks.forkSession,
	getErrorMessage: (_e: unknown, fallback: string) => fallback,
}));

vi.mock('$lib/stores/notifications', () => ({
	notify: Object.assign(mocks.toastPush, { banner: mocks.banner, dismissLive: mocks.dismissLive }),
}));

// The card reads the real git store only for the session open in the main
// panel, and leases a poll from the sidebar's own store for every other active
// card. Both are stubbed so a row renders without touching the network.
vi.mock('$lib/stores/git.svelte', () => ({
	git: {
		get current() {
			return mocks.gitCurrent;
		},
	},
}));

vi.mock('$lib/stores/session-git-state.svelte', () => ({
	sessionGitState: {
		watch: mocks.watch,
		remember: mocks.remember,
		get: mocks.getSessionGit,
	},
}));

import SessionCard from './SessionCard.svelte';
import type { SessionCardStatus } from './session-card-data';

/** A canonical `GitStatus`, trimmed to what the card actually reads. */
function gitStatus(over: Record<string, unknown> = {}) {
	return {
		is_git_repo: true,
		has_changes: false,
		ahead: 0,
		unpushed: null as number | null,
		default_branch: 'main',
		...over,
	};
}

function session(overrides: Record<string, unknown> = {}) {
	return {
		id: 'session-a',
		profile_id: 'default',
		project_id: 'project-a',
		title: 'Sidebar work',
		status: 'active',
		is_active: true,
		total_cost_usd: 0,
		total_tokens_in: 0,
		total_tokens_out: 0,
		cache_creation_tokens: 0,
		cache_read_tokens: 0,
		context_tokens: 0,
		turn_count: 1,
		tags: [],
		parent_session_id: null,
		fork_point_message_index: null,
		has_forks: false,
		created_at: '2026-08-20T12:00:00Z',
		updated_at: '2026-08-20T12:05:00Z',
		is_remote: false,
		...overrides,
	};
}

function renderCard(overrides: Record<string, unknown> = {}, propOverrides: Record<string, unknown> = {}) {
	const onOpen = vi.fn();
	const onSettled = vi.fn();
	const row = session(overrides);
	const result = render(SessionCard, {
		props: {
			session: row as never,
			status: row.is_active ? 'done' : 'idle',
			projectLabel: 'Project A',
			active: false,
			now: Date.parse('2026-08-20T12:06:00Z'),
			onOpen,
			onSettled,
			...propOverrides,
		},
	});
	return { onOpen, onSettled, ...result };
}

beforeEach(() => {
	vi.clearAllMocks();
	Object.defineProperty(window, 'matchMedia', {
		writable: true,
		value: vi.fn().mockImplementation(() => ({
			matches: false,
			addEventListener: vi.fn(),
			removeEventListener: vi.fn(),
		})),
	});
	mocks.activeSession.set({ sessionId: null });
	mocks.gitCurrent.hydrated = true;
	mocks.gitCurrent.sessionId = null;
	mocks.gitCurrent.projectId = null;
	mocks.gitCurrent.worktreeId = null;
	mocks.gitCurrent.status = null;
	mocks.gitCurrent.diffStats = null;
	mocks.watch.mockReturnValue(() => {});
	mocks.getSessionGit.mockReturnValue(null);
	mocks.setSessionActive.mockResolvedValue(undefined);
	mocks.setSessionArchived.mockResolvedValue(undefined);
	mocks.deleteSession.mockResolvedValue(undefined);
	mocks.renameSession.mockResolvedValue(undefined);
	mocks.loadSessions.mockResolvedValue(undefined);
	mocks.forkSession.mockResolvedValue({ session_id: 'forked-session' });
});

afterEach(() => {
	cleanup();
	platform.set('desktop');
});

describe('SessionCard snooze', () => {
	const NOW = Date.parse('2026-08-20T12:06:00Z');
	const until = new Date(NOW + 2 * 3_600_000).toISOString();

	it('offers no Snooze without a picker to open', () => {
		renderCard({ is_active: true });
		expect(screen.queryByTitle('Snooze chat')).toBeNull();
	});

	it('shows the wake time on a snoozed row and offers Unsnooze, Snooze and Settle', async () => {
		const onSnooze = vi.fn();
		renderCard({ is_active: false, snoozed_until: until }, { onSnooze, status: 'idle', compact: true });
		const label = document.querySelector('.say')?.textContent ?? '';
		expect(label).toMatch(/^until /);
		expect(document.querySelector('.details')?.textContent).toContain(`Snoozed ${label}`);
		const buttons = Array.from(document.querySelectorAll('.hover-acts button')).map((b) => b.getAttribute('title'));
		expect(buttons).toEqual(['Unsnooze: move to Active', 'Snooze chat', 'Settle chat']);
		// Snooze on a snoozed row picks a new wake time.
		await fireEvent.click(screen.getByTitle('Snooze chat'));
		expect(onSnooze).toHaveBeenCalledWith('session-a');
		expect(mocks.setSessionActive).not.toHaveBeenCalled();
		await fireEvent.click(screen.getByTitle('Unsnooze: move to Active'));
		expect(mocks.setSessionActive).toHaveBeenCalledWith('session-a', true);
		await fireEvent.click(screen.getByTitle('Settle chat'));
		expect(mocks.setSessionActive).toHaveBeenLastCalledWith('session-a', false);
	});

	it('drops the label and offers the Active actions once the time has passed', () => {
		renderCard({ is_active: false, snoozed_until: until }, { onSnooze: vi.fn(), now: NOW + 3 * 3_600_000 });
		expect(document.querySelector('.say')?.textContent ?? '').not.toContain('until');
		expect(screen.getByTitle('Settle chat')).toBeTruthy();
		expect(screen.getByTitle('Snooze chat')).toBeTruthy();
	});
});

describe('SessionCard right-click menu', () => {
	function rightClick(target: Element, init: MouseEventInit & { pointerType?: string } = {}) {
		const { pointerType, ...mouse } = init;
		const event = createEvent.contextMenu(target, { bubbles: true, cancelable: true, clientX: 40, clientY: 60, ...mouse });
		if (pointerType !== undefined) Object.defineProperty(event, 'pointerType', { value: pointerType });
		fireEvent(target, event);
		return event;
	}

	it('asks the list for the menu at the cursor, instead of the browser menu', () => {
		const onContextMenu = vi.fn();
		const { onOpen } = renderCard({}, { onContextMenu });
		const event = rightClick(document.querySelector('.scard')!, { pointerType: 'mouse' });
		expect(event.defaultPrevented).toBe(true);
		expect(onContextMenu).toHaveBeenCalledExactlyOnceWith('session-a', 40, 60);
		expect(onOpen).not.toHaveBeenCalled();
	});

	it.each([
		['a touch long press', { pointerType: 'touch' }, {}, 'desktop'],
		['a pen long press', { pointerType: 'pen' }, {}, 'desktop'],
		['selection mode', { pointerType: 'mouse' }, { selecting: true }, 'desktop'],
		['the phone app', { pointerType: 'mouse' }, {}, 'mobile'],
	] as const)('leaves %s alone', (_name, init, props, shell) => {
		platform.set(shell);
		const onContextMenu = vi.fn();
		renderCard({}, { onContextMenu, ...props });
		const event = rightClick(document.querySelector('.scard')!, init);
		expect(event.defaultPrevented).toBe(false);
		expect(onContextMenu).not.toHaveBeenCalled();
	});
});

describe('SessionCard actions', () => {
	it('settles an active session without opening it', async () => {
		const { onOpen } = renderCard();

		await fireEvent.click(screen.getByTitle('Settle chat'));

		expect(mocks.setSessionActive).toHaveBeenCalledWith('session-a', false);
		expect(onOpen).not.toHaveBeenCalled();
	});

	it('fires onSettled when the OPEN session is settled', async () => {
		const { onSettled } = renderCard({ is_active: true }, { active: true });

		await fireEvent.click(screen.getByTitle('Settle chat'));

		expect(mocks.setSessionActive).toHaveBeenCalledWith('session-a', false);
		expect(onSettled).toHaveBeenCalledOnce();
	});

	it.each([true, false])('keeps the mobile session and drawer open when settling (open=%s)', async (active) => {
		platform.set('mobile');
		const { onSettled, onOpen } = renderCard({ is_active: true }, { active });

		await fireEvent.click(screen.getByTitle('Settle chat'));

		expect(mocks.setSessionActive).toHaveBeenCalledWith('session-a', false);
		// The mobile shell's onSettled callback creates a new chat AND closes
		// the drawer. Neither navigation callback should run for this action.
		expect(onSettled).not.toHaveBeenCalled();
		expect(onOpen).not.toHaveBeenCalled();
	});

	it('does not navigate after a failed settle', async () => {
		mocks.setSessionActive.mockRejectedValueOnce(new Error('offline'));
		const { onSettled, onOpen } = renderCard({ is_active: true }, { active: true });

		await fireEvent.click(screen.getByTitle('Settle chat'));

		expect(onSettled).not.toHaveBeenCalled();
		expect(onOpen).not.toHaveBeenCalled();
		expect(mocks.toastPush).toHaveBeenCalledWith('Failed to update session', { severity: 'error' });
	});

	it('names the server reason when a settle is refused (#1621)', async () => {
		mocks.setSessionActive.mockRejectedValueOnce({
			status: 503,
			detail: "DesktopWorker, the worker that runs this session, can't be reached right now. Try again once it is back online.",
		});
		renderCard({ is_active: true }, { active: true });

		await fireEvent.click(screen.getByTitle('Settle chat'));

		expect(mocks.toastPush).toHaveBeenCalledWith(
			"Failed to update session: DesktopWorker, the worker that runs this session, can't be reached right now. Try again once it is back online.",
			{ severity: 'error' },
		);
	});

	it("doesn't fire onSettled when a background session is settled", async () => {
		const { onSettled } = renderCard({ is_active: true }, { active: false });

		await fireEvent.click(screen.getByTitle('Settle chat'));

		expect(mocks.setSessionActive).toHaveBeenCalledWith('session-a', false);
		expect(onSettled).not.toHaveBeenCalled();
	});

	it('moves a settled session back to Active', async () => {
		renderCard({ is_active: false });

		await fireEvent.click(screen.getByTitle('Move to Active'));

		expect(mocks.setSessionActive).toHaveBeenCalledWith('session-a', true);
	});

	// ── The clock: how long ago at rest, the total worked while running ───────
	// The total working time (#1619) leaves out idle time and never restarts; the
	// current stretch is in the clock's hover title.
	const timerOf = (container: HTMLElement) => container.querySelector('.timer');

	it('shows how long ago a done card last did anything, with the working total in the title', () => {
		const { container } = renderCard({ work_ms: 754_000, updated_at: '2026-08-20T11:47:00Z' }, { status: 'done' });

		expect(timerOf(container)?.textContent).toBe('19m ago');
		expect(timerOf(container)?.getAttribute('title')).toBe('Last activity 19m ago · total working time 12m 34s');
	});

	it('shows the total worked while running, and this stretch in the title', () => {
		// Banked 1h earlier, the current turn started 2m before `now`.
		const { container } = renderCard(
			{ work_ms: 3_600_000, work_started_at: '2026-08-20T12:04:00Z' },
			{ status: 'working' }
		);

		expect(timerOf(container)?.textContent).toBe('1h 02m');
		expect(timerOf(container)?.getAttribute('title')).toBe('Total working time 1h 02m 00s · this stretch 2m 00s');
	});

	it('never starts over when a parked chat wakes, however often', async () => {
		// Each wake and each park banks the stretch before it and opens a new one.
		const { container, rerender } = renderCard(
			{ work_ms: 1_800_000, work_started_at: '2026-08-20T12:05:00Z' },
			{ status: 'parked' }
		);
		expect(timerOf(container)?.textContent).toBe('31m');

		await rerender({
			now: Date.parse('2026-08-20T12:10:05Z'),
			session: session({ work_ms: 2_100_000, work_started_at: '2026-08-20T12:10:00Z' }) as never,
			status: 'working'
		} as never);
		expect(timerOf(container)?.textContent).toBe('35m 05s');

		await rerender({
			now: Date.parse('2026-08-20T12:12:00Z'),
			session: session({ work_ms: 2_160_000, work_started_at: '2026-08-20T12:11:00Z' }) as never,
			status: 'parked'
		} as never);
		expect(timerOf(container)?.textContent).toBe('37m');
	});

	it('says when a chat blocked on a prompt last did anything, never the lifetime total', async () => {
		// An hour banked earlier. The server banks the turn and clears its start
		// while the user decides; nothing records when the prompt went up, so
		// the row gives its last activity (12:05, a minute ago) and calls it that.
		const { container, rerender } = renderCard(
			{ work_ms: 3_720_000, work_started_at: null },
			{ status: 'needs_permission' }
		);
		expect(timerOf(container)?.textContent).toBe('1m ago');
		expect(timerOf(container)?.getAttribute('title')).toBe('Last activity 1m ago · total working time 1h 02m 00s');

		// So does a running row that carries no start.
		await rerender({ status: 'parked' } as never);
		expect(timerOf(container)?.textContent).toBe('1m ago');
		expect(timerOf(container)?.getAttribute('title')).toBe('Last activity 1m ago · total working time 1h 02m 00s');

		// A wake turn starts: the clock carries on from what was worked before.
		await rerender({
			now: Date.parse('2026-08-20T13:06:00Z'),
			session: session({ work_ms: 90_000, work_started_at: '2026-08-20T13:05:30Z' }) as never,
			status: 'working',
		} as never);
		expect(timerOf(container)?.textContent).toBe('2m 00s');
	});

	it('keeps counting while parked on background work', async () => {
		// Parked at 12:05 with 90s banked; the server keeps the park's segment open.
		const { container, rerender } = renderCard(
			{ work_ms: 90_000, work_started_at: '2026-08-20T12:05:00Z' },
			{ status: 'parked' }
		);
		expect(timerOf(container)?.textContent).toBe('2m');

		// Ten minutes later the background work is still running.
		await rerender({ now: Date.parse('2026-08-20T12:16:00Z') } as never);
		expect(timerOf(container)?.textContent).toBe('12m');
		expect(timerOf(container)?.getAttribute('title')).toBe('Total working time 12m 30s · this stretch 11m 00s');
	});

	it('treats a chat that asked in prose as at rest', () => {
		const { container } = renderCard({ work_ms: 754_000, updated_at: '2026-08-20T12:03:00Z' }, { status: 'await' });

		expect(timerOf(container)?.textContent).toBe('3m ago');
	});
});

describe('SessionCard state word', () => {
	const word = (container: HTMLElement) => container.querySelector('.l2 .say')?.textContent || null;

	it.each([
		['working', {}, {}, 'Working'],
		['working', {}, { compacting: true }, 'Compacting'],
		['queued', {}, {}, 'Queued'],
		['parked', { parked_task_kind: 'agent' }, {}, 'Agents running'],
		['parked', { parked_task_kind: 'shell' }, {}, 'Command running'],
		['parked', {}, {}, 'Background work'],
		['needs_permission', {}, {}, 'Wants your approval'],
		['has_question', {}, {}, 'Asked a question'],
		['await', {}, {}, 'Waiting for your reply'],
		['failed', {}, {}, 'Stopped with an error'],
		['stopped', {}, {}, 'Stopped'],
		['offline', {}, {}, 'Offline'],
		['done', { work_ms: 60_000 }, {}, 'Done'],
		['pr', { work_ms: 60_000 }, { unread: true }, 'New reply, PR open'],
	] as const)('says %s %j %j as "%s" on line two', (status, row, props, expected) => {
		const { container } = renderCard(row, { status, ...props });
		expect(word(container)).toBe(expected);
	});

	it('says what the open chat wants before anything else', () => {
		const { container } = renderCard({}, { status: 'has_question', saying: 'Which colour should the banner use?' });
		expect(word(container)).toBe('Which colour should the banner use?');
	});

	it('marks an unopened result with more than colour, and only on a finished chat', () => {
		const fresh = renderCard({ work_ms: 60_000 }, { status: 'done', unread: true });
		expect(fresh.container.querySelector('.scard')?.classList.contains('fresh')).toBe(true);
		cleanup();
		const running = renderCard({ work_ms: 60_000 }, { status: 'working', unread: true });
		expect(running.container.querySelector('.scard')?.classList.contains('fresh')).toBe(false);
		expect(word(running.container)).toBe('Working');
	});

	it('says nothing for a chat that never worked, or for how a settled one ended', () => {
		expect(word(renderCard({ work_ms: 0, turn_count: 0 }, { status: 'done' }).container)).toBeNull();
		cleanup();
		// A turn that ran is done, however little working time was banked for it.
		expect(word(renderCard({ work_ms: 0, turn_count: 1 }, { status: 'done' }).container)).toBe('Done');
		cleanup();
		expect(word(renderCard({ work_ms: 60_000, is_active: false }, { status: 'done', compact: true }).container)).toBe('Worked 1m');
		cleanup();
		expect(word(renderCard({ is_active: false }, { status: 'stopped', compact: true }).container)).toBeNull();
		cleanup();
		// A state still in force speaks even on a settled row.
		expect(word(renderCard({ is_active: false }, { status: 'working', compact: true }).container)).toBe('Working');
	});

	it('draws how the chat stands as one line, and says in words what the line cannot', () => {
		const read = (status: SessionCardStatus) => {
			const { container } = renderCard({}, { status });
			const facts = [container.querySelector('.lead [data-state]')?.getAttribute('data-state'), container.querySelector('.say')?.textContent];
			cleanup();
			return facts;
		};
		expect(read('working')).toEqual(['working', 'Working']);
		expect(read('needs_permission')).toEqual(['needs', 'Wants your approval']);
		expect(read('failed')).toEqual(['failed', 'Stopped with an error']);
		expect(read('queued')).toEqual(['done', 'Queued']);
		expect(read('stopped')).toEqual(['done', 'Stopped']);
		expect(read('offline')).toEqual(['done', 'Offline']);
	});

	it("names another worker's chat and drops the branch prefix", () => {
		const { container } = renderCard(
			{ is_remote: true, device_name: 'Laptop', worktree_branch: 'feat/side-panel' },
			{ status: 'working' }
		);
		expect(container.querySelector('.say')?.textContent).toBe('on Laptop');
		expect(container.querySelector('.details')?.textContent).toContain('feat/side-panel');
		expect(container.querySelector('.details')?.textContent).toContain('Laptop');
	});
});

describe('SessionCard swipe gestures', () => {
	// jsdom has no layout, so every row measures as the 320px fallback: the
	// lane arms past 128px (40%) and a commit waits out the 420ms slide + fold.
	type Pt = { x: number; y?: number; type?: string; id?: number };
	const down = (el: Element, p: Pt) =>
		fireEvent.pointerDown(el, { pointerId: p.id ?? 1, isPrimary: true, button: 0, pointerType: p.type ?? 'touch', clientX: p.x, clientY: p.y ?? 20 });
	const move = (el: Element, p: Pt) =>
		fireEvent.pointerMove(el, { pointerId: p.id ?? 1, isPrimary: true, pointerType: p.type ?? 'touch', clientX: p.x, clientY: p.y ?? 20 });
	const up = (el: Element, p: Pt) =>
		fireEvent.pointerUp(el, { pointerId: p.id ?? 1, isPrimary: true, button: 0, pointerType: p.type ?? 'touch', clientX: p.x, clientY: p.y ?? 20 });

	function parts(container: HTMLElement) {
		return {
			frame: container.querySelector('.scard-frame') as HTMLElement,
			card: container.querySelector('.scard') as HTMLElement,
		};
	}

	beforeEach(() => {
		platform.set('mobile');
		vi.useFakeTimers();
	});

	afterEach(() => {
		vi.useRealTimers();
		vi.restoreAllMocks();
	});

	it.each([
		['settles', true],
		['brings back', false],
	])('%s a swiped chat silently, and speaks up only when that is refused', async (_what, wasActive) => {
		const swipeAway = async () => {
			const { container, unmount } = renderCard({ is_active: wasActive });
			const { frame, card } = parts(container);
			await down(card, { x: 280 });
			await move(frame, { x: 100 });
			await up(frame, { x: 100 });
			await vi.advanceTimersByTimeAsync(450);
			unmount();
		};
		await swipeAway();
		expect(mocks.setSessionActive).toHaveBeenCalledExactlyOnceWith('session-a', !wasActive);
		expect(mocks.banner).not.toHaveBeenCalled();
		mocks.setSessionActive.mockRejectedValueOnce(new Error('offline'));
		await swipeAway();
		expect(mocks.banner).toHaveBeenCalledExactlyOnceWith(expect.any(String), expect.objectContaining({ severity: 'error' }));
	});

	it('says nothing when the web settles a row', async () => {
		platform.set('desktop');
		renderCard({ is_active: true });
		await fireEvent.click(screen.getByTitle('Settle chat'));
		expect(mocks.setSessionActive).toHaveBeenCalledExactlyOnceWith('session-a', false);
		expect(mocks.banner).not.toHaveBeenCalled();
	});

	it('never swipes with a mouse; the hover actions cover it', async () => {
		platform.set('desktop');
		const { container } = renderCard();
		const { frame, card } = parts(container);
		await down(card, { x: 20, type: 'mouse' });
		await move(frame, { x: 260, type: 'mouse' });
		expect(frame.classList.contains('dragging')).toBe(false);
		await up(frame, { x: 260, type: 'mouse' });
		await vi.advanceTimersByTimeAsync(450);
		expect(mocks.setSessionActive).not.toHaveBeenCalled();
		expect(screen.getByTitle('Settle chat')).toBeTruthy();
	});

	it('lifts a movable row at the hold: a drag moves it, letting go in place selects it', async () => {
		const onLongPress = vi.fn();
		const onMoveStart = vi.fn();
		const { container, onOpen } = renderCard({}, { movable: true, onLongPress, onMoveStart });
		const { frame, card } = parts(container);
		await down(card, { x: 20, y: 20 });
		await vi.advanceTimersByTimeAsync(500);
		expect(frame.classList.contains('held')).toBe(true);
		expect(onLongPress).not.toHaveBeenCalled();
		await move(frame, { x: 20, y: 60 });
		expect(onMoveStart).toHaveBeenCalledExactlyOnceWith('session-a', expect.anything(), 20);
		await up(frame, { x: 20, y: 60 });
		expect(onLongPress).not.toHaveBeenCalled();

		await down(card, { x: 20, y: 20 });
		await vi.advanceTimersByTimeAsync(500);
		await up(frame, { x: 20, y: 20 });
		expect(onLongPress).toHaveBeenCalledExactlyOnceWith('session-a');
		expect(onMoveStart).toHaveBeenCalledOnce();

		// On a busy page the lift can arrive before the timer: its time still says
		// it was a hold, so it selects and does not open the chat.
		const press = new Event('pointerdown', { bubbles: true });
		const lift = new Event('pointerup', { bubbles: true });
		for (const [event, at] of [[press, 1000], [lift, 1600]] as const) {
			Object.defineProperty(event, 'timeStamp', { value: at });
			Object.assign(event, { pointerId: 1, isPrimary: true, button: 0, pointerType: 'touch', clientX: 20, clientY: 20 });
		}
		await fireEvent(card, press);
		await fireEvent(card, lift);
		expect(onLongPress).toHaveBeenCalledTimes(2);
		await fireEvent.click(card, { detail: 1 });
		expect(onOpen).not.toHaveBeenCalled();
		onLongPress.mockClear();

		// A finger that moves before the hold is scrolling.
		await down(card, { x: 20, y: 20 });
		await move(frame, { x: 20, y: 60 });
		await vi.advanceTimersByTimeAsync(500);
		await up(frame, { x: 20, y: 60 });
		expect(onLongPress).not.toHaveBeenCalled();
		expect(onMoveStart).toHaveBeenCalledOnce();
		expect(onOpen).not.toHaveBeenCalled();
	});

	it('moves a row by a vertical mouse drag, only when it can be moved', async () => {
		platform.set('desktop');
		const onMoveStart = vi.fn();
		const { container, rerender } = renderCard({}, { onMoveStart });
		const { frame, card } = parts(container);
		await down(card, { x: 20, y: 20, type: 'mouse' });
		await move(frame, { x: 22, y: 60, type: 'mouse' });
		expect(onMoveStart).not.toHaveBeenCalled();
		await up(frame, { x: 22, y: 60, type: 'mouse' });
		await rerender({ movable: true });
		await down(card, { x: 20, y: 20, type: 'mouse' });
		await move(frame, { x: 22, y: 60, type: 'mouse' });
		expect(onMoveStart).toHaveBeenCalledExactlyOnceWith('session-a', expect.anything(), 20);
	});

	it('follows a mouse that leaves the row at its first move, and forgets one released outside', async () => {
		platform.set('desktop');
		const onMoveStart = vi.fn();
		const onLongPress = vi.fn();
		const { container } = renderCard({}, { movable: true, onMoveStart, onLongPress });
		const { card } = parts(container);
		await down(card, { x: 20, y: 45, type: 'mouse' });
		await move(document.body, { x: 20, y: 70, type: 'mouse' });
		expect(onMoveStart).toHaveBeenCalledExactlyOnceWith('session-a', expect.anything(), 45);

		await down(card, { x: 20, y: 45, type: 'mouse' });
		await up(document.body, { x: 20, y: 48, type: 'mouse' });
		await move(card, { x: 20, y: 20, type: 'mouse' });
		await vi.advanceTimersByTimeAsync(600);
		expect(onMoveStart).toHaveBeenCalledOnce();
		expect(onLongPress).not.toHaveBeenCalled();
	});

	it('toggles the checkmark on tap while selecting, and does not swipe', async () => {
		const onSelectToggle = vi.fn();
		const { container, onOpen } = renderCard({}, { selecting: true, selected: true, onSelectToggle });
		const { frame, card } = parts(container);
		expect(card.getAttribute('aria-pressed')).toBe('true');
		expect(container.querySelector('.check')).toBeTruthy();
		expect(container.querySelector('.hover-acts')).toBeNull();
		await fireEvent.click(card);
		expect(onSelectToggle).toHaveBeenCalledWith('session-a');
		expect(onOpen).not.toHaveBeenCalled();
		await down(card, { x: 20 });
		await move(frame, { x: 240 });
		expect(frame.classList.contains('dragging')).toBe(false);
	});
});

describe('SessionCard git state', () => {
	it('ignores a previous checkout placeholder assigned to a new worktree session', () => {
		mocks.gitCurrent.sessionId = 'session-a';
		mocks.gitCurrent.hydrated = false;
		mocks.gitCurrent.status = gitStatus({ has_changes: true });
		mocks.gitCurrent.diffStats = { additions: 70, deletions: 4 };
		const { container } = renderCard({ worktree_branch: 'feat/new' }, { active: true });
		expect(container.querySelector('.diff')).toBeNull();
		expect(container.querySelector('.lead')?.hasAttribute('title')).toBe(false);
		expect(mocks.watch).toHaveBeenCalled();
		expect(mocks.remember).not.toHaveBeenCalled();
	});

	it('does not borrow another session on the same project and legacy worktree', () => {
		mocks.gitCurrent.sessionId = 'other';
		mocks.gitCurrent.projectId = 'project-a';
		mocks.gitCurrent.status = gitStatus({ has_changes: true });
		const { container } = renderCard({}, { active: true });
		expect(container.querySelector('.lead')?.hasAttribute('title')).toBe(false);
	});
});

describe('SessionCard several pull requests', () => {
	const pr = (number: number, state: 'open' | 'merged' | 'closed', extra: Record<string, unknown> = {}) => ({
		number,
		url: `https://github.com/o/r/pull/${number}`,
		state,
		title: `Change ${number}`,
		...extra,
	});

	it('lists every PR from the chip and closes on Escape', async () => {
		const { container, onOpen } = renderCard({
			pr_state: 'merged',
			pr_number: 3,
			pull_requests: [pr(1, 'open'), pr(2, 'open', { source: 'subagent', title: 'Worker fix' }), pr(3, 'merged')],
		});
		const button = screen.getByRole('button', { name: 'Pull requests: 2 PRs open, 1 merged' });
		// The chip itself is the control; no separate row action duplicates it.
		expect(button.classList.contains('pr-chip')).toBe(true);
		expect(screen.getAllByRole('button', { name: /Pull requests/ })).toHaveLength(1);
		expect(container.querySelector('.hover-acts button[aria-haspopup]')).toBeNull();
		expect(button.getAttribute('aria-haspopup')).toBe('dialog');
		expect(button.getAttribute('aria-expanded')).toBe('false');
		await fireEvent.click(button);
		expect(onOpen).not.toHaveBeenCalled();
		expect(button.getAttribute('aria-expanded')).toBe('true');

		const dialog = screen.getByRole('dialog', { name: 'Pull requests' });
		const links = [...dialog.querySelectorAll('a')];
		// Newest first, each a link to the PR.
		expect(links.map((a) => a.getAttribute('href'))).toEqual([
			'https://github.com/o/r/pull/3',
			'https://github.com/o/r/pull/2',
			'https://github.com/o/r/pull/1',
		]);
		// A sub-agent's PR reads like any other: no tag taking room from the title.
		expect(links[1].getAttribute('aria-label')).toBe('#2 Worker fix, open');
		expect(dialog.querySelector('.pr-tag')).toBeNull();
		expect(dialog.textContent).not.toContain('sub-agent');
		expect(links[0].getAttribute('target')).toBe('_blank');

		await fireEvent.keyDown(dialog, { key: 'Escape' });
		expect(screen.queryByRole('dialog')).toBeNull();
		expect(document.activeElement).toBe(button);
	});
});

