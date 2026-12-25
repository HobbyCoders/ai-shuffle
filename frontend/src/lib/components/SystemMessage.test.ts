/**
 * Behavior tests for SystemMessage's background-task rows (task_updated /
 * task_notification). These subtypes render a collapsed header matching the
 * tool-card convention: three-way status icon -> bot icon -> "Task" label ->
 * status chip -> description summary.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/svelte';
import SystemMessage from './SystemMessage.svelte';
import type { ChatMessage } from '$lib/stores/types';
import { formatClock } from '$lib/utils/provider-failure';
import { platform } from '$lib/stores/platform.svelte';

// The Retry button on a spent retry card posts to the resume route with the
// session the chat is currently on.
const resumeSession = vi.hoisted(() => vi.fn());
const notifyError = vi.hoisted(() => vi.fn());
const session = vi.hoisted(() => ({ value: { sessionId: 'sess-active' } as Record<string, unknown> }));

vi.mock('$lib/api/sessions', () => ({ resumeSession }));
vi.mock('$lib/stores/notifications', () => ({ notify: { error: notifyError } }));
vi.mock('$lib/stores/active-session', () => ({
	activeSession: {
		subscribe: (run: (v: Record<string, unknown>) => void) => {
			run(session.value);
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

it('labels peer receipts as automatically delivered, without an Interrupt action', () => {
	render(SystemMessage, { message: makeMessage({ systemSubtype: 'agent_message', systemData: {
		sender: 'child', content: 'The regression test passes.', delivery: 'delivered',
	} }) });
	expect(screen.getByText('Agent message')).toBeTruthy();
	expect(screen.getByText('Delivered automatically')).toBeTruthy();
	expect(screen.queryByRole('button', { name: /interrupt/i })).toBeNull();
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
		expect(container.querySelector('[data-work-state="active"]')).not.toBeNull();
	});

	// A task somebody stopped on purpose — the user's Stop, or an agent's own
	// TaskStop of a service it no longer needs — is neither a failure nor a
	// success. It used to render the green tick (or, as `killed`, the red cross),
	// so a deliberate stop of a healthy dev server read as a crash.
	it.each(['cancelled', 'stopped'])('renders the stopped mark for a %s task', (status) => {
		const { container } = render(SystemMessage, {
			props: {
				message: makeMessage({
					systemSubtype: 'task_updated',
					systemData: { task_id: 'stop0001', patch: { status, description: 'npm run dev' } }
				})
			}
		});

		expect(container.querySelector('[data-work-state="cancelled"]')).not.toBeNull();
		expect(container.querySelector('[data-work-state="failed"]')).toBeNull();
		expect(container.querySelector('[data-work-state="done"]')).toBeNull();
		expect(container.querySelector('[data-work-state="active"]')).toBeNull();
	});
});

describe('SystemMessage — provider_retry', () => {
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
		expect(container.querySelector('[data-work-state="active"]')).not.toBeNull();
		expect(container.querySelector('[data-testid="provider-retry-button"]')).toBeNull();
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
		expect(container.querySelector('[data-work-state="active"]')).toBeNull();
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
		expect(container.querySelector('[data-work-state="active"]')).toBeNull();
		expect(container.querySelector('[data-work-state="failed"]')).not.toBeNull();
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
		expect(container.querySelector('[data-work-state="active"]')).not.toBeNull();
	});

	it('drops the button once the session actually recovers', () => {
		const { container } = render(SystemMessage, {
			props: { message: exhausted({ recovered: true }) }
		});

		expect(screen.getByText('Retry failed')).toBeTruthy();
		expect(container.textContent).toContain('· recovered');
		expect(container.querySelector('[data-work-state="done"]')).not.toBeNull();
		expect(container.querySelector('[data-testid="provider-retry-button"]')).toBeNull();
	});

	it('holds Retry back on the phone while a prompt waits under the transcript, never on the web', () => {
		session.value = { sessionId: 'sess-active', pendingQuestions: [{ request_id: 'q1' }] };
		try {
			const web = render(SystemMessage, { props: { message: exhausted() } });
			expect(screen.queryByTestId('provider-retry-button')).not.toBeNull();
			web.unmount();
			platform.set('mobile');
			const phone = render(SystemMessage, { props: { message: exhausted() } });
			expect(screen.queryByTestId('provider-retry-button')).toBeNull();
			phone.unmount();
			session.value = { sessionId: 'sess-active', pendingQuestions: [] };
			render(SystemMessage, { props: { message: exhausted() } });
			expect(screen.queryByTestId('provider-retry-button')).not.toBeNull();
		} finally {
			platform.set('desktop');
			session.value = { sessionId: 'sess-active' };
		}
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
});

describe('SystemMessage — agent compaction', () => {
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

	it('shows a settled chat as one plain line on the phone, and keeps the card on the web', () => {
		const settled = () => ({ message: makeMessage({
			systemSubtype: 'session_settled', content: 'Session settled; pending prompts dismissed.', systemData: {},
		}) });
		const web = render(SystemMessage, settled());
		expect(screen.queryByText('Chat settled')).toBeNull();
		expect(web.container.querySelector('.compact-summary')).toBeNull();
		web.unmount();
		platform.set('mobile');
		try {
			const { container } = render(SystemMessage, settled());
			expect(screen.getByText('Chat settled')).toBeTruthy();
			expect(container.textContent).not.toContain('{}');
			expect(container.textContent).not.toMatch(/session/i);
		} finally {
			platform.set('desktop');
		}
	});

	it('never shows an unknown subtype by its raw name', () => {
		const { container } = render(SystemMessage, { message: makeMessage({
			systemSubtype: 'some_new_note', systemData: { content: 'Something happened.' },
		}) });
		expect(container.textContent).toContain('Something happened.');
		expect(container.textContent).not.toContain('some_new_note');
	});
});
