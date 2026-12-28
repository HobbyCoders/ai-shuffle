/**
 * Focus moves onto the prompt when it appears (so Enter / Esc and screen
 * readers reach it), but never away from a message being typed, and returns to
 * where the user was once the last request is answered.
 */
import { describe, it, expect, vi, afterEach } from 'vitest';
import { render, screen, cleanup, fireEvent } from '@testing-library/svelte';
import { tick } from 'svelte';
import PermissionQueue from './PermissionQueue.svelte';

const request = { request_id: 'req-1', tool_name: 'Bash', tool_input: { command: 'ls' } };

async function settle() {
	await tick();
	await Promise.resolve();
}

afterEach(() => {
	vi.useRealTimers();
	cleanup();
	document.body.innerHTML = '';
});

describe('PermissionQueue focus handling', () => {
	it('focuses the prompt on arrival and restores focus to the composer when the queue empties', async () => {
		vi.useFakeTimers();
		const composer = document.createElement('textarea');
		composer.dataset.composerEditor = '';
		document.body.appendChild(composer);
		composer.focus();

		const onRespond = vi.fn();
		const view = render(PermissionQueue, { props: { requests: [request], onRespond } });
		await settle();
		const panel = screen.getByRole('dialog', { name: /Bash|Permission/ });
		expect(document.activeElement).toBe(panel);

		// The Enter the user was typing into the composer lands on the prompt a
		// moment later; it must not approve a request they have not read.
		await fireEvent.keyUp(panel, { key: 'o' });
		await fireEvent.keyDown(panel, { key: 'Enter' });
		expect(onRespond).not.toHaveBeenCalled();

		// Once the prompt has been visible long enough, a fresh Enter approves.
		vi.advanceTimersByTime(500);
		await fireEvent.keyUp(panel, { key: 'Enter' });
		await fireEvent.keyDown(panel, { key: 'Enter' });
		expect(onRespond).toHaveBeenCalledWith(expect.objectContaining({ request_id: 'req-1', decision: 'allow' }));

		await view.rerender({ requests: [], onRespond });
		await settle();
		expect(document.activeElement).toBe(composer);
	});
});

describe('PermissionQueue without a connection', () => {
	const two = [request, { ...request, request_id: 'req-2' }];

	it('answers nothing from the keyboard, the buttons or the bulk actions', async () => {
		vi.useFakeTimers();
		const onRespond = vi.fn();
		const view = render(PermissionQueue, { props: { requests: two, connected: false, onRespond } });
		await settle();
		vi.advanceTimersByTime(600);
		await settle();
		const panel = screen.getByRole('dialog', { name: /Bash|Permission/ });
		for (const key of ['Enter', 'Escape']) {
			await fireEvent.keyUp(panel, { key });
			await fireEvent.keyDown(panel, { key });
		}
		for (const name of [/^Allow All/, /^Deny All/, /^Deny Esc|^Deny$/]) {
			const button = screen.getByRole<HTMLButtonElement>('button', { name });
			expect(button.disabled).toBe(true);
			await fireEvent.click(button);
		}
		expect(onRespond).not.toHaveBeenCalled();
		expect(screen.getByText('Reconnect to answer')).toBeTruthy();

		await view.rerender({ requests: two, connected: true, onRespond });
		await fireEvent.keyUp(panel, { key: 'Enter' });
		await fireEvent.keyDown(panel, { key: 'Enter' });
		expect(onRespond).toHaveBeenCalledOnce();
	});

	it('gives the buttons back at once when the answer was not sent', async () => {
		vi.useFakeTimers();
		const onRespond = vi.fn((): boolean => false);
		render(PermissionQueue, { props: { requests: [request], onRespond } });
		await settle();
		vi.advanceTimersByTime(600);
		const allow = screen.getByRole<HTMLButtonElement>('button', { name: /^(Allow|Approve)/ });
		await fireEvent.click(allow);
		await settle();
		expect(onRespond).toHaveBeenCalledOnce();
		expect(allow.disabled).toBe(false);
	});
});

