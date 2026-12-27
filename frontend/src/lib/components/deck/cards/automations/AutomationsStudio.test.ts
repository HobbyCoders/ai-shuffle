import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import type { Automation } from '$lib/api/automations';
import { platform } from '$lib/stores/platform.svelte';
import AutomationsStudio from './AutomationsStudio.svelte';
import AutomationDetail from './AutomationDetail.svelte';

// jsdom has no Web Animations API; mirror the existing ConnectorManager tests.
const proto = Element.prototype as unknown as { animate?: unknown };
const hadAnimate = 'animate' in proto;
beforeAll(() => {
    if (hadAnimate) return;
    proto.animate = () => {
        let done: (() => void) | null = null;
        return {
            cancel() {}, finish() {}, play() {}, pause() {}, currentTime: 0, effect: null,
            get onfinish() { return done; },
            set onfinish(fn: (() => void) | null) { done = fn; if (fn) queueMicrotask(() => { if (done === fn) fn(); }); }
        };
    };
});
afterAll(() => { if (!hadAnimate) delete proto.animate; });
beforeEach(() => {
    vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener() {}, removeEventListener() {} }));
    vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} });
});
afterEach(() => { platform.set('desktop'); cleanup(); vi.unstubAllGlobals(); });

const explanation = 'Built-in Explore was removed; review the General Purpose agent before re-enabling.';
const automation: Automation = {
    id: 'removed-search', name: 'Saved search', description: null,
    trigger_type: 'interval', trigger_config: { seconds: 300 }, triggers: null,
    prompt: 'Find it', profile_id: 'general-purpose', project_id: null,
    output_config: {}, action_steps: null, max_turns: null, timeout_seconds: null,
    max_cost_per_run: null, max_cost_per_day: null, max_cost_total: null, max_runs_per_day: null,
    total_cost_used: 0, is_enabled: false, status: 'idle', last_run_at: null,
    last_error: explanation, run_count: 0, failure_count: 0, requires_approval: false,
    model: null, provider_id: null, created_at: '', updated_at: ''
};
const handlers = {
    onOpenCreate: vi.fn(), onOpenDetail: vi.fn(), triggerTypeLabel: () => 'Interval'
};

describe('disabled automation explanation', () => {
    it('says it in the row on the desktop page', () => {
        render(AutomationsStudio, { automations: [automation], pendingApprovals: [],
            onApprove: vi.fn(), onDeny: vi.fn(), onClearError: vi.fn(), ...handlers });
        expect(screen.getByRole('button', { name: /Saved search/ }).querySelector('.note')?.textContent).toBe(`Off. ${explanation}`);
    });
    it('shows the stored error beside the disabled Studio row on the phone', () => {
        platform.set('mobile');
        render(AutomationsStudio, { automations: [automation], pendingApprovals: [],
            onApprove: vi.fn(), onDeny: vi.fn(), onClearError: vi.fn(), ...handlers });
        expect(screen.getByRole('button', { name: 'Saved search — Disabled' })).toBeTruthy();
        expect(screen.getByRole('status').textContent?.trim()).toBe(explanation);
    });
});

describe('automation detail state', () => {
    const detailProps = (over: Record<string, unknown> = {}) => ({
        automation, runs: [], runsLoading: false, expandedRunIds: new Set<string>(),
        detailStats: null, onBack: vi.fn(), onEdit: vi.fn(), onTrigger: vi.fn(), onDelete: vi.fn(),
        onToggleRunExpanded: vi.fn(), formatTime: () => 'Never', formatCost: () => '$0',
        formatDuration: () => '0s', triggerTypeLabel: () => 'Interval', ...over
    });
    const agents = (...ids: string[]) => ids.map((id) => ({ id, name: id })) as never;
    it('keeps Delete text-only in the shared danger style and preserves its handler', async () => {
        const onDelete = vi.fn();
        render(AutomationDetail, detailProps({ onDelete }));
        const button = screen.getByRole('button', { name: /^Delete$/ });
        expect(button.classList.contains('danger')).toBe(true);
        expect(button.querySelector('svg')).toBeNull();
        await fireEvent.click(button);
        expect(onDelete).toHaveBeenCalledWith(automation.id);
    });
    it('says plainly when the agent was removed, and offers to pick another', async () => {
        const onEdit = vi.fn();
        const missing = { ...automation, profile_id: 'removed-agent' };
        render(AutomationDetail, detailProps({ automation: missing, profiles: agents('general-purpose'), onEdit }));
        expect(screen.getByText('Its agent was removed. Pick another agent to enable it.')).toBeTruthy();
        await fireEvent.click(screen.getByRole('button', { name: 'Pick an agent' }));
        expect(onEdit).toHaveBeenCalledWith(missing);
    });
    it('keeps only the mixed-version retired-ID tombstone exclusion', () => {
        render(AutomationDetail, detailProps({
            automation: { ...automation, profile_id: 'builtin_assistant' }, profiles: []
        }));
        expect(screen.queryByText(/agent was removed/)).toBeNull();
        expect(screen.queryByRole('button', { name: 'Pick an agent' })).toBeNull();
    });
    it('does not claim the agent was removed when it exists or the agent list is not loaded', () => {
        const first = render(AutomationDetail, detailProps({ profiles: agents('general-purpose') }));
        expect(screen.queryByText(/agent was removed/)).toBeNull();
        first.unmount();
        render(AutomationDetail, detailProps({ automation: { ...automation, profile_id: 'removed-agent' }, profiles: null }));
        expect(screen.queryByText(/agent was removed/)).toBeNull();
    });
});
