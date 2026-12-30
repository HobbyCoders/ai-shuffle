import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/svelte';
import { createRawSnippet, tick } from 'svelte';
import type { ChatMessage } from '$lib/stores/types';
import WorkLogGroup from './WorkLogGroup.svelte';
import { DISCLOSURE_CLOSED } from './reader-disclosure';
import { buildTranscriptModel, createTranscriptModelBuilder, type DisplayItem } from '$lib/utils/work-log';
import { createFoldState } from '$lib/stores/session/fold-state';

const message = {
	id: 'tool-1',
	role: 'assistant',
	type: 'tool_use',
	content: '',
	toolName: 'Read',
	toolStatus: 'complete'
} as ChatMessage;

const row = createRawSnippet<[ChatMessage, number]>((getMessage) => ({
	render: () => `<div data-testid="work-row">${getMessage().content || getMessage().toolName}</div>`
}));

const baseProps = {
	folded: [{ message, index: 0 }],
	tail: [],
	durationLabel: null,
	summary: 'Read 1 file',
	row
};

describe('WorkLogGroup', () => {
	it('hides settled agent messages, then expands them in transcript order', async () => {
		const messages: ChatMessage[] = [
			{ id: 'peer-1', role: 'system', type: 'system', systemSubtype: 'agent_message', content: 'First delivery' },
			{ ...message, id: 'read', content: 'Read the source' },
			{ id: 'peer-2', role: 'system', type: 'system', systemSubtype: 'agent_message', content: 'Second delivery' },
			{ id: 'answer', role: 'assistant', type: 'text', content: 'Final answer' }
		];
		const group = buildTranscriptModel(messages, { isStreaming: false, groupingEnabled: true }).items[0];
		if (group.kind !== 'work_log') throw new Error('expected work log');
		render(WorkLogGroup, { ...group, row });
		expect(screen.queryByText('First delivery')).toBeNull();
		expect(screen.queryByText('Second delivery')).toBeNull();
		expect(screen.getByText('Final answer')).toBeTruthy();
		expect(screen.getByText('Read 1 file and got 2 agent messages')).toBeTruthy();
		await fireEvent.click(screen.getByRole('button', { expanded: false }));
		expect(screen.getAllByTestId('work-row').map(el => el.textContent)).toEqual([
			'First delivery', 'Read the source', 'Second delivery', 'Final answer'
		]);
		// The bottom "Show fewer log entries" row (the header is covered below).
		await fireEvent.click(screen.getByRole('button', { name: 'Hide work details' }));
		expect(screen.getAllByTestId('work-row').map(el => el.textContent)).toEqual(['Final answer']);
	});

	it('heads a settled turn that opens with a shown page with the name of its reply', () => {
		const page: ChatMessage = {
			...message, id: 'page', toolName: 'mcp__builtins__ShowPage', content: 'The page',
			toolResult: `{"page_id": "${'a'.repeat(64)}"}`
		};
		const speaker = createRawSnippet<[ChatMessage]>((reply) => ({ render: () => `<div data-testid="name">${reply().id}</div>` }));
		const turn = (first: ChatMessage) => {
			const group = buildTranscriptModel([
				{ id: 'ask', role: 'user', content: 'Which release is slower?' }, first,
				{ id: 'answer', role: 'assistant', type: 'text', content: 'Final answer' }
			], { isStreaming: false, groupingEnabled: true }).items.find((item) => item.kind === 'work_log');
			if (group?.kind !== 'work_log') throw new Error('expected work log');
			return { ...group, row, speaker };
		};
		const { unmount } = render(WorkLogGroup, turn(page));
		expect(screen.queryByRole('button')).toBeNull();
		expect(screen.getByTestId('name').textContent).toBe('answer');
		expect(screen.getByTestId('name').compareDocumentPosition(screen.getByText('The page')) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
		unmount();
		// Over folded work the name still shows once.
		render(WorkLogGroup, turn(message));
		expect(screen.getAllByTestId('name')).toHaveLength(1);
	});

	it('gives up the height it holds when the reader closes a row, though not when its own work shrinks', async () => {
		let height = 500;
		const measured = vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect')
			.mockImplementation(() => ({ top: 0, bottom: height, height }) as DOMRect);
		try {
			const props = (rows: number) => ({
				...baseProps, mode: 'live' as const, holdHeight: true,
				sequence: Array.from({ length: rows }, (_, index) => ({ message: { ...message, id: `tool-${index}` }, index, hiddenWhenCollapsed: true }))
			});
			const { rerender } = render(WorkLogGroup, { props: props(1) });
			const section = screen.getByRole('region', { name: 'Work log' });
			expect(section.style.minHeight).toBe('500px');
			height = 400;
			await rerender(props(2));
			expect(section.style.minHeight).toBe('500px');
			section.dispatchEvent(new CustomEvent(DISCLOSURE_CLOSED));
			expect(section.style.minHeight).toBe('400px');
		} finally {
			measured.mockRestore();
		}
	});

	it('drops gallery duplicates only from rows that fed the gallery, not from a post-steer answer', () => {
		const a = '/a.png';
		const b = '/b.png';
		const messages: ChatMessage[] = [
			{ id: 'prompt', role: 'user', content: 'Make images', turnId: 'turn-1' },
			{ id: 'answer', role: 'assistant', type: 'text', content: `Two options. ![A](${a}) ![B](${b})` },
			{ id: 'steer', role: 'user', content: 'Show A again', turnId: 'turn-1' },
			{ id: 'later', role: 'assistant', type: 'text', content: `Here it is: ![A](${a})` }
		];
		const group = buildTranscriptModel(messages, { isStreaming: false, groupingEnabled: true }).items[1];
		if (group.kind !== 'work_log') throw new Error('expected work log');
		expect(group.gallery?.map(item => item.src)).toEqual([a, b]);
		const suppressionRow = createRawSnippet<[ChatMessage, number, ReadonlySet<string>?]>((getMessage, _getIndex, getSources) => ({
			render: () => `<div data-testid="gallery-row" data-id="${getMessage().id}" data-suppressed="${[...(getSources?.() ?? [])].join(',')}"></div>`
		}));
		render(WorkLogGroup, { ...group, row: suppressionRow });
		const suppressed = Object.fromEntries(
			screen.getAllByTestId('gallery-row').map(el => [el.dataset.id, el.dataset.suppressed])
		);
		expect(suppressed).toEqual({ answer: `${a},${b}`, steer: '', later: '' });
	});

	it('keeps the terminal answer visible while settled work is collapsed', async () => {
		const answer = {
			id: 'answer-1',
			role: 'assistant',
			type: 'text',
			content: 'Final answer'
		} as ChatMessage;
		render(WorkLogGroup, {
			props: {
				...baseProps,
				mode: 'settled',
				durationLabel: 'Worked for 4s',
				sequence: [
					{ message, index: 0, hiddenWhenCollapsed: true },
					{ message: answer, index: 1, hiddenWhenCollapsed: false }
				]
			}
		});

		expect(screen.getByText('Final answer')).toBeTruthy();
		expect(screen.queryByText('Read')).toBeNull();
		await fireEvent.click(screen.getByRole('button', { name: /Show work details/i }));
		expect(screen.getByText('Read')).toBeTruthy();
		expect(screen.getByText('Final answer')).toBeTruthy();
	});

	describe('live runs and settle (spec §2, §6)', () => {
		type WorkLog = Extract<DisplayItem, { kind: 'work_log' }>;
		const turn: ChatMessage[] = [
			{ id: 'prompt', role: 'user', content: 'Audit it', turnId: 'turn-1' },
			{ ...message, id: 'read-a', content: 'Read A' },
			{ id: 'finding', role: 'assistant', type: 'text', content: 'Found:\n- a shared token' },
			{ ...message, id: 'read-b', content: 'Read B' },
			{ id: 'answer', role: 'assistant', type: 'text', content: 'Done.' }
		];
		// Live, the answer has not started and `read-b` is still running: a finished
		// row folds as it completes, and prose would end the run, while these tests
		// want `read-b` on screen in the current run.
		const liveTurn = turn
			.filter((m) => m.id !== 'answer')
			.map((m) => m.id === 'read-b' ? { ...m, toolStatus: 'running' as const, streaming: true } : m);
		const logOf = (isStreaming: boolean, messages = isStreaming ? liveTurn : turn) => {
			const item = buildTranscriptModel(messages, { isStreaming, groupingEnabled: true }).items
				.find((entry) => entry.kind === 'work_log') as WorkLog;
			return { ...item, row: expandableRow };
		};
		/** A row with its own expansion state, kept on its DOM node: a remount loses it. */
		const expandableRow = createRawSnippet<[ChatMessage, number]>((getMessage) => ({
			render: () => `<div data-testid="work-row" data-id="${getMessage().id}"><button type="button">${getMessage().content}</button></div>`,
			setup: (node) => {
				node.querySelector('button')!.addEventListener('click', () => { (node as HTMLElement).dataset.expanded = 'true'; });
			}
		}));
		const rowEl = (id: string) => document.querySelector(`[data-testid="work-row"][data-id="${id}"]`) as HTMLElement | null;
		/** On screen: mounted and its sequence row not hidden. */
		const shown = (id: string) => {
			const wrapper = rowEl(id)?.closest<HTMLElement>('.sequence-row');
			return !!wrapper && !wrapper.hidden;
		};
		const memoryStorage = (): Storage => {
			const data = new Map<string, string>();
			return {
				get length() { return data.size; }, clear: () => data.clear(),
				getItem: (k) => data.get(k) ?? null, key: (i) => [...data.keys()][i] ?? null,
				removeItem: (k) => { data.delete(k); }, setItem: (k, v) => { data.set(k, String(v)); }
			};
		};

		it('gives the thought its pill speaks for no row until it is opened, and folds it only when released', async () => {
			const thinking = (streaming: boolean) => ({ id: 'thought', role: 'assistant', type: 'thinking', content: 'Weighing it', streaming }) as ChatMessage;
			const prompt = turn[0];
			const props = (isStreaming: boolean, messages: ChatMessage[], { quiet = false, kept = false }) =>
				({ ...logOf(isStreaming, messages), folds, quietRowId: quiet ? 'thought' : null, keepsThought: (id: string) => kept && id === 'thought' });
			const folds = createFoldState(memoryStorage());
			const view = render(WorkLogGroup, props(true, [prompt, thinking(true)], { quiet: true }));
			expect(rowEl('thought')).toBeNull();
			await view.rerender(props(true, [prompt, thinking(true)], { kept: true }));
			const opened = rowEl('thought');
			expect(shown('thought')).toBe(true);

			// It ends: the same row stays, and no fold claims to hide it.
			const running = { ...message, id: 'read-b', content: 'Read B', toolStatus: 'running', streaming: true } as ChatMessage;
			await view.rerender(props(true, [prompt, thinking(false), running], { kept: true }));
			expect(rowEl('thought')).toBe(opened);
			expect(screen.queryByRole('button', { name: /Show work details/ })).toBeNull();

			// The turn ends with it open, then the reader closes it.
			const settled = [prompt, thinking(false), { ...message, id: 'read-b', content: 'Read B' }, turn.at(-1)!];
			await view.rerender(props(false, settled, { kept: true }));
			expect(rowEl('thought')).toBe(opened);
			expect(shown('read-b')).toBe(false);
			await view.rerender(props(false, settled, {}));
			expect(shown('thought')).toBe(false);
			await fireEvent.click(screen.getByRole('button', { name: /Show work details/ }));
			expect(shown('thought')).toBe(true);
		});

		it('folds the earlier run behind the live label and keeps the boundary and current run open', () => {
			render(WorkLogGroup, { ...logOf(true), folds: createFoldState(memoryStorage()) });
			expect(screen.getByRole('button', { name: 'Show work details: Read 1 file' })).toBeTruthy();
			expect(rowEl('read-a')).toBeNull();
			expect(['finding', 'read-b'].map(shown)).toEqual([true, true]);
		});

		/** Each row on screen is 100px tall (jsdom has no layout), and animations are recorded. */
		const withGlides = async (check: (animate: ReturnType<typeof vi.fn>, drawn: { bottom: number; scrolled: number }) => Promise<void>) => {
			const drawn = { bottom: 0, scrolled: 0 };
			const top = vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(function (this: Element) {
				return { top: 100 * [...document.querySelectorAll('.wlrow, .sequence-row:not([hidden])')].indexOf(this) - drawn.scrolled, height: 0, bottom: drawn.bottom } as DOMRect;
			});
			const animate = vi.fn(function (this: Element, _frames: Keyframe[]) { return { cancel() {}, finished: Promise.resolve() }; });
			Object.defineProperty(Element.prototype, 'animate', { configurable: true, value: animate });
			try {
				await check(animate, drawn);
			} finally {
				top.mockRestore();
				delete (Element.prototype as { animate?: unknown }).animate;
			}
		};

		it('glides what stood under a row from where it was when the row folds, in the same task', async () => {
			const [prompt, read] = turn;
			const live = { ...read, toolStatus: 'running' as const, streaming: true };
			await withGlides(async (animate) => {
				const second = { ...live, id: 'second', content: 'Second' };
				const view = render(WorkLogGroup, { ...logOf(true, [prompt, read, { ...live, id: 'first', content: 'First' }, second]), folds: createFoldState(memoryStorage()) });
				const before = rowEl('second')!.closest('.sequence-row')!;
				const from = before.getBoundingClientRect().top;
				animate.mockClear();
				await view.rerender(logOf(true, [prompt, read, { ...read, id: 'first', content: 'First' }, second]));
				const moved = from - before.getBoundingClientRect().top;
				expect(moved).toBe(100);
				expect(animate.mock.contexts).toContain(before);
				expect(animate.mock.calls[animate.mock.contexts.indexOf(before)][0]).toEqual([{ transform: `translateY(${moved}px)` }, { transform: 'none' }]);
			});
		});

		it('does not take the scroll that opens a chat for a fold', async () => {
			await withGlides(async (animate, drawn) => {
				const view = render(WorkLogGroup, { ...logOf(true), folds: createFoldState(memoryStorage()) });
				// The chat goes to its end in the commit that mounted the log.
				drawn.scrolled = 2237;
				await tick();
				await tick();
				expect(animate).not.toHaveBeenCalled();
				view.unmount();
			});
		});

		/** A card with a finished run above and below it. Prose after it folds `note` into the first run. */
		const todos = { ...turn[1], id: 'todos', toolName: 'TodoWrite', content: 'Todos', toolInput: { todos: [
			{ content: 'One', status: 'completed' }, { content: 'Two', status: 'in_progress' }
		] } } as ChatMessage;
		const laterRun: ChatMessage[] = [
			turn[0], turn[1],
			{ id: 'note', role: 'assistant', type: 'text', content: 'Looking further.' },
			todos,
			{ ...turn[1], id: 'read-c', content: 'Read C' }, { ...turn[1], id: 'read-d', content: 'Read D' }
		];
		const nextProse = { id: 'next', role: 'assistant', type: 'text', content: 'Next.', streaming: true } as ChatMessage;

		it('glides the fold label of a later run together with the card above it', async () => {
			await withGlides(async (animate) => {
				const view = render(WorkLogGroup, { ...logOf(true, laterRun), folds: createFoldState(memoryStorage()) });
				const labels = () => [...document.querySelectorAll<HTMLElement>('[data-run-fold]')];
				const label = labels().at(-1)!;
				const card = rowEl('todos')!.closest('.sequence-row')!;
				expect(labels().length).toBeGreaterThan(1);
				expect(card.compareDocumentPosition(label) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
				const from = [card, label].map((el) => el.getBoundingClientRect().top);
				animate.mockClear();
				await view.rerender(logOf(true, [...laterRun, nextProse]));
				expect(shown('note')).toBe(false);
				[card, label].forEach((el, i) => {
					const moved = from[i] - el.getBoundingClientRect().top;
					expect(moved).toBe(100);
					expect(animate.mock.calls[animate.mock.contexts.indexOf(el)]?.[0]).toEqual([{ transform: `translateY(${moved}px)` }, { transform: 'none' }]);
				});
			});
		});

		it('places an open run header again once the glide has carried its last row past the line', async () => {
			await withGlides(async (animate, drawn) => {
				const scroller = document.body.appendChild(document.createElement('div'));
				scroller.style.overflowY = 'auto';
				const frame = () => new Promise((done) => requestAnimationFrame(done));
				const view = render(WorkLogGroup, { props: { ...logOf(true, laterRun), folds: createFoldState(memoryStorage()) }, target: scroller });
				await fireEvent.click([...document.querySelectorAll('[data-run-fold]')].at(-1)!);
				const header = document.querySelector('[data-run-header]')!;
				drawn.bottom = 500;
				let finish = () => {};
				const finished = new Promise<void>((done) => { finish = done; });
				animate.mockImplementation(() => ({ cancel() {}, finished }));
				animate.mockClear();
				await view.rerender(logOf(true, [...laterRun, nextProse]));
				await frame();
				expect(animate).toHaveBeenCalled();
				expect(header.hasAttribute('data-run-header-off')).toBe(false);
				drawn.bottom = -200;
				await frame();
				expect(header.hasAttribute('data-run-header-off')).toBe(false);
				finish();
				await new Promise((done) => setTimeout(done));
				await frame();
				expect(header.hasAttribute('data-run-header-off')).toBe(true);
				view.unmount();
				scroller.remove();
			});
		});

		it('opens the settled fold when the reader had an earlier run open, and keeps it through a reload', async () => {
			const storage = memoryStorage();
			const folds = createFoldState(storage);
			const view = render(WorkLogGroup, { ...logOf(true), folds });
			await fireEvent.click(screen.getByRole('button', { name: 'Show work details: Read 1 file' }));
			expect(shown('read-a')).toBe(true);

			await view.rerender(logOf(false));
			// The run merged into the turn's fold, which opened: nothing the reader
			// was reading closes at settle, and the promotion is stored.
			expect(shown('read-a')).toBe(true);
			expect(screen.getByRole('button', { name: 'Hide work details' })).toBeTruthy();
			expect(folds.current).toEqual({ 'prompt:turn': true });
			view.unmount();

			render(WorkLogGroup, { ...logOf(false), folds: createFoldState(storage) });
			expect(shown('read-a')).toBe(true);
			expect(screen.getByRole('button', { name: 'Hide work details' })).toBeTruthy();
		});

		// Review of #2297: the run behind finished prose A was keyed by A, so
		// when newer prose B finished and took over as the run's boundary, the
		// stored open state no longer matched and the open run folded shut.
		it('keeps an open run open when newer prose finishes and ends it instead, through a reload', async () => {
			const storage = memoryStorage();
			const folds = createFoldState(storage);
			const prompt = turn[0];
			const read = { ...message, id: 'read-x', content: 'Read X' };
			const proseA: ChatMessage = { id: 'prose-a', role: 'assistant', type: 'text', content: 'Checking the config.' };
			const proseB: ChatMessage = { id: 'prose-b', role: 'assistant', type: 'text', content: 'Config checked.' };
			const view = render(WorkLogGroup, { ...logOf(true, [prompt, read, proseA]), folds });
			expect(shown('read-x')).toBe(false);
			await fireEvent.click(screen.getByRole('button', { name: 'Show work details: Read 1 file' }));
			expect(shown('read-x')).toBe(true);
			expect(folds.current).toEqual({ 'prompt:run-read-x..prose-a': true });

			// B starts: the run now runs through A to B, same key, still open.
			await view.rerender(logOf(true, [prompt, read, proseA, { ...proseB, streaming: true }]));
			expect(shown('read-x')).toBe(true);
			expect(folds.current).toEqual({ 'prompt:run-read-x..prose-b': true });
			// B finishes: nothing moves.
			await view.rerender(logOf(true, [prompt, read, proseA, proseB]));
			expect(shown('read-x')).toBe(true);
			expect(shown('prose-a')).toBe(true);
			expect(folds.current).toEqual({ 'prompt:run-read-x..prose-b': true });
			view.unmount();

			// A remount or reload reads the same stored state.
			render(WorkLogGroup, { ...logOf(true, [prompt, read, proseA, proseB]), folds: createFoldState(storage) });
			expect(shown('read-x')).toBe(true);
			expect(screen.getByRole('button', { name: 'Hide work details: Read 1 file' })).toBeTruthy();
		});

		// A row sent in mid-paragraph must not bring the folded work back on screen,
		// through the builder a live chat keeps as well as a fresh build.
		describe.each([
			['the live builder', () => createTranscriptModelBuilder()],
			['a fresh build', () => buildTranscriptModel]
		])('a row sent in mid-paragraph, through %s', (_name, makeBuilder) => {
			const prompt = turn[0];
			const read = { ...message, id: 'read-a', content: 'Read A' };
			const started: ChatMessage = { id: 'prose', role: 'assistant', type: 'text', content: 'Found it:\n- partial', streaming: true };
			const grown = { ...started, content: 'Found it:\n- partial, and growing' };
			const finished = { ...grown, streaming: false };
			const steer: ChatMessage = { id: 'steer', role: 'user', content: 'Also check prod', turnId: 'turn-1' };
			const queued: ChatMessage = { id: 'peer', role: 'system', type: 'system', systemSubtype: 'agent_message', content: '', systemData: { sender: 'Reviewer', content: 'Done.', delivery: 'queued' } };

			it.each([['a steer', steer], ['a queued peer message', queued]])('keeps the work hidden through %s', async (_label, row) => {
				const build = makeBuilder();
				const props = (messages: ChatMessage[]) => {
					const item = build(messages, { isStreaming: true, latestTurnUnsettled: true, groupingEnabled: true, sessionId: 's1' }).items
						.find((entry) => entry.kind === 'work_log') as WorkLog;
					return { ...item, row: expandableRow };
				};
				const view = render(WorkLogGroup, { ...props([prompt, read, started]), folds: createFoldState(memoryStorage()) });
				const label = () => screen.getByRole('button', { name: 'Show work details: Read 1 file' });
				const before = label();
				const steps = [[prompt, read, started, row], [prompt, read, grown, row], [prompt, read, finished, row]];
				expect(rowEl('read-a')).toBeNull();
				for (const step of steps) {
					await view.rerender(props(step));
					// Same fold row, never unmounted and never opened: no flicker to see.
					expect(label()).toBe(before);
					expect(rowEl('read-a')).toBeNull();
				}
				expect(shown('prose')).toBe(true);
			});
		});

		// Re-review of #2297: runs merge when newer prose replaces the prose
		// between them as the latest word. Opening the later run must keep the
		// merged run open, live and after a remount on the stored state.
		it('keeps an open run open when newer prose merges it into the run before it, through a reload', async () => {
			const storage = memoryStorage();
			const folds = createFoldState(storage);
			const prompt = turn[0];
			const readA = { ...message, id: 'read-a', content: 'Read A' };
			const proseA: ChatMessage = { id: 'prose-a', role: 'assistant', type: 'text', content: 'Checking the config.' };
			const readB = { ...message, id: 'read-b', content: 'Read B' };
			const worker = { id: 'worker', type: 'subagent', role: 'assistant', agentName: 'Reviewer', agentStatus: 'running', toolId: 'task-1' } as ChatMessage;
			const proseB: ChatMessage = { id: 'prose-b', role: 'assistant', type: 'text', content: 'Reviewer is on it.' };
			const before = [prompt, readA, proseA, readB, worker];
			const view = render(WorkLogGroup, { ...logOf(true, before), folds });
			const labels = screen.getAllByRole('button', { name: /^Show work details/ });
			expect(labels).toHaveLength(2);
			await fireEvent.click(labels[1]);
			expect(shown('read-b')).toBe(true);

			// B starts: A no longer ends a run, so the two runs merge.
			await view.rerender(logOf(true, [...before, { ...proseB, streaming: true }]));
			expect(shown('read-b')).toBe(true);
			expect(screen.getAllByRole('button', { name: /^Hide work details:/ })).toHaveLength(1);
			// B finishes: nothing moves.
			await view.rerender(logOf(true, [...before, proseB]));
			expect(screen.getAllByRole('button', { name: /^Hide work details:/ })).toHaveLength(1);
			expect(shown('read-b')).toBe(true);
			view.unmount();

			render(WorkLogGroup, { ...logOf(true, [...before, proseB]), folds: createFoldState(storage) });
			expect(shown('read-b')).toBe(true);
		});

		// Re-review of #2297: a run splits when prose inside it finishes and
		// becomes a boundary. Both parts of a run the reader opened stay open.
		it('keeps both parts of an open run open when prose inside it finishes and splits it, through a reload', async () => {
			const storage = memoryStorage();
			const folds = createFoldState(storage);
			const prompt = turn[0];
			const readX = { ...message, id: 'read-x', content: 'Read X' };
			const finding: ChatMessage = { id: 'finding-p', role: 'assistant', type: 'text', content: 'Found:\n- a shared token', streaming: true };
			const readY = { ...message, id: 'read-y', content: 'Read Y' };
			const worker = { id: 'worker', type: 'subagent', role: 'assistant', agentName: 'Reviewer', agentStatus: 'running', toolId: 'task-1' } as ChatMessage;
			const view = render(WorkLogGroup, { ...logOf(true, [prompt, readX, finding, readY, worker]), folds });
			await fireEvent.click(screen.getByRole('button', { name: /^Show work details/ }));
			expect(['read-x', 'read-y'].map(shown)).toEqual([true, true]);

			const split = [prompt, readX, { ...finding, streaming: false }, readY, worker];
			await view.rerender(logOf(true, split));
			expect(screen.getAllByRole('button', { name: /^Hide work details:/ })).toHaveLength(2);
			expect(['read-x', 'read-y'].map(shown)).toEqual([true, true]);
			view.unmount();

			render(WorkLogGroup, { ...logOf(true, split), folds: createFoldState(storage) });
			expect(['read-x', 'read-y'].map(shown)).toEqual([true, true]);
		});

		// Re-review of #2297: closing a run cleared only its current identities,
		// so one it carried earlier (the prose that ended it before newer prose
		// took over) stayed stored open and reopened the work log at settle.
		it('keeps a run closed through settle and a reload after its boundary moved', async () => {
			const storage = memoryStorage();
			const folds = createFoldState(storage);
			const prompt = turn[0];
			const read = { ...message, id: 'read-x', content: 'Read X' };
			const proseA: ChatMessage = { id: 'prose-a', role: 'assistant', type: 'text', content: 'Checking the config.' };
			const proseB: ChatMessage = { id: 'prose-b', role: 'assistant', type: 'text', content: 'Config checked.' };
			const view = render(WorkLogGroup, { ...logOf(true, [prompt, read, proseA]), folds });
			await fireEvent.click(screen.getByRole('button', { name: 'Show work details: Read 1 file' }));
			expect(folds.current).toEqual({ 'prompt:run-read-x..prose-a': true });

			// B finishes and takes over the boundary: the run keeps its key.
			await view.rerender(logOf(true, [prompt, read, proseA, proseB]));
			expect(shown('read-x')).toBe(true);
			expect(folds.current).toEqual({ 'prompt:run-read-x..prose-b': true });

			await fireEvent.click(screen.getByRole('button', { name: 'Hide work details: Read 1 file' }));
			expect(shown('read-x')).toBe(false);
			expect(folds.current).toEqual({});

			// Settled, the reader's closed log stays closed, and so after a reload.
			await view.rerender(logOf(false, [prompt, read, proseA, proseB]));
			expect(shown('read-x')).toBe(false);
			expect(folds.isOpen('prompt:turn')).toBe(false);
			view.unmount();
			render(WorkLogGroup, { ...logOf(false, [prompt, read, proseA, proseB]), folds: createFoldState(storage) });
			expect(shown('read-x')).toBe(false);
			expect(screen.getByRole('button', { expanded: false })).toBeTruthy();
		});

		// Re-review of #2297: storing a run under every identity it carried
		// overflowed the fold store's cap on a long run and never converged.
		// One entry per run: opening a 400-prose run is one bounded write.
		it('opens and keeps open a run of 800+ rows with a bounded number of storage writes', async () => {
			const base = memoryStorage();
			let writes = 0;
			const counting = { ...base, get length() { return base.length; },
				setItem: (k: string, v: string) => { writes++; base.setItem(k, v); } } as Storage;
			const folds = createFoldState(counting);
			const prompt = turn[0];
			const rows: ChatMessage[] = [{ ...message, id: 'read-0', content: 'Read 0' }];
			for (let i = 1; i <= 400; i++) {
				rows.push({ id: `prose-${i}`, role: 'assistant', type: 'text', content: `Step ${i}.` });
				rows.push({ ...message, id: `read-${i}`, content: `Read ${i}` });
			}
			const last: ChatMessage = { id: 'prose-last', role: 'assistant', type: 'text', content: 'Done.' };
			const view = render(WorkLogGroup, { ...logOf(true, [prompt, ...rows, last]), folds });
			const before = writes;
			await fireEvent.click(screen.getByRole('button', { name: /^Show work details/ }));
			expect(shown('read-400')).toBe(true);
			expect(writes - before).toBeGreaterThanOrEqual(1);
			expect(writes - before).toBeLessThanOrEqual(2);
			expect(folds.current).toEqual({ 'prompt:run-read-0..prose-last': true });
			// Newer prose finishing keeps the one entry and writes nothing.
			const after = writes;
			await view.rerender(logOf(true, [prompt, ...rows, last, { ...message, id: 'read-z', content: 'Read Z' },
				{ id: 'prose-z', role: 'assistant', type: 'text', content: 'Really done.' } as ChatMessage]));
			expect(shown('read-400')).toBe(true);
			expect(writes - after).toBeLessThanOrEqual(2);
			expect(folds.current).toEqual({ 'prompt:run-read-0..prose-z': true });
		});

		// Re-review of #2297: a split that happens while the group is unmounted
		// (a session switch mid-turn) must still open the later part on remount.
		it('keeps both parts of an open run open when it splits while the group is unmounted', async () => {
			const storage = memoryStorage();
			const folds = createFoldState(storage);
			const prompt = turn[0];
			const readA = { ...message, id: 'read-a', content: 'Read A' };
			const finding: ChatMessage = { id: 'finding-p', role: 'assistant', type: 'text', content: 'Found:\n- a shared token', streaming: true };
			const readB = { ...message, id: 'read-b', content: 'Read B' };
			const worker = { id: 'worker', type: 'subagent', role: 'assistant', agentName: 'Reviewer', agentStatus: 'running', toolId: 'task-1' } as ChatMessage;
			const view = render(WorkLogGroup, { ...logOf(true, [prompt, readA, finding, readB, worker]), folds });
			await fireEvent.click(screen.getByRole('button', { name: /^Show work details/ }));
			expect(['read-a', 'read-b'].map(shown)).toEqual([true, true]);
			view.unmount();

			// The finding completes while the reader is elsewhere: the run splits.
			const split = [prompt, readA, { ...finding, streaming: false }, readB, worker];
			const again = render(WorkLogGroup, { ...logOf(true, split), folds });
			expect(screen.getAllByRole('button', { name: /^Hide work details:/ })).toHaveLength(2);
			expect(['read-a', 'read-b'].map(shown)).toEqual([true, true]);
			expect(folds.current).toEqual({ 'prompt:run-read-a..finding-p': true, 'prompt:run-read-b..worker': true });
			again.unmount();

			// Settling drops the memory; the open runs become the open turn fold.
			const settled = render(WorkLogGroup, { ...logOf(false, split), folds });
			expect(folds.current).toEqual({ 'prompt:turn': true });
			settled.unmount();
		});

		// Round five of #2297: open state is decided from the stored ranges and
		// the current runs alone, so every path into a split reads the same.
		describe('runs stored as ranges', () => {
			const prompt = turn[0];
			const readA = { ...message, id: 'read-a', content: 'Read A' };
			const finding: ChatMessage = { id: 'finding-p', role: 'assistant', type: 'text', content: 'Found:\n- a shared token', streaming: true };
			const readB = { ...message, id: 'read-b', content: 'Read B' };
			const worker = { id: 'worker', type: 'subagent', role: 'assistant', agentName: 'Reviewer', agentStatus: 'running', toolId: 'task-1' } as ChatMessage;
			const whole = (first = prompt) => [first, readA, finding, readB, worker];
			const split = (first = prompt) => [first, readA, { ...finding, streaming: false }, readB, worker];

			it('keeps both parts open when the turn gets its server id, remounts and splits', async () => {
				const storage = memoryStorage();
				const folds = createFoldState(storage);
				const view = render(WorkLogGroup, { ...logOf(true, whole()), folds });
				await fireEvent.click(screen.getByRole('button', { name: /^Show work details/ }));
				expect(Object.keys(folds.current)).toEqual(['prompt:run-read-a..worker']);
				view.unmount();

				const reconciled = { ...prompt, serverId: 'srv-1' };
				render(WorkLogGroup, { ...logOf(true, split(reconciled)), folds });
				expect(['read-a', 'read-b'].map(shown)).toEqual([true, true]);
				expect(folds.current).toEqual({ 'srv-1:run-read-a..finding-p': true, 'srv-1:run-read-b..worker': true });
			});

			// Review of #2297: the reducer acks an optimistic steer by keeping its
			// `id` and adding a `serverId`, and rows are keyed by `serverId` first.
			// A range opened before the ack must still name the run after it.
			it('keeps a run that starts at a steer open through the steer ack, closes it, and settles closed', async () => {
				const folds = createFoldState(memoryStorage());
				const steer: ChatMessage = { id: 'steer-opt', role: 'user', content: 'Check the tests too', turnId: 'turn-1' };
				const readS = { ...message, id: 'read-s', content: 'Read S' };
				const proseS: ChatMessage = { id: 'prose-s', role: 'assistant', type: 'text', content: 'Tests checked.' };
				const tail = { ...message, id: 'tail', content: 'Tail', toolStatus: 'running' as const, streaming: true };
				const live = (first: ChatMessage) => [prompt, readA, { ...finding, streaming: false }, first, readS, proseS, tail];
				const view = render(WorkLogGroup, { ...logOf(true, live(steer)), folds });
				const labels = screen.getAllByRole('button', { name: /^Show work details/ });
				expect(labels).toHaveLength(2);
				await fireEvent.click(labels[1]);
				expect(shown('read-s')).toBe(true);
				expect(folds.current).toEqual({ 'prompt:run-steer-opt..prose-s': true });

				// The ack: same row, now with its server id.
				const acked = live({ ...steer, serverId: 'srv-steer' });
				await view.rerender(logOf(true, acked));
				expect(shown('read-s')).toBe(true);
				expect(folds.current).toEqual({ 'prompt:run-srv-steer..prose-s': true });

				await fireEvent.click(screen.getByRole('button', { name: /^Hide work details:/ }));
				expect(shown('read-s')).toBe(false);
				expect(folds.current).toEqual({});

				const settled = acked.filter((m) => m.id !== 'tail');
				await view.rerender(logOf(false, settled));
				expect(folds.isOpen('prompt:turn')).toBe(false);
				expect(shown('read-s')).toBe(false);
			});

			// Review of #2297: the steer is acked while the group is unmounted and
			// the page reloads from server history, where the row has only its
			// server id. The range opened under the optimistic id must still open
			// the run, close with it, and never reopen the log at settle.
			it('keeps a steer-started run open after an ack while away and a reload from history, and settles closed after closing it', async () => {
				const storage = memoryStorage();
				const steer: ChatMessage = { id: 'steer-opt', role: 'user', content: 'Check the tests too', turnId: 'turn-1' };
				const readS = { ...message, id: 'read-s', content: 'Read S' };
				const proseS: ChatMessage = { id: 'prose-s', role: 'assistant', type: 'text', content: 'Tests checked.' };
				const tail = { ...message, id: 'tail', content: 'Tail', toolStatus: 'running' as const, streaming: true };
				const live = (first: ChatMessage) => [prompt, readA, { ...finding, streaming: false }, first, readS, proseS, tail];
				const first = render(WorkLogGroup, { ...logOf(true, live(steer)), folds: createFoldState(storage) });
				await fireEvent.click(screen.getAllByRole('button', { name: /^Show work details/ })[1]);
				expect(shown('read-s')).toBe(true);
				first.unmount();

				// Reloaded from server history: the steer row is only its server id.
				const history = live({ ...steer, id: 'srv-steer' });
				const folds = createFoldState(storage);
				expect(folds.current).toEqual({ 'prompt:run-steer-opt..prose-s': true });
				const view = render(WorkLogGroup, { ...logOf(true, history), folds });
				expect(shown('read-s')).toBe(true);
				expect(folds.current).toEqual({ 'prompt:run-srv-steer..prose-s': true });

				await fireEvent.click(screen.getByRole('button', { name: /^Hide work details:/ }));
				expect(shown('read-s')).toBe(false);
				expect(folds.current).toEqual({});

				await view.rerender(logOf(false, history.filter((m) => m.id !== 'tail')));
				expect(folds.isOpen('prompt:turn')).toBe(false);
				expect(shown('read-s')).toBe(false);
			});

			it('does not open a run of another session whose turn has the same key', async () => {
				const folds = createFoldState(memoryStorage());
				const first = render(WorkLogGroup, { ...logOf(true, whole()), folds });
				await fireEvent.click(screen.getByRole('button', { name: /^Show work details/ }));
				first.unmount();

				const other = [prompt, { ...readA, id: 'b-read-a' }, { ...finding, id: 'b-finding' }, { ...readB, id: 'b-read-b' }, { ...worker, id: 'b-worker' }];
				render(WorkLogGroup, { ...logOf(true, other), folds });
				expect(['b-read-a', 'b-read-b'].map(shown)).toEqual([false, false]);
				// The other session's open run is not this group's to rewrite.
				expect(folds.current).toEqual({ 'prompt:run-read-a..worker': true });
			});
		});
	});
});