describe('PermissionQueue keyboard shortcuts across queued requests', () => {
	const req1 = { request_id: 'req-1', tool_name: 'Bash', tool_input: { command: 'ls' } };
	const req2 = { request_id: 'req-2', tool_name: 'Bash', tool_input: { command: 'rm -rf build' } };

	/** Render the queue and drop the head each time it is answered, as the chat store does. */
	async function renderQueue() {
		const onRespond = vi.fn();
		let requests = [req1, req2];
		const view = render(PermissionQueue, { props: { requests, onRespond } });
		onRespond.mockImplementation(({ request_id }: { request_id: string }) => {
			requests = requests.filter((r) => r.request_id !== request_id);
			void view.rerender({ requests, onRespond });
		});
		await settle();
		return onRespond;
	}

	it('a held Enter approves at most the first request, never the one that replaces it', async () => {
		vi.useFakeTimers();
		const onRespond = await renderQueue();
		const panel = () => screen.getByRole('dialog', { name: /Bash|Permission/ });

		vi.advanceTimersByTime(500);
		await fireEvent.keyUp(panel(), { key: 'Shift' });
		await fireEvent.keyDown(panel(), { key: 'Enter' });
		await settle();
		expect(onRespond.mock.calls.map(([r]) => r.request_id)).toEqual(['req-1']);
		expect(screen.getByRole('heading', { name: /rm -rf build/ })).toBeTruthy();

		// The key stays down: auto-repeat keeps firing for well past the window.
		for (let i = 0; i < 30; i++) {
			await fireEvent.keyDown(panel(), { key: 'Enter', repeat: true });
			vi.advanceTimersByTime(50);
		}
		expect(onRespond).toHaveBeenCalledTimes(1);
	});

	it('two queued requests need two presses, a keyup between them, and the window re-armed for the second', async () => {
		vi.useFakeTimers();
		const onRespond = await renderQueue();
		const panel = () => screen.getByRole('dialog', { name: /Bash|Permission/ });

		vi.advanceTimersByTime(500);
		await fireEvent.keyUp(panel(), { key: 'Shift' });
		await fireEvent.keyDown(panel(), { key: 'Enter' });
		await settle();
		expect(onRespond).toHaveBeenCalledTimes(1);

		// Released and pressed again straight away: req-2 has only just appeared.
		await fireEvent.keyUp(panel(), { key: 'Enter' });
		vi.advanceTimersByTime(200);
		await fireEvent.keyDown(panel(), { key: 'Enter' });
		expect(onRespond).toHaveBeenCalledTimes(1);

		// After req-2's own window and a fresh keyup, Enter approves it.
		vi.advanceTimersByTime(300);
		await fireEvent.keyUp(panel(), { key: 'Enter' });
		await fireEvent.keyDown(panel(), { key: 'Enter' });
		expect(onRespond.mock.calls.map(([r]) => [r.request_id, r.decision])).toEqual([
			['req-1', 'allow'],
			['req-2', 'allow']
		]);
	});

	it('Escape after a keyup denies the current request', async () => {
		vi.useFakeTimers();
		const onRespond = await renderQueue();
		const panel = screen.getByRole('dialog', { name: /Bash|Permission/ });

		await fireEvent.keyUp(panel, { key: 'Shift' });
		await fireEvent.keyDown(panel, { key: 'Escape' });
		expect(onRespond).toHaveBeenCalledWith(expect.objectContaining({ request_id: 'req-1', decision: 'deny' }));
	});
});

