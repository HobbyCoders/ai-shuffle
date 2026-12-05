/**
 * Behavior tests for SystemMessage's background-task rows (task_updated /
 * task_notification). These subtypes render a collapsed header matching the
 * tool-card convention: three-way status icon -> bot icon -> "Task" label ->
 * status chip -> description summary.
 */
import { describe, it, expect, afterEach, vi, beforeEach } from 'vitest';
import { render, screen, cleanup, fireEvent } from '@testing-library/svelte';
import SystemMessage from './SystemMessage.svelte';
import { flushSync } from 'svelte';
import type { ChatMessage } from '$lib/stores/types';
import { formatClock } from '$lib/utils/provider-failure';

// The Retry button on a spent retry card posts to the resume route with the
// session the chat is currently on.
const resumeSession = vi.hoisted(() => vi.fn());
const notifyError = vi.hoisted(() => vi.fn());

vi.mock('$lib/api/sessions', () => ({ resumeSession }));
vi.mock('$lib/stores/notifications', () => ({ notify: { error: notifyError } }));
vi.mock('$lib/stores/active-session', () => ({
	activeSession: {
		subscribe: (run: (v: { sessionId: string }) => void) => {
			run({ sessionId: 'sess-active' });
			return () => {};
		}
	}
}));

function makeMessage(over: Partial<ChatMessage> = {}): ChatMessage {
	return {
		id: 'sys-1',
		role: 'system',
		content: '',
		...over
	};
}

afterEach(() => {
	cleanup();
});

it('labels peer receipts as automatically delivered, without an Interrupt action', () => {
	render(SystemMessage, { message: makeMessage({ systemSubtype: 'agent_message', systemData: {
		sender: 'child', content: 'The regression test passes.', delivery: 'delivered',
	} }) });
	expect(screen.getByText('Agent message')).toBeTruthy();
	expect(screen.getByText('Delivered automatically')).toBeTruthy();
	expect(screen.queryByRole('button', { name: /interrupt/i })).toBeNull();
});


it('shows a fast_outcome note as one line with its outcome', () => {
	render(SystemMessage, { message: makeMessage({ systemSubtype: 'fast_outcome', systemData: {
		content: 'Ran at standard speed. Fast mode needs usage credits.', outcome: 'standard',
	} }) });
	const note = screen.getByTestId('fast-outcome-note');
	expect(note.getAttribute('data-outcome')).toBe('standard');
	expect(note.textContent).toContain('Ran at standard speed. Fast mode needs usage credits.');
});

