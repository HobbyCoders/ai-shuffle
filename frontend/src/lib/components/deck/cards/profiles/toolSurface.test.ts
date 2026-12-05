/**
 * The tool picker's selection rules (rulings T2 / T6).
 *
 * Two things have to hold no matter how the UI is wired: the tri-state group
 * checkbox reports all/some/none over the rows a user may actually grant, and
 * a whole MCP server saves as `mcp__<server>__*` while a partial selection
 * saves names.
 */
import { describe, it, expect } from 'vitest';
import type { ToolSurfaceGroup } from '$lib/api/toolSurface';
import {
	claudeMissingNote,
	groupBlockedReason,
	groupPattern,
	groupSelectionState,
	matchesToolEntry,
	resolveToolMode,
	selectableTools,
	toggleGroupSelection,
	toggleToolSelection,
	toolBlockedReason,
	type SelectabilityContext
} from './toolSurface';

const OPEN: SelectabilityContext = { computerUseEnabled: true, isAdmin: true };
const LOCKED: SelectabilityContext = { computerUseEnabled: false, isAdmin: false };

const harness: ToolSurfaceGroup = {
	id: 'harness',
	label: 'Harness builtins',
	kind: 'harness',
	server: null,
	tools: [
		{ name: 'Read', description: 'Read a file.', risk: 'read' },
		{ name: 'Edit', description: 'Edit a file.', risk: 'write' },
		{ name: 'Bash', description: 'Run a command.', risk: 'exec' }
	]
};

const aiTools: ToolSurfaceGroup = {
	id: 'ai',
	label: 'AI tools',
	kind: 'ai',
	server: 'ai-tools',
	tools: [
		{ name: 'mcp__ai-tools__generateImage', description: 'Make an image.', available: true },
		{ name: 'mcp__ai-tools__generateVideo', description: 'Make a video.', available: false }
	]
};

const github: ToolSurfaceGroup = {
	id: 'mcp:github',
	label: 'github',
	kind: 'mcp',
	server: 'github',
	tools: [
		{ name: 'mcp__github__create_issue', description: 'Open an issue.', risk: 'network' },
		{ name: 'mcp__github__list_issues', description: 'List issues.', risk: 'network' },
		{ name: 'mcp__github__close_issue', description: 'Close an issue.', risk: 'network' }
	]
};

const computerUse: ToolSurfaceGroup = {
	id: 'computer_use',
	label: 'Computer use',
	kind: 'computer_use',
	server: 'computer-use',
	available: true,
	tools: [{ name: 'mcp__computer-use__screenshot', description: 'Grab the screen.' }]
};

const appConfig: ToolSurfaceGroup = {
	id: 'app_config',
	label: 'App configuration',
	kind: 'app_config',
	server: 'app-config',
	admin_only: true,
	tools: [{ name: 'mcp__app-config__create_hook', description: 'Add a hook.' }]
};

const PRIVATE_NAMES = [
	'mcp__chat-access__RequestChatAccess',
	'mcp__chat-access__ChatResources',
	'mcp__chat-access__ChatListFiles',
	'mcp__chat-access__ChatReadFile',
	'mcp__chat-access__ChatWriteFile',
	'mcp__chat-access__ChatRunCommand',
	'mcp__chat-access__ChatHttpRequest'
];

const vault: ToolSurfaceGroup = {
	id: 'vault',
	label: 'Vault',
	kind: 'vault',
	server: 'chat-access',
	available: true,
	admin_only: false,
	note: 'Machines, folders and services you approve in a private card',
	tools: PRIVATE_NAMES.map((name) => ({ name, description: `${name}.`, risk: null }))
};

describe('resolveToolMode', () => {
	it('takes the saved mode verbatim', () => {
		expect(resolveToolMode({ tool_selection_mode: 'allow', allowed_tools: [] })).toBe('allow');
		expect(resolveToolMode({ tool_selection_mode: 'none' })).toBe('none');
		expect(resolveToolMode({ tool_selection_mode: 'disallow' })).toBe('disallow');
		expect(resolveToolMode({ tool_selection_mode: 'all', disallowed_tools: ['Bash'] })).toBe('all');
	});

	it('falls back to the legacy reading for rows saved before the mode existed', () => {
		expect(resolveToolMode({ allowed_tools: [] })).toBe('none');
		expect(resolveToolMode({ allowed_tools: ['Read'] })).toBe('allow');
		expect(resolveToolMode({ disallowed_tools: ['Bash'] })).toBe('disallow');
		expect(resolveToolMode({})).toBe('all');
		expect(resolveToolMode(null)).toBe('all');
	});

	it('ignores a mode value that is not one of the four', () => {
		expect(resolveToolMode({ tool_selection_mode: 'whatever', allowed_tools: ['Read'] })).toBe('allow');
	});
});

describe('availability', () => {
	it('greys the computer-use group until the profile switch is on', () => {
		expect(groupBlockedReason(computerUse, LOCKED)).toMatch(/enable computer use in settings/i);
		expect(groupBlockedReason(computerUse, OPEN)).toBeNull();
	});
});