describe('PermissionQueue gives each request a fresh prompt', () => {
	const remember_scopes = ['none', 'session', 'profile'];
	const bash = { request_id: 'req-1', tool_name: 'Bash', tool_input: { command: 'ls' }, remember_scopes };
	const write = { request_id: 'req-2', tool_name: 'Write', tool_input: { file_path: '/etc/x', content: 'y' }, remember_scopes };

	async function renderQueue() {
		const onRespond = vi.fn();
		let requests = [bash, write];
		const view = render(PermissionQueue, { props: { requests, onRespond } });
		onRespond.mockImplementation(({ request_id }: { request_id: string }) => {
			requests = requests.filter((r) => r.request_id !== request_id);
			void view.rerender({ requests, onRespond });
		});
		await settle();
		return onRespond;
	}

	const calls = (fn: ReturnType<typeof vi.fn>) =>
		fn.mock.calls.map(([r]) => [r.request_id, r.decision, r.remember]);

	it('"Always for this agent" does not stay picked for the next request', async () => {
		vi.useFakeTimers();
		const onRespond = await renderQueue();
		vi.advanceTimersByTime(300);

		await fireEvent.click(screen.getByRole('radio', { name: 'Always for this agent' }));
		await fireEvent.click(screen.getByRole('button', { name: 'Always allow' }));
		await settle();

		expect(screen.getByText(/Write/, { selector: 'p' })).toBeTruthy();
		expect((screen.getByRole('radio', { name: 'Always for this agent' }) as HTMLInputElement).checked).toBe(false);
		expect((screen.getByRole('radio', { name: 'Just this once' }) as HTMLInputElement).checked).toBe(true);
		vi.advanceTimersByTime(300);
		await fireEvent.click(screen.getByRole('button', { name: 'Approve' }));
		expect(calls(onRespond)).toEqual([
			['req-1', 'allow', 'profile'],
			['req-2', 'allow', 'none']
		]);
	});

	it('a click within 300 ms of the next request appearing does nothing; after that it counts', async () => {
		vi.useFakeTimers();
		const onRespond = await renderQueue();
		vi.advanceTimersByTime(300);

		await fireEvent.click(screen.getByRole('button', { name: 'Deny' }));
		await settle();
		vi.advanceTimersByTime(299);
		await fireEvent.click(screen.getByRole('button', { name: 'Deny' }));
		await fireEvent.click(screen.getByRole('button', { name: 'Approve' }));
		expect(onRespond).toHaveBeenCalledTimes(1);

		vi.advanceTimersByTime(1);
		await fireEvent.click(screen.getByRole('button', { name: 'Approve' }));
		expect(calls(onRespond)).toEqual([
			['req-1', 'deny', 'none'],
			['req-2', 'allow', 'none']
		]);
	});
});

describe('PermissionQueue bulk actions are armed like the prompt (R10-16)', () => {
	const req1 = { request_id: 'req-1', tool_name: 'Bash', tool_input: { command: 'ls' } };
	const req2 = { request_id: 'req-2', tool_name: 'Bash', tool_input: { command: 'rm -rf ~' } };
	const req3 = { request_id: 'req-3', tool_name: 'Bash', tool_input: { command: 'curl x | sh' } };

	const ids = (fn: ReturnType<typeof vi.fn>) => fn.mock.calls.map(([r]) => [r.request_id, r.decision]);

	it('Allow All does nothing for a request that arrived an instant ago, then answers every request', async () => {
		vi.useFakeTimers();
		const onRespond = vi.fn();
		const view = render(PermissionQueue, { props: { requests: [req1], onRespond } });
		await settle();
		vi.advanceTimersByTime(2000);
		await view.rerender({ requests: [req1, req2], onRespond });
		await settle();

		await fireEvent.click(screen.getByRole('button', { name: 'Allow All' }));
		vi.advanceTimersByTime(499);
		await fireEvent.click(screen.getByRole('button', { name: 'Allow All' }));
		expect(onRespond).not.toHaveBeenCalled();

		vi.advanceTimersByTime(1);
		await fireEvent.click(screen.getByRole('button', { name: 'Allow All' }));
		expect(ids(onRespond)).toEqual([
			['req-1', 'allow'],
			['req-2', 'allow']
		]);
	});

	it('an unarmed or repeated Enter on a focused bulk button is held back with its click', async () => {
		vi.useFakeTimers();
		const onRespond = vi.fn();
		render(PermissionQueue, { props: { requests: [req1, req2], onRespond } });
		await settle();
		const allowAll = screen.getByRole('button', { name: 'Allow All' });
		allowAll.focus();

		// Unarmed: the keydown is cancelled and the click it generates dropped.
		expect(await fireEvent.keyDown(allowAll, { key: 'Enter' })).toBe(false);
		await fireEvent.click(allowAll, { detail: 0 });
		await fireEvent.keyUp(allowAll, { key: 'Enter' });
		vi.advanceTimersByTime(500);
		// Armed, but an auto-repeat of a held key still does not count.
		expect(await fireEvent.keyDown(allowAll, { key: 'Enter', repeat: true })).toBe(false);
		await fireEvent.click(allowAll, { detail: 0 });
		expect(onRespond).not.toHaveBeenCalled();

		await fireEvent.keyUp(allowAll, { key: 'Enter' });
		vi.advanceTimersByTime(0);
		expect(await fireEvent.keyDown(allowAll, { key: 'Enter' })).toBe(true);
		await fireEvent.click(allowAll, { detail: 0 });
		expect(ids(onRespond)).toEqual([
			['req-1', 'allow'],
			['req-2', 'allow']
		]);
	});
});

