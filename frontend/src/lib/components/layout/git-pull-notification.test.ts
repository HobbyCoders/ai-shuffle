import { describe, expect, it } from 'vitest';
import { pullConflicts, pullNotification, resolveWithAgentReason } from './git-pull-notification';

describe('MainPanel Pull notifications', () => {
    it('shows a warning when integration succeeded but restoring stashed changes failed', () => {
        const message = 'Pull from other/main succeeded but failed to restore stashed changes: conflict';
        expect(pullNotification({ success: true, warning: true, message })).toEqual({ message, severity: 'warning' });
        // Severity is driven by the structured flag, not by wording.
        expect(pullNotification({ success: true, warning: true, message: 'Recovery required' }).severity).toBe('warning');
    });
});

describe('a pull stopped on conflicts', () => {
    it('lists the conflicting files only when the pull stopped on them', () => {
        expect(pullConflicts({ success: false, conflicts: ['README.md', 'a/b.csproj'], has_conflicts: true })).toEqual(['README.md', 'a/b.csproj']);
        // Either flag is enough: an older worker may send only one of them.
        expect(pullConflicts({ success: false, conflicts: ['README.md'], has_conflicts: false })).toEqual(['README.md']);
        expect(pullConflicts({ success: false, conflicts: [], has_conflicts: true })).toEqual([]);
        expect(pullConflicts({ success: false, conflicts: [], has_conflicts: false })).toBeNull();
        expect(pullConflicts({ success: true, conflicts: ['README.md'], has_conflicts: true })).toBeNull();
    });

    it('offers "Resolve with agent" only in the idle main chat the sync ran in', () => {
        const base = { panelSessionId: 's1', liveSessionId: 's1', isSubagent: false, streaming: false };
        expect(resolveWithAgentReason(base)).toBeNull();
        expect(resolveWithAgentReason({ ...base, streaming: true })).toMatch(/current reply finishes/);
        expect(resolveWithAgentReason({ ...base, liveSessionId: 's2' })).toMatch(/Open the chat this sync ran in/);
        expect(resolveWithAgentReason({ ...base, panelSessionId: null, liveSessionId: null })).toMatch(/Open a chat/);
        expect(resolveWithAgentReason({ ...base, isSubagent: true })).toMatch(/helper agent/);
    });
});
