/**
 * The live-turn status line says "Compacting context…" while the
 * conversation is compacted, shows a failure's reason briefly, and otherwise
 * stays the plain "Working" indicator.
 */
import { describe, expect, it } from 'vitest';
import { render, screen } from '@testing-library/svelte';
import TurnActivity from './TurnActivity.svelte';
import type { LiveCompaction } from '$lib/stores/session/v2/reducer';

function compaction(over: Partial<LiveCompaction> = {}): LiveCompaction {
	return {
		phase: 'running',
		trigger: 'auto',
		requestedBy: null,
		error: null,
		at: new Date().toISOString(),
		...over,
	};
}

const pattern = () => screen.getByRole('status').querySelector('[data-pattern]')?.getAttribute('data-pattern') ?? null;

describe('TurnActivity', () => {
	it('gives each state its own dots, and a failure none', async () => {
		const view = render(TurnActivity, { props: {} });
		expect(pattern()).toBe('converge');
		await view.rerender({ thinking: { tokens: 10, at: Date.now() } });
		expect(pattern()).toBe('pulse');
		await view.rerender({ queued: true });
		expect(pattern()).toBe('idle');
		await view.rerender({ compaction: compaction({ phase: 'failed' }) });
		expect(pattern()).toBeNull();
	});

	it('says a held turn is queued, with no working timer (#583)', () => {
		render(TurnActivity, { props: { startedAt: new Date(Date.now() - 8000).toISOString(), queued: true } });
		const status = screen.getByRole('status');
		expect(status.textContent).toContain('Queued (database busy)');
		expect(status.textContent).not.toContain('Working');
		expect(status.getAttribute('aria-label')).toBe('Waiting for the database');
	});

	it('shows a live thinking estimate instead of Working (#1271)', () => {
		const startedAt = new Date(Date.now() - 65000).toISOString();
		render(TurnActivity, { props: { startedAt, thinking: { tokens: 12400, at: Date.now() } } });
		const text = screen.getByRole('status').textContent ?? '';
		expect(text).toContain('Thinking for');
		expect(text).toContain('12.4k tokens');
		expect(text).not.toContain('Working');
	});

	it('shows the running compaction with its reason', () => {
		render(TurnActivity, { props: { compaction: compaction() } });
		const status = screen.getByRole('status');
		expect(status.textContent).toContain('Compacting context… (auto)');
		expect(status.getAttribute('aria-label')).toBe('Context compaction');
	});

	it('shows a failure with its reason', () => {
		render(TurnActivity, {
			props: { compaction: compaction({ phase: 'failed', error: 'Prompt is too long' }) },
		});
		expect(screen.getByRole('status').textContent).toContain(
			'Compaction failed: Prompt is too long'
		);
	});

	it('shows a compaction even when the working indicator is off', () => {
		render(TurnActivity, { props: { compaction: compaction(), working: false } });
		expect(screen.getByRole('status').textContent).toContain('Compacting context…');
	});
});