describe('SystemMessage — compact_boundary', () => {
	const sizes = { pre_tokens: 182_000, post_tokens: 41_000, context_window: 200_000 };
	it.each([
		[sizes, 'Context compacted automatically: 182k → 41k of 200k'],
		[{ pre_tokens: 182_000, post_tokens: 41_000 }, 'Context compacted automatically: 182k → 41k'],
		[{ pre_tokens: 182_000 }, 'Context compacted automatically: 182k before'],
		[{}, 'Context compacted automatically.'],
		[{ post_tokens: 41_000, context_window: 200_000 }, 'Context compacted automatically: 41k after of 200k'],
		[{ context_window: 200_000 }, 'Context compacted automatically: Window: 200k'],
		[{ pre_tokens: 0, post_tokens: 0, context_window: 0 }, 'Context compacted automatically.'],
		[{ pre_tokens: NaN, post_tokens: Infinity, context_window: -1 }, 'Context compacted automatically.'],
		[{ pre_tokens: '182000', post_tokens: null }, 'Context compacted automatically.'],
		[{ pre_tokens: 1_500_000, post_tokens: 999 }, 'Context compacted automatically: 1.5M → 999'],
		// #1907: a Claude CLI card's "after" is the meter's reading, overhead included.
		[{ pre_tokens: 169_400, post_tokens: 19_600, context_post_tokens: 70_000, context_window: 200_000 },
			'Context compacted automatically: 169.4k → 70k of 200k'],
		// No overhead known: the summary-only count says so.
		[{ pre_tokens: 169_400, post_tokens: 19_600, post_tokens_basis: 'history', context_window: 200_000 },
			'Context compacted automatically: 169.4k → 19.6k of 200k (after: conversation only)'],
		// #753: a native card with a provider measurement reads it; "after"
		// is scaled from it, since that view has not been measured yet.
		[{ pre_tokens: 249_000, post_tokens: 124_500, context_window: 400_000, token_basis: 'measured' },
			'Context compacted automatically: 249k → ~124.5k of 400k'],
		// No measurement: chars/4 figures, said to be estimates.
		[{ pre_tokens: 438_000, post_tokens: 219_000, context_window: 400_000, token_basis: 'estimate' },
			'Context compacted automatically: ~438k → ~219k of 400k (estimated)'],
		[{ pre_tokens: 438_000, token_basis: 'estimate' },
			'Context compacted automatically: ~438k before (estimated)'],
		[{ context_window: 400_000, token_basis: 'estimate' }, 'Context compacted automatically: Window: 400k']
	])('renders known sizes once: %j', (metadata, expected) => {
		render(SystemMessage, { message: makeMessage({ systemSubtype: 'compact_boundary',
			systemData: { compact_metadata: { trigger: 'auto', ...metadata } } }) });
		expect(screen.getAllByText(expected)).toHaveLength(1);
		expect(screen.getByTestId('compaction-content').textContent).toBe(expected);
		expect(screen.getByTestId('compaction-content').className).not.toContain('truncate');
	});

	it.each([
		['manual', undefined, 'Context was compacted manually (/compact).'],
		['manual', 'app', 'AI Shuffle asked the agent to compact the context because the session was idle near the limit.'],
		[undefined, undefined, 'Context was compacted.']
	])('preserves the explanation for %s / %s with and without sizes', (trigger, requested_by, explanation) => {
		const message = (metadata: Record<string, unknown>) => makeMessage({ systemSubtype: 'compact_boundary',
			systemData: { compact_metadata: { trigger, requested_by, ...metadata } } });
		const { rerender } = render(SystemMessage, { message: message(sizes) });
		expect(screen.getAllByText(`${explanation} 182k → 41k of 200k.`)).toHaveLength(1);
		return rerender({ message: message({}) }).then(() => {
			expect(screen.getAllByText(explanation!)).toHaveLength(1);
		});
	});

	it('reads old CLI camelCase records, including partially normalized JSONL', async () => {
		const legacy = { trigger: 'auto', preTokens: 182_000, postTokens: 41_000, contextWindow: 200_000 };
		const { rerender } = render(SystemMessage, { message: makeMessage({ systemSubtype: 'compact_boundary',
			systemData: { compactMetadata: legacy } }) });
		expect(screen.getAllByText('Context compacted automatically: 182k → 41k of 200k')).toHaveLength(1);
		await rerender({ message: makeMessage({ systemSubtype: 'compact_boundary', systemData: {
			compactMetadata: legacy, compact_metadata: { trigger: 'auto', pre_tokens: 182_000 }
		} }) });
		expect(screen.getAllByText('Context compacted automatically: 182k → 41k of 200k')).toHaveLength(1);
	});
});