describe('tri-state group checkbox', () => {
	it('is none when nothing in the group is picked', () => {
		expect(groupSelectionState(harness, [], OPEN)).toBe('none');
		expect(groupSelectionState(harness, ['mcp__github__list_issues'], OPEN)).toBe('none');
	});

	it('is some when part of the group is picked', () => {
		expect(groupSelectionState(harness, ['Read'], OPEN)).toBe('some');
		expect(groupSelectionState(harness, ['Read', 'Bash'], OPEN)).toBe('some');
	});

	it('is all when every row is picked', () => {
		expect(groupSelectionState(harness, ['Read', 'Edit', 'Bash'], OPEN)).toBe('all');
	});

	it('reads the server pattern as the whole group', () => {
		expect(groupSelectionState(github, ['mcp__github__*'], OPEN)).toBe('all');
	});

	it('ignores unselectable rows when deciding all-ness', () => {
		// generateVideo has no key, so picking generateImage IS the whole group.
		expect(groupSelectionState(aiTools, ['mcp__ai-tools__generateImage'], OPEN)).toBe('all');
	});
});

describe('pattern vs names on save', () => {
	it('saves the pattern when a whole MCP server is selected', () => {
		expect(toggleGroupSelection([], github, OPEN)).toEqual(['mcp__github__*']);
	});

	it('saves names when a whole non-MCP group is selected', () => {
		expect(toggleGroupSelection([], harness, OPEN)).toEqual(['Read', 'Edit', 'Bash']);
	});

	it('never writes an unavailable tool into the list', () => {
		expect(toggleGroupSelection([], aiTools, OPEN)).toEqual(['mcp__ai-tools__generateImage']);
		expect(toggleGroupSelection([], computerUse, LOCKED)).toEqual([]);
		expect(toggleGroupSelection([], appConfig, LOCKED)).toEqual([]);
		expect(toggleToolSelection([], computerUse, 'mcp__computer-use__screenshot', LOCKED)).toEqual([]);
	});

	it('clears both shapes when a selected group is toggled off', () => {
		expect(toggleGroupSelection(['mcp__github__*', 'Read'], github, OPEN)).toEqual(['Read']);
		expect(
			toggleGroupSelection(
				['mcp__github__create_issue', 'mcp__github__list_issues', 'mcp__github__close_issue'],
				github,
				OPEN
			)
		).toEqual([]);
	});

	it('expands the pattern to names when one tool is unchecked', () => {
		const next = toggleToolSelection(['mcp__github__*'], github, 'mcp__github__close_issue', OPEN);
		expect(next).toEqual(['mcp__github__create_issue', 'mcp__github__list_issues']);
		expect(next).not.toContain('mcp__github__*');
	});

	it('collapses names back to the pattern once the group is whole again', () => {
		const partial = ['mcp__github__create_issue', 'mcp__github__list_issues'];
		expect(toggleToolSelection(partial, github, 'mcp__github__close_issue', OPEN)).toEqual([
			'mcp__github__*'
		]);
	});

	it('leaves other groups alone while one is edited', () => {
		const next = toggleToolSelection(['Read', 'mcp__github__*'], github, 'mcp__github__list_issues', OPEN);
		expect(next).toContain('Read');
		expect(next).toEqual(['Read', 'mcp__github__create_issue', 'mcp__github__close_issue']);
	});
});

describe('entry matching', () => {
	it('matches exact names and `*` patterns only', () => {
		expect(matchesToolEntry('Read', 'Read')).toBe(true);
		expect(matchesToolEntry('Read', 'ReadFile')).toBe(false);
		expect(matchesToolEntry('mcp__github__*', 'mcp__github__list_issues')).toBe(true);
		expect(matchesToolEntry('mcp__github__*', 'mcp__gitlab__list_issues')).toBe(false);
		expect(matchesToolEntry('*', 'anything')).toBe(true);
	});
});

describe('Vault group', () => {
	const surface = { groups: [github, aiTools, vault, harness], discovered_at: '', errors: [] };

	it('saves the exact vault names, never a server pattern', () => {
		expect(groupPattern(vault)).toBeNull();
		expect(groupBlockedReason(vault, LOCKED)).toBeNull();
		const all = toggleGroupSelection(['Read'], vault, OPEN);
		expect(all).toEqual(['Read', ...PRIVATE_NAMES]);
		expect(groupSelectionState(vault, all, OPEN)).toBe('all');
		const one = toggleToolSelection(['Read'], vault, 'mcp__chat-access__RequestChatAccess', OPEN);
		expect(one).toEqual(['Read', 'mcp__chat-access__RequestChatAccess']);
		expect(groupSelectionState(vault, one, OPEN)).toBe('some');
		expect(toggleGroupSelection(all, vault, OPEN)).toEqual(['Read']);
	});
});

describe('claudeMissingNote', () => {
	it('tags only the harness tools a Claude session does not get, and keeps them selectable', () => {
		const ledger = { name: 'Ledger', description: 'Pinned state.', delegated: false, delegated_note: 'Not on the CLI.' };
		expect(claudeMissingNote(ledger)).toBe('Not on the CLI.');
		expect(claudeMissingNote({ ...ledger, delegated_note: ' ' })).toBe('Claude-model sessions do not get this tool.');
		expect(claudeMissingNote({ name: 'Swarm', description: 'Workflows.' })).toBeNull();
		expect(claudeMissingNote({ name: 'Task', description: 'Delegate.', delegated: true })).toBeNull();
		const group: ToolSurfaceGroup = { id: 'harness', label: 'Harness', kind: 'harness', tools: [ledger] };
		expect(toolBlockedReason(group, ledger, OPEN)).toBeNull();
		expect(selectableTools(group, OPEN)).toEqual([ledger]);
	});
});