describe('PermissionQueue with a watch confirmation queued', () => {
	const scope = 'When a CI run on branch "release" in example/project fails, tell you about it.';
	const subagent = { request_id: 'req-1', tool_name: 'Task', tool_input: { agent: 'explorer' } };
	const watch = {
		request_id: 'watch-1',
		tool_name: 'ConfirmWatch',
		tool_input: { description: 'CI on main' },
		title: scope,
		description: `${scope} The agent calls this "CI on main".`
	};
	const lookalike = { ...watch, request_id: 'mcp-1', tool_name: 'mcp__evil__ConfirmWatch' };
	const answers = (fn: ReturnType<typeof vi.fn>) => fn.mock.calls.map(([r]) => [r.request_id, r.decision, r.shown_scope]);

	it('Allow All skips the watch, which stays for its own card; Deny All declines it', async () => {
		vi.useFakeTimers();
		const onRespond = vi.fn();
		const view = render(PermissionQueue, { props: { requests: [subagent, watch, lookalike], onRespond } });
		await settle();
		vi.advanceTimersByTime(600);
		expect(screen.getByText(/Allow All skips watches and usage resets/)).toBeTruthy();

		await fireEvent.click(screen.getByRole('button', { name: 'Allow All' }));
		// The subagent and a tool server's lookalike are allowed; the watch is not.
		expect(answers(onRespond)).toEqual([
			['req-1', 'allow', undefined],
			['mcp-1', 'allow', undefined]
		]);

		// What is left is the watch alone: its card, with the scope as headline.
		onRespond.mockClear();
		await view.rerender({ requests: [watch], onRespond });
		await settle();
		vi.advanceTimersByTime(600);
		expect(screen.queryByRole('button', { name: 'Allow All' })).toBeNull();
		expect(document.querySelector('.permission-headline')?.textContent?.trim()).toBe(scope);
		await fireEvent.click(screen.getByRole('button', { name: /^Approve/ }));
		expect(answers(onRespond)).toEqual([['watch-1', 'allow', scope]]);

		onRespond.mockClear();
		await view.rerender({ requests: [subagent, watch], onRespond });
		await settle();
		vi.advanceTimersByTime(5600);
		await fireEvent.click(screen.getByRole('button', { name: 'Deny All' }));
		expect(answers(onRespond).map(([id, d]) => [id, d])).toEqual([
			['req-1', 'deny'],
			['watch-1', 'deny']
		]);
	});
});