describe('SystemMessage — task_updated / task_notification', () => {
	it('shows the "Task" label, a status chip, and the description summary', () => {
		const { container } = render(SystemMessage, {
			props: {
				message: makeMessage({
					systemSubtype: 'task_updated',
					systemData: {
						task_id: 'abcd1234ef',
						patch: { status: 'running', description: 'Refactor the widget' }
					}
				})
			}
		});

		// Header name label is the literal 'Task'
		expect(screen.getByText('Task')).toBeTruthy();
		// Status chip carries the status string
		expect(screen.getByTestId('task-status-chip').textContent).toBe('running');
		// Summary is the task description, not the old "task <id> · <status> · ..." string
		expect(screen.getByText('Refactor the widget')).toBeTruthy();
		// The collapsed summary row must not carry the old noisy concatenation.
		const summary = container.querySelector('summary');
		expect(summary?.textContent).not.toContain('abcd1234');
	});

	it('falls back to the 8-char task id when there is no description', () => {
		render(SystemMessage, {
			props: {
				message: makeMessage({
					systemSubtype: 'task_notification',
					systemData: { task_id: 'abcd1234ef', patch: { status: 'stopped' } }
				})
			}
		});

		expect(screen.getByText('Task')).toBeTruthy();
		expect(screen.getByText('stopped')).toBeTruthy();
		// 8-char slice of the task id
		expect(screen.getByText('abcd1234')).toBeTruthy();
	});

	it('renders a spinner (not a check) while a task is running', () => {
		const { container } = render(SystemMessage, {
			props: {
				message: makeMessage({
					systemSubtype: 'task_updated',
					systemData: { task_id: 'run00001', patch: { status: 'running', description: 'Building' } }
				})
			}
		});

		expect(container.querySelector('.animate-spin')).not.toBeNull();
		// The green-check status icon must not be present for a running task
		expect(container.querySelector('.text-green-500')).toBeNull();
	});

	// Audit item 4: `task_started` used to render `hidden: true` — the ONE row
	// that says a background task is running never reached the transcript, so a
	// dev server launched through Monitor had no visible affordance at all until
	// it died. It now renders as the running twin of the task_updated chip.
	it('renders task_started as a running Task chip instead of hiding it', () => {
		const { container } = render(SystemMessage, {
			props: {
				message: makeMessage({
					systemSubtype: 'task_started',
					systemData: { task_id: 'srv00001', description: 'npm run dev' }
				})
			}
		});

		expect(screen.getByText('Task')).toBeTruthy();
		expect(screen.getByText('running')).toBeTruthy();
		expect(screen.getByText('npm run dev')).toBeTruthy();
		expect(container.querySelector('.animate-spin')).not.toBeNull();
	});

	it('falls back to the 8-char task id on a description-less task_started', () => {
		render(SystemMessage, {
			props: {
				message: makeMessage({
					systemSubtype: 'task_started',
					systemData: { task_id: 'abcd1234ef' }
				})
			}
		});

		expect(screen.getByText('abcd1234')).toBeTruthy();
	});

	it('renders a red X for a failed task', () => {
		const { container } = render(SystemMessage, {
			props: {
				message: makeMessage({
					systemSubtype: 'task_updated',
					systemData: { task_id: 'fail0001', patch: { status: 'failed', description: 'Boom' } }
				})
			}
		});

		expect(container.querySelector('.text-red-500')).not.toBeNull();
		expect(container.querySelector('.animate-spin')).toBeNull();
	});

	// A task somebody stopped on purpose — the user's Stop, or an agent's own
	// TaskStop of a service it no longer needs — is neither a failure nor a
	// success. It used to render the green tick (or, as `killed`, the red cross),
	// so a deliberate stop of a healthy dev server read as a crash.
	it.each(['cancelled', 'stopped'])('renders a stop square for a %s task', (status) => {
		const { container } = render(SystemMessage, {
			props: {
				message: makeMessage({
					systemSubtype: 'task_updated',
					systemData: { task_id: 'stop0001', patch: { status, description: 'npm run dev' } }
				})
			}
		});

		expect(container.querySelector('.text-amber-500')).not.toBeNull();
		expect(container.querySelector('.text-red-500')).toBeNull();
		expect(container.querySelector('.text-green-500')).toBeNull();
		expect(container.querySelector('.animate-spin')).toBeNull();
	});

	it('renders a green check for a completed task', () => {
		const { container } = render(SystemMessage, {
			props: {
				message: makeMessage({
					systemSubtype: 'task_updated',
					systemData: { task_id: 'done0001', patch: { status: 'completed', description: 'Done' } }
				})
			}
		});

		expect(container.querySelector('.text-green-500')).not.toBeNull();
		expect(container.querySelector('.animate-spin')).toBeNull();
	});

	// The tick or cross already says it; a "COMPLETED"/"FAILED" chip beside it
	// only repeated the icon. The status stays readable to a screen reader.
	it.each(['completed', 'failed', 'error'])('drops the visible chip for a %s task', (status) => {
		render(SystemMessage, {
			props: {
				message: makeMessage({
					systemSubtype: 'task_notification',
					systemData: { task_id: 'done0002', patch: { status, description: 'Done' } }
				})
			}
		});

		expect(screen.queryByTestId('task-status-chip')).toBeNull();
		expect(screen.getByText(status).className).toContain('sr-only');
	});

	it.each(['running', 'pending', 'stopped', 'cancelled', 'killed'])('keeps the chip for a %s task', (status) => {
		render(SystemMessage, {
			props: {
				message: makeMessage({
					systemSubtype: 'task_updated',
					systemData: { task_id: 'keep0001', patch: { status, description: 'npm run dev' } }
				})
			}
		});

		expect(screen.getByTestId('task-status-chip').textContent).toBe(status);
	});
});

