/**
 * The live-turn status line says "Compacting context…" while the
 * conversation is compacted, shows a failure's reason briefly, and otherwise
 * stays the "Working" indicator, or "Thinking" while the model thinks. When the
 * word changes is MessageArea.thoughts.test.ts's.
 */
import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/svelte';
import TurnActivity, { compactionVisible, COMPACTION_FAILURE_VISIBLE_MS, type PillThought } from './TurnActivity.svelte';
import type { LiveCompaction } from '$lib/stores/session/v2/reducer';

const now = Date.now();
function compaction(over: Partial<LiveCompaction> = {}): LiveCompaction {
	return {
		phase: 'running',
		trigger: 'auto',
		requestedBy: null,
		error: null,
		at: new Date(now).toISOString(),
		...over,
	};
}

const pattern = () => screen.getByRole('status').querySelector('[data-pattern]')?.getAttribute('data-pattern') ?? null;

describe('TurnActivity', () => {
	it('gives each state its own dots, and a failure none', async () => {
		const { rerender } = render(TurnActivity, { props: { now } });
		expect(pattern()).toBe('converge');
		await rerender({ thinking: true });
		expect(pattern()).toBe('pulse');
		await rerender({ queued: true });
		expect(pattern()).toBe('idle');
		await rerender({ compaction: compaction({ phase: 'failed' }) });
		expect(pattern()).toBeNull();
	});

	it('says a held turn is queued, with no working timer (#583)', () => {
		render(TurnActivity, { props: { now, elapsedAt: () => 8000, queued: true } });
		const status = screen.getByRole('status');
		expect(status.textContent).toContain('Queued (database busy)');
		expect(status.textContent).not.toContain('Working');
		expect(status.getAttribute('aria-label')).toBe('Waiting for the database');
	});

	it('shows a live thinking estimate instead of Working (#1271)', () => {
		render(TurnActivity, { props: { now, elapsedAt: () => 65000, thinking: true, tokens: 12400 } });
		const text = screen.getByRole('status').textContent ?? '';
		expect(text).toContain('Thinking for 1m 5s');
		expect(text).toContain('12.4k tokens');
		expect(text).not.toContain('Working');
	});

	it('shows the running compaction with its reason', () => {
		render(TurnActivity, { props: { now, compaction: compaction() } });
		const status = screen.getByRole('status');
		expect(status.textContent).toContain('Compacting context… (auto)');
		expect(status.getAttribute('aria-label')).toBe('Context compaction');
	});

	it('shows a failure with its reason, for a while', () => {
		const failed = compaction({ phase: 'failed', error: 'Prompt is too long' });
		render(TurnActivity, { props: { now, compaction: failed } });
		expect(screen.getByRole('status').textContent).toContain('Compaction failed: Prompt is too long');
		expect(compactionVisible(failed, now)).toBe(true);
		expect(compactionVisible(failed, now + COMPACTION_FAILURE_VISIBLE_MS)).toBe(false);
	});
});

describe('TurnActivity while the model thinks', () => {
	const thought = (over: Partial<PillThought> = {}): PillThought =>
		({ open: false, summary: false, textId: 'thought-1', ...over });
	const thinking = { now, elapsedAt: () => 150000, thinking: true, opens: true };
	const text = () => screen.getByRole('status').textContent!.replace(/\s+/g, ' ').trim();
	const button = () => screen.queryByRole('button');

	it('changes the word on one clock, and is a button only while there is a thought to read', async () => {
		const onToggleThought = vi.fn();
		const view = render(TurnActivity, { props: { ...thinking, thinking: false, opens: false, onToggleThought } });
		expect(text()).toBe('Working for 2m 30s');
		expect(button()).toBeNull();

		await view.rerender({ thinking: true, opens: true, thought: thought() });
		expect(text()).toBe('Thinking for 2m 30s');
		expect(button()!.getAttribute('aria-expanded')).toBe('false');
		expect(button()!.hasAttribute('aria-controls')).toBe(false);
		await fireEvent.click(button()!);
		expect(onToggleThought).toHaveBeenCalledOnce();

		await view.rerender({ thought: thought({ open: true }) });
		expect(button()!.getAttribute('aria-expanded')).toBe('true');
		expect(button()!.getAttribute('aria-controls')).toBe('thought-1');
	});

	it('has nothing to press before the word has settled, nor once the thought is over while it lingers', async () => {
		const view = render(TurnActivity, { props: { ...thinking, opens: false, thought: thought() } });
		expect(button()).toBeNull();
		await view.rerender({ opens: true, thought: null });
		expect(text()).toBe('Thinking for 2m 30s');
		expect(button()).toBeNull();
	});

	it("names the provider's summary as one", () => {
		render(TurnActivity, { props: { ...thinking, thought: thought({ summary: true }) } });
		expect(button()!.getAttribute('aria-label')).toBe("Thinking: the provider's reasoning summary");
	});

	it('is not announced at every switch, but a compaction is, and has nothing to open', async () => {
		const view = render(TurnActivity, { props: { ...thinking, thought: thought() } });
		expect(screen.getByRole('status').getAttribute('aria-live')).toBe('off');
		await view.rerender({ compaction: compaction() });
		expect(screen.getByRole('status').getAttribute('aria-live')).toBe('polite');
		expect(button()).toBeNull();
	});

	it('keeps keyboard focus beside the pill when the thought ends', async () => {
		const view = render(TurnActivity, { props: { ...thinking, thought: thought() } });
		button()!.focus();
		await view.rerender({ thought: null });
		expect(button()).toBeNull();
		expect(document.activeElement).toBe(screen.getByRole('status'));
	});
});