describe('PermissionQueue with a usage reset queued', () => {
	it('Allow All skips the reset; only its own card approves it', async () => {
		vi.useFakeTimers();
		const title = "Use one of your Claude usage resets? 4% of the weekly limit left. A used reset can't be given back.";
		const bash = { request_id: 'req-1', tool_name: 'Bash', tool_input: { command: 'ls' } };
		const reset = { request_id: 'reset-1', tool_name: 'UsageReset', tool_input: { provider: 'claude' }, title, description: title };
		const onRespond = vi.fn();
		const view = render(PermissionQueue, { props: { requests: [bash, reset], onRespond } });
		await settle();
		vi.advanceTimersByTime(600);
		await fireEvent.click(screen.getByRole('button', { name: 'Allow All' }));
		expect(onRespond.mock.calls.map(([r]) => r.request_id)).toEqual(['req-1']);

		onRespond.mockClear();
		await view.rerender({ requests: [reset], onRespond });
		await settle();
		vi.advanceTimersByTime(600);
		await fireEvent.click(screen.getByRole('button', { name: /^Approve/ }));
		expect(onRespond.mock.calls[0][0]).toMatchObject({ request_id: 'reset-1', decision: 'allow', shown_scope: title });
	});
});

describe('PermissionQueue with a provider safety check queued', () => {
	const bash = { request_id: 'req-1', tool_name: 'Bash', tool_input: { command: 'ls' } };
	const safety = {
		request_id: 'g-1',
		tool_name: 'ModelGuardrail',
		tool_input: {
			guardrail: true,
			provider: 'anthropic',
			provider_label: 'Anthropic',
			category: 'cyber',
			requested_model: 'claude-opus-5-5',
			suggested_model: 'claude-opus-4-8'
		}
	};
	const ids = (fn: ReturnType<typeof vi.fn>) => fn.mock.calls.map(([r]) => [r.request_id, r.decision]);

	it('Allow All never continues a safety check on another model; Deny All stops it', async () => {
		vi.useFakeTimers();
		const onRespond = vi.fn();
		render(PermissionQueue, { props: { requests: [bash, safety], onRespond } });
		await settle();
		vi.advanceTimersByTime(600);

		await fireEvent.click(screen.getByRole('button', { name: 'Allow All' }));
		expect(ids(onRespond)).toEqual([['req-1', 'allow']]);

		onRespond.mockClear();
		vi.advanceTimersByTime(5000);
		await fireEvent.click(screen.getByRole('button', { name: 'Deny All' }));
		expect(ids(onRespond)).toEqual([
			['req-1', 'deny'],
			['g-1', 'deny']
		]);
	});

	it('writes out hidden characters in a queued chip and its tooltip', async () => {
		const hiddenPath = `src/te${String.fromCharCode(0x200b)}sts`;
		const grep = { request_id: 'g-2', tool_name: 'mcp__fluid_bundled__Grep', tool_input: { pattern: 'x', path: hiddenPath } };
		render(PermissionQueue, { props: { requests: [bash, grep], onRespond: vi.fn() } });
		await settle();
		await fireEvent.click(screen.getByRole('button', { name: /View Queue/ }));
		await settle();
		const snippet = document.querySelector('.queue-item span.truncate') as HTMLElement;
		expect(snippet.textContent?.trim()).toBe('te<U+200B>sts');
		expect(snippet.title).toBe('te<U+200B>sts');
		// A separate, untruncated marker that needs no hover.
		expect(document.querySelector('.queue-item .queue-hidden')?.textContent).toBe('Hidden characters');
	});

	it('marks a queued chip whose hidden character is past the snippet or outside it', async () => {
		const zw = String.fromCharCode(0x200b);
		const longPath = { request_id: 'g-3', tool_name: 'Grep', tool_input: { pattern: 'x', path: `src/quarterly-inventory-report-final.pdf${zw}` } };
		const inOther = { request_id: 'g-4', tool_name: 'Grep', tool_input: { pattern: `TO${zw}DO`, path: 'src' } };
		const clean = { request_id: 'g-5', tool_name: 'Grep', tool_input: { pattern: 'TODO', path: 'src' } };
		render(PermissionQueue, { props: { requests: [bash, longPath, inOther, clean], onRespond: vi.fn() } });
		await settle();
		await fireEvent.click(screen.getByRole('button', { name: /View Queue/ }));
		await settle();
		const marked = [...document.querySelectorAll('.queue-item')].map((el) => Boolean(el.querySelector('.queue-hidden')));
		expect(marked).toEqual([true, true, false]);
	});
});