describe('SystemMessage — provider_retry', () => {
	it.each([
		undefined,
		{},
		{ attempt: 3, max_attempts: 10, reason: 'empty response from provider', model: 'ox-alpha' },
		{ attempt: 1, max_attempts: 10, settled: true },
		{ attempt: 3, max_attempts: 10, model: 'ox-alpha', settled: true }
	])('renders no row for a transient retry: %j', (systemData) => {
		const { container } = render(SystemMessage, {
			props: { message: makeMessage({ systemSubtype: 'provider_retry', systemData }) }
		});

		expect(container.textContent).toBe('');
		expect(container.children).toHaveLength(0);
	});

	it('shows a live reconnect after a dropped connection', () => {
		const { container } = render(SystemMessage, {
			props: {
				message: makeMessage({
					systemSubtype: 'provider_retry',
					systemData: {
						attempt: 1,
						max_attempts: 2,
						model: 'gpt-6.1-sol',
						cause: 'connection_dropped'
					}
				})
			}
		});

		expect(screen.getByText('Reconnecting')).toBeTruthy();
		expect(container.textContent).toContain('attempt 1 of 2');
		expect(container.textContent).toContain('gpt-6.1-sol');
		expect(container.querySelector('.animate-spin')).not.toBeNull();
		expect(container.querySelector('[data-testid="provider-retry-button"]')).toBeNull();
	});

	it('says when the reconnect lowered the effort', () => {
		const { container } = render(SystemMessage, {
			props: {
				message: makeMessage({
					systemSubtype: 'provider_retry',
					systemData: {
						attempt: 2,
						max_attempts: 2,
						cause: 'connection_dropped',
						lowered_effort: 'high'
					}
				})
			}
		});

		expect(container.textContent).toContain(
			'Reconnecting with lower effort after the provider cut a long response'
		);
		expect(container.textContent).toContain('high');
	});

	it('collapses the dropped attempt once the reply arrived', () => {
		const { container } = render(SystemMessage, {
			props: {
				message: makeMessage({
					systemSubtype: 'provider_retry',
					systemData: {
						attempt: 1,
						max_attempts: 2,
						cause: 'connection_dropped',
						settled: true,
						superseded: { text: 'Partial answer', tools: ['Bash'] }
					}
				})
			}
		});

		expect(screen.getByText('Response interrupted — retried')).toBeTruthy();
		const details = container.querySelector('details');
		expect(details).not.toBeNull();
		expect(details?.open).toBe(false);
		expect(container.textContent).toContain('Partial answer');
		expect(container.textContent).toContain('Not run: Bash');
		expect(container.querySelector('.animate-spin')).toBeNull();
	});

	it('hides a reconnect once the reply arrived', () => {
		const { container } = render(SystemMessage, {
			props: {
				message: makeMessage({
					systemSubtype: 'provider_retry',
					systemData: { attempt: 1, max_attempts: 2, cause: 'connection_dropped', settled: true }
				})
			}
		});

		expect(container.textContent).toBe('');
	});

	it.each([
		['provider_error', 'in-stream server_error before content after 183s'],
		['no_content', 'no content for 91s']
	])('shows a live retry when the provider failed before replying (%s)', (cause, reason) => {
		const { container } = render(SystemMessage, {
			props: {
				message: makeMessage({
					systemSubtype: 'provider_retry',
					systemData: { attempt: 1, max_attempts: 3, model: 'gpt-6.1-sol', cause, reason }
				})
			}
		});

		expect(screen.getByText('Retrying')).toBeTruthy();
		expect(container.textContent).toContain(reason);
		expect(container.textContent).toContain('attempt 1 of 3');
		expect(container.textContent).toContain('gpt-6.1-sol');
		expect(container.querySelector('.animate-spin')).not.toBeNull();
		expect(container.querySelector('[data-testid="provider-retry-button"]')).toBeNull();
	});

	it('keeps a pre-content retry as a finished row once the reply arrived', () => {
		const { container } = render(SystemMessage, {
			props: {
				message: makeMessage({
					systemSubtype: 'provider_retry',
					systemData: {
						attempt: 1,
						max_attempts: 3,
						cause: 'provider_error',
						reason: 'in-stream server_error before content after 183s',
						settled: true
					}
				})
			}
		});

		expect(screen.getByText('Retried')).toBeTruthy();
		expect(container.textContent).toContain('after 183s');
		expect(container.querySelector('.animate-spin')).toBeNull();
	});
});

describe('SystemMessage — provider_retry exhausted', () => {
	beforeEach(() => {
		resumeSession.mockReset();
		notifyError.mockReset();
	});

	function exhausted(over: Record<string, unknown> = {}) {
		return makeMessage({
			systemSubtype: 'provider_retry',
			systemData: {
				attempt: 10,
				max_attempts: 10,
				model: 'ox-alpha',
				exhausted: true,
				error: 'empty response, giving up',
				...over
			}
		});
	}

	it('reads as a settled failure with a Retry button', () => {
		const { container } = render(SystemMessage, { props: { message: exhausted() } });

		expect(screen.getByText('Retry failed')).toBeTruthy();
		expect(container.textContent).toContain('10 times in a row');
		expect(container.textContent).toContain('ox-alpha');
		// Settled, not in flight: the cross replaces the spinner.
		expect(container.querySelector('.animate-spin')).toBeNull();
		expect(container.querySelector('.text-red-500')).not.toBeNull();
		expect(container.querySelector('[data-testid="provider-retry-button"]')).not.toBeNull();
	});

	it('keeps the button — disabled and spinning — while a resume runs', () => {
		const { container } = render(SystemMessage, {
			props: { message: exhausted({ resuming: true }) }
		});

		const button = container.querySelector(
			'[data-testid="provider-retry-button"]'
		) as HTMLButtonElement;
		expect(button).not.toBeNull();
		expect(button.disabled).toBe(true);
		expect(button.textContent?.trim()).toBe('Retrying…');
		// The wait is visible: the row spins instead of showing the settled cross.
		expect(container.querySelector('.animate-spin')).not.toBeNull();
	});

	it('drops the button once the session actually recovers', () => {
		const { container } = render(SystemMessage, {
			props: { message: exhausted({ recovered: true }) }
		});

		expect(screen.getByText('Retry failed')).toBeTruthy();
		expect(container.textContent).toContain('· recovered');
		expect(container.querySelector('.text-green-500')).not.toBeNull();
		expect(container.querySelector('[data-testid="provider-retry-button"]')).toBeNull();
	});

	it('drops the button once the user has moved on', () => {
		const { container } = render(SystemMessage, {
			props: { message: exhausted({ superseded: true }) }
		});

		expect(container.textContent).toContain('· superseded');
		expect(container.querySelector('.animate-spin')).toBeNull();
		expect(container.querySelector('[data-testid="provider-retry-button"]')).toBeNull();
	});

	it('resumes the active session and shows progress while the call is in flight', async () => {
		let release: (v: unknown) => void = () => {};
		resumeSession.mockReturnValue(new Promise((r) => { release = r; }));

		render(SystemMessage, { props: { message: exhausted() } });
		const button = screen.getByTestId('provider-retry-button') as HTMLButtonElement;

		await fireEvent.click(button);

		expect(resumeSession).toHaveBeenCalledWith('sess-active');
		expect(button.textContent?.trim()).toBe('Retrying…');
		expect(button.disabled).toBe(true);

		release({ turn_id: 't1', session_id: 'sess-active' });
	});

	it('re-enables and reports when the resume is refused', async () => {
		resumeSession.mockRejectedValue(new Error('a turn is already running'));

		render(SystemMessage, { props: { message: exhausted() } });
		const button = screen.getByTestId('provider-retry-button') as HTMLButtonElement;

		await fireEvent.click(button);
		await Promise.resolve();
		await Promise.resolve();

		expect(notifyError).toHaveBeenCalled();
		expect(notifyError.mock.calls[0][0]).toContain('a turn is already running');
	});
});

describe('SystemMessage — provider refusals', () => {
	beforeEach(() => {
		resumeSession.mockReset();
	});

	it('counts down a rate-limit wait while the client waits it out', () => {
		vi.useFakeTimers();
		try {
			vi.setSystemTime(new Date('2026-12-03T12:00:01Z'));
			const { container } = render(SystemMessage, {
				props: {
					message: makeMessage({
						systemSubtype: 'provider_retry',
						timestamp: '2026-12-03T12:00:00Z',
						systemData: {
							attempt: 2, max_attempts: 3, cause: 'rate_limited', reason: 'HTTP 429', delay_seconds: 5
						}
					})
				}
			});
			expect(screen.getByText('Rate limited')).toBeTruthy();
			expect(container.textContent).toContain('Retrying in 4s (attempt 2 of 3)');
			expect(container.querySelector('[data-testid="provider-retry-button"]')).toBeNull();
		} finally {
			vi.useRealTimers();
		}
	});

	it('turns a spent refusal retry into one plain line, the raw text folded, and Retry', async () => {
		resumeSession.mockResolvedValue({});
		const { container } = render(SystemMessage, {
			props: {
				message: makeMessage({
					systemSubtype: 'provider_retry',
					systemData: {
						attempt: 3, max_attempts: 3, cause: 'provider_error', reason: 'HTTP 500',
						exhausted: true, error: 'provider returned HTTP 500: upstream exploded'
					}
				})
			}
		});
		expect(screen.getByTestId('provider-failure-headline').textContent).toBe(
			'The provider had a server error (HTTP 500)'
		);
		expect(screen.getByTestId('provider-failure-advice').textContent).toContain('Gave up after 3 retries.');
		const details = container.querySelector('[data-testid="provider-failure"] details') as HTMLDetailsElement;
		expect(details.open).toBe(false);
		expect(screen.getByTestId('provider-failure-detail').textContent).toContain('upstream exploded');
		// No doubled "Error" title and "error" badge.
		expect(screen.queryByText('Error', { exact: true })).toBeNull();
		await fireEvent.click(screen.getByTestId('provider-retry-button'));
		expect(resumeSession).toHaveBeenCalledWith('sess-active');
	});

	it('gives the time the provider asked to wait until on a spent rate limit', () => {
		const failedAt = Date.now();
		render(SystemMessage, {
			props: {
				message: makeMessage({
					systemSubtype: 'provider_retry',
					timestamp: new Date(failedAt).toISOString(),
					systemData: {
						attempt: 3, max_attempts: 3, cause: 'rate_limited', reason: 'HTTP 429',
						exhausted: true, error: 'provider returned HTTP 429: slow down', retry_after_seconds: 90
					}
				})
			}
		});
		expect(screen.getByTestId('provider-failure-headline').textContent).toBe('Rate limited by the provider');
		expect(screen.getByTestId('provider-failure-advice').textContent).toContain(
			`Try again after ${formatClock(failedAt + 90_000)}`
		);
	});

	it('words a spent card by how the turn finally failed, not by the earlier refusals', () => {
		render(SystemMessage, {
			props: {
				message: makeMessage({
					systemSubtype: 'provider_retry',
					systemData: {
						attempt: 3, max_attempts: 3, cause: 'rate_limited', reason: 'HTTP 429',
						exhausted: true, error: 'Request timed out before the provider answered'
					}
				})
			}
		});
		expect(screen.getByTestId('provider-failure-headline').textContent).toBe(
			'Request timed out before the provider answered'
		);
		expect(screen.queryByText(/Rate limited/)).toBeNull();
	});

	it('drops the wait hint when its time passes while the row stays on screen', async () => {
		vi.useFakeTimers();
		try {
			vi.setSystemTime(new Date('2026-12-03T15:00:00Z'));
			render(SystemMessage, {
				props: {
					message: makeMessage({
						systemSubtype: 'error',
						timestamp: '2026-12-03T15:00:00Z',
						content: 'provider returned HTTP 429: slow down',
						systemData: { api_error_status: 429, retry_after_seconds: 300 }
					})
				}
			});
			const advice = () => screen.getByTestId('provider-failure-advice').textContent ?? '';
			expect(advice()).toContain('Try again after');
			await vi.advanceTimersByTimeAsync(301_000);
			flushSync();
			expect(advice()).not.toContain('Try again after');
			expect(advice()).toContain('Wait a minute and try again');
		} finally {
			vi.useRealTimers();
		}
	});

	it('counts a spent card\'s wait from the final refusal, not from the card', async () => {
		vi.useFakeTimers();
		try {
			vi.setSystemTime(new Date('2026-12-03T12:00:50Z'));
			render(SystemMessage, {
				props: {
					message: makeMessage({
						systemSubtype: 'provider_retry',
						timestamp: '2026-12-03T12:00:00Z',
						systemData: {
							attempt: 3, max_attempts: 3, cause: 'provider_error', reason: 'HTTP 503',
							exhausted: true, error: 'provider returned HTTP 503: busy', api_error_status: 503,
							retry_after_seconds: 45, failed_at_ms: Date.parse('2026-12-03T12:00:21Z')
						}
					})
				}
			});
			const advice = () => screen.getByTestId('provider-failure-advice').textContent ?? '';
			// 12:00:21 + 45 s = 12:01:06: still ahead at 12:00:50.
			expect(advice()).toContain('Try again after');
			await vi.advanceTimersByTimeAsync(17_000);
			flushSync();
			expect(advice()).not.toContain('Try again after');
		} finally {
			vi.useRealTimers();
		}
	});

	it('keeps a re-spent card\'s new wait to its own deadline after the card sat open', async () => {
		vi.useFakeTimers();
		try {
			vi.setSystemTime(new Date('2026-12-03T12:00:00Z'));
			const spent = (extra: Record<string, unknown>) =>
				makeMessage({
					systemSubtype: 'provider_retry',
					timestamp: '2026-12-03T12:00:00Z',
					systemData: {
						attempt: 3, max_attempts: 3, cause: 'provider_error', reason: 'HTTP 500',
						exhausted: true, error: 'provider returned HTTP 500: boom', api_error_status: 500, ...extra
					}
				});
			const { rerender } = render(SystemMessage, { props: { message: spent({}) } });
			const advice = () => screen.getByTestId('provider-failure-advice').textContent ?? '';
			expect(advice()).not.toContain('Try again after');
			// Ten minutes later Retry meets a 503 asking for 45 s; the same row
			// takes the new failure without a fresh mount.
			await vi.advanceTimersByTimeAsync(600_000);
			const failedAt = Date.now();
			await rerender({
				message: spent({
					error: 'provider returned HTTP 503: busy', api_error_status: 503,
					retry_after_seconds: 45, failed_at_ms: failedAt
				})
			});
			flushSync();
			expect(advice()).toContain('Try again after');
			await vi.advanceTimersByTimeAsync(46_000);
			flushSync();
			expect(advice()).not.toContain('Try again after');
		} finally {
			vi.useRealTimers();
		}
	});

	it('shows a typed refusal that ended a turn after in-stream retries', () => {
		const failedAt = Date.now();
		render(SystemMessage, {
			props: {
				message: makeMessage({
					systemSubtype: 'provider_retry',
					timestamp: new Date(failedAt).toISOString(),
					systemData: {
						attempt: 3, max_attempts: 3, cause: 'provider_error', reason: 'in-stream server_is_overloaded',
						exhausted: true, error: 'provider returned HTTP 429: slow down', api_error_status: 429,
						retry_after_seconds: 90, failed_at_ms: failedAt
					}
				})
			}
		});
		expect(screen.getByTestId('provider-failure-headline').textContent).toBe('Rate limited by the provider');
		expect(screen.getByTestId('provider-failure-advice').textContent).toContain(
			`Try again after ${formatClock(failedAt + 90_000)}`
		);
		expect(screen.getByTestId('provider-retry-button')).toBeTruthy();
	});

	it('leaves a spent card that ended on a usage limit to the limit banner, without Retry', () => {
		render(SystemMessage, {
			props: {
				message: makeMessage({
					systemSubtype: 'provider_retry',
					systemData: {
						attempt: 3, max_attempts: 3, cause: 'rate_limited', reason: 'HTTP 429',
						exhausted: true, error: 'usage limit reached', api_error_status: 429, usage_limit: true
					}
				})
			}
		});
		expect(screen.getByTestId('provider-failure-headline').textContent).toBe('Usage limit reached');
		expect(screen.queryByTestId('provider-retry-button')).toBeNull();
	});

	it('drops a wait hint whose time has passed', () => {
		render(SystemMessage, {
			props: {
				message: makeMessage({
					systemSubtype: 'error',
					timestamp: new Date(Date.now() - 600_000).toISOString(),
					content: 'provider returned HTTP 503: busy',
					systemData: { api_error_status: 503, retry_after_seconds: 300 }
				})
			}
		});
		expect(screen.getByTestId('provider-failure-advice').textContent).not.toContain('Try again after');
	});

	it('words a plain error row and folds the raw text, without Retry', () => {
		render(SystemMessage, {
			props: {
				message: makeMessage({
					systemSubtype: 'error',
					content: 'provider returned HTTP 503: overloaded',
					systemData: { api_error_status: 503 }
				})
			}
		});
		expect(screen.getByTestId('provider-failure-headline').textContent).toBe('The provider is overloaded');
		expect(screen.getByTestId('provider-failure-detail').textContent).toContain('overloaded');
		expect(screen.queryByTestId('provider-retry-button')).toBeNull();
	});

	it('leaves a usage limit to the scheduled resume', () => {
		render(SystemMessage, {
			props: {
				message: makeMessage({
					systemSubtype: 'error',
					content: 'usage limit reached',
					systemData: { api_error_status: 429, usage_limit: true }
				})
			}
		});
		expect(screen.getByTestId('provider-failure-headline').textContent).toBe('Usage limit reached');
		expect(screen.queryByTestId('provider-retry-button')).toBeNull();
	});

	it('shows an unrecognised short error as the line itself, nothing folded', () => {
		const { container } = render(SystemMessage, {
			props: { message: makeMessage({ systemSubtype: 'error', content: 'something broke' }) }
		});
		expect(screen.getByTestId('provider-failure-headline').textContent).toBe('Turn failed');
		expect(screen.getByTestId('provider-failure-advice').textContent).toBe('something broke');
		expect(container.querySelector('[data-testid="provider-failure-detail"]')).toBeNull();
	});
});

describe('SystemMessage — generic system rows', () => {
	it('renders as a flat row with a collapsed details body', () => {
		const { container } = render(SystemMessage, {
			props: {
				message: makeMessage({
					systemSubtype: 'informational',
					content: 'Something worth noting',
					systemData: { content: 'Something worth noting' }
				})
			}
		});

		// Flat-row idiom, not the old boxed card.
		expect(container.querySelector('.sys-card')).toBeNull();
		expect(container.querySelector('.sys-flat')).not.toBeNull();
		const details = container.querySelector('details');
		expect(details).not.toBeNull();
		// Collapsed by default; the body lives behind the summary row.
		expect((details as HTMLDetailsElement).open).toBe(false);
		expect(container.querySelector('summary.sys-row')).not.toBeNull();
		expect(container.querySelector('.sys-body')).not.toBeNull();
	});
});

describe('SystemMessage — agent compaction', () => {
	it('shows the Context Compacted card with the trigger and the size', () => {
		const { container } = render(SystemMessage, {
			props: {
				message: makeMessage({
					systemSubtype: 'compact_boundary',
					systemData: {
						compact_metadata: { trigger: 'auto', pre_tokens: 166397, post_tokens: 34856 }
					}
				})
			}
		});
		const text = container.textContent ?? '';
		expect(text).toContain('Context Compacted');
		expect(text).toContain('Context compacted automatically: 166.4k → 34.9k');
	});

	it('names a typed /compact as manual', () => {
		const { container } = render(SystemMessage, {
			props: {
				message: makeMessage({
					systemSubtype: 'compact_boundary',
					systemData: { compact_metadata: { trigger: 'manual' } }
				})
			}
		});
		const text = container.textContent ?? '';
		expect(text).toContain('Context Compacted');
		expect(text).toContain('Context was compacted manually (/compact).');
		expect(text).toContain('manual');
	});

	it('still says manual alongside the known before and after sizes (#1794)', () => {
		const { container } = render(SystemMessage, {
			props: {
				message: makeMessage({
					systemSubtype: 'compact_boundary',
					systemData: {
						compact_metadata: { trigger: 'manual', pre_tokens: 62365, post_tokens: 4119 }
					}
				})
			}
		});
		const text = container.textContent ?? '';
		expect(text).toContain('Context was compacted manually (/compact). 62.4k → 4.1k.');
	});

	it('does not call a compaction with no trigger manual', () => {
		const { container } = render(SystemMessage, {
			props: {
				message: makeMessage({
					systemSubtype: 'compact_boundary',
					systemData: { compact_metadata: { pre_tokens: 50000 } }
				})
			}
		});
		const text = container.textContent ?? '';
		expect(text).toContain('Context was compacted. 50k before.');
		expect(text).not.toContain('manual');
	});

	it('says the app asked for a /compact it sent itself (#1820)', () => {
		const { container } = render(SystemMessage, {
			props: {
				message: makeMessage({
					systemSubtype: 'compact_boundary',
					systemData: {
						compact_metadata: { trigger: 'manual', requested_by: 'app', pre_tokens: 870000 }
					}
				})
			}
		});
		const text = container.textContent ?? '';
		expect(text).toContain('Context Compacted');
		expect(text).toContain('AI Shuffle asked the agent to compact the context');
		expect(text).not.toContain('compacted manually (/compact)');
	});

	it('shows a failed /compact as failed with its reason, not as compacted (#1820)', () => {
		const { container } = render(SystemMessage, {
			props: {
				message: makeMessage({
					systemSubtype: 'compact_failed',
					systemData: { reason: 'Not enough messages to compact.', requested_by: 'user' }
				})
			}
		});
		const text = container.textContent ?? '';
		expect(text).toContain('Compaction Failed');
		expect(text).toContain('The agent did not compact the context. Reason: Not enough messages to compact.');
		expect(text).toContain('Nothing was summarized and the conversation is unchanged; a message queued after it is still sent.');
		expect(text).not.toContain('Context Compacted');
	});

	it('says a failed compaction summarized nothing when its reason has no full stop', () => {
		const { container } = render(SystemMessage, {
			props: {
				message: makeMessage({
					systemSubtype: 'compact_failed',
					systemData: {
						reason: 'Not compacted · Fluid could not compact the conversation (bridge timeout); it is left as it is',
						requested_by: 'user'
					}
				})
			}
		});
		const text = container.textContent ?? '';
		expect(text).toContain('Compaction Failed');
		expect(text).toContain('(bridge timeout); it is left as it is. Nothing was summarized');
	});

	it('shows a compaction with nothing left to reclaim as a no-op, not a failure', () => {
		const { container } = render(SystemMessage, {
			props: {
				message: makeMessage({
					systemSubtype: 'compact_failed',
					systemData: {
						reason: 'Nothing more to compact: the context is already as small as it gets',
						nothing_to_compact: true,
						requested_by: 'user'
					}
				})
			}
		});
		const text = container.textContent ?? '';
		expect(text).toContain('Nothing More to Compact');
		expect(text).toContain('while keeping the current work as it is, so it was left unchanged');
		expect(text).toContain('Nothing was summarized.');
		expect(text).not.toContain('Compaction Failed');
		expect(text).not.toContain('Context Compacted');
	});
});

describe('SystemMessage — readable labels (#1346)', () => {
	it('shows an Away decision with readable text, never the raw away_decision name', () => {
		const content = 'Deploy target → staging (recommended)';
		const { container } = render(SystemMessage, { message: makeMessage({
			systemSubtype: 'away_decision', content,
			systemData: { kind: 'answered', content, decisions: [{ question: 'Where?', header: 'Deploy target', choice: 'staging' }] },
		}) });
		expect(screen.getByText('Away Decision')).toBeTruthy();
		expect(screen.getByText('answered')).toBeTruthy();
		expect(container.textContent).toContain(content);
		expect(container.textContent).not.toContain('away_decision');
	});

	it('marks a deferred Away decision as deferred', () => {
		const content = 'Deferred until you are back: run rm -rf build';
		render(SystemMessage, { message: makeMessage({
			systemSubtype: 'away_decision', content, systemData: { kind: 'deferred', action: 'run rm -rf build', content },
		}) });
		expect(screen.getByText('deferred')).toBeTruthy();
	});

	it('never shows an unknown subtype by its raw name', () => {
		const { container } = render(SystemMessage, { message: makeMessage({
			systemSubtype: 'some_new_note', systemData: { content: 'Something happened.' },
		}) });
		expect(container.textContent).toContain('Something happened.');
		expect(container.textContent).not.toContain('some_new_note');
	});
});
