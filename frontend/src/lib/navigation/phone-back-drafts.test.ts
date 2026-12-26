/**
 * Android Back never loses what was typed in a dialog: the next open still has
 * it, or Back asks first. Cancel and the X discard it, as they always did.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { tick } from 'svelte';
import { fromStore, writable } from 'svelte/store';

/** What Back does to each dialog, by the marker of its Back step. */
const back = vi.hoisted(() => new Map<string, () => void>());
vi.mock('$lib/navigation/close-on-back.svelte', () => ({
	closeOnBack: vi.fn(),
	closeOnPhoneBack: (marker: string, _open: () => boolean, close: () => void) => void back.set(marker, close)
}));
vi.mock('$lib/api/client', () => ({ api: {}, generateProfile: vi.fn(), generateSubagent: vi.fn(), continueGeneration: vi.fn() }));
vi.mock('$lib/constants/model-picker', () => ({ buildModelPickerCatalog: () => ({ groups: [], options: [] }) }));
vi.mock('$lib/stores/app-data.svelte', async () => ({ projects: (await import('svelte/store')).writable([]) }));

import { generateProfile } from '$lib/api/client';
import AIGenerateDialog from '$lib/components/deck/cards/AIGenerateDialog.svelte';
import NewAgentDialog from '$lib/components/deck/cards/profiles/NewAgentDialog.svelte';
import McpServerForm from '$lib/components/mcp/McpServerForm.svelte';
import { broadcastDialog, closeBroadcastDialog, keepBroadcastDraft, openBroadcastDialog } from '$lib/stores/broadcast-dialog.svelte';

beforeEach(() => back.clear());
afterEach(() => {
	cleanup();
	document.body.innerHTML = '';
});

describe('Back and typed work', () => {
	it('keeps it in Message all active chats, but not after Cancel', () => {
		openBroadcastDialog();
		broadcastDialog.draft.message = 'Please pause';
		broadcastDialog.draft.picked = { a: false };
		keepBroadcastDraft();
		closeBroadcastDialog();
		openBroadcastDialog();
		expect([broadcastDialog.draft.message, broadcastDialog.draft.picked]).toEqual(['Please pause', { a: false }]);
		closeBroadcastDialog();
		openBroadcastDialog();
		expect(broadcastDialog.draft.message).toBe('');
		closeBroadcastDialog();
	});

	it('returns from the questions to the agent description, then asks before discarding it', async () => {
		vi.mocked(generateProfile).mockResolvedValue({ status: 'needs_clarification', questions: [{ id: 'q', question: 'Which language?', options: [] }] } as never);
		const props = { type: 'profile' as const, isOpen: true, onClose: vi.fn(), onGenerated: vi.fn() };
		const view = render(AIGenerateDialog, { props });
		const field = () => screen.getByLabelText('Describe what you want') as HTMLTextAreaElement;
		await fireEvent.input(field(), { target: { value: 'A release helper' } });
		await fireEvent.click(screen.getByRole('button', { name: 'Generate' }));
		await screen.findByText('Which language?');
		back.get('aiGenerate')!();
		await tick();
		expect(props.onClose).not.toHaveBeenCalled();
		expect(field().value).toBe('A release helper');
		back.get('aiGenerate')!();
		await tick();
		await fireEvent.click(screen.getAllByRole('button', { name: 'Keep editing' })[1]);
		expect(props.onClose).not.toHaveBeenCalled();
		expect(field().value).toBe('A release helper');
		back.get('aiGenerate')!();
		await tick();
		await fireEvent.click(screen.getByRole('button', { name: 'Discard' }));
		expect(props.onClose).toHaveBeenCalledOnce();
		await view.rerender({ ...props, isOpen: false });
		expect(screen.queryByRole('dialog')).toBeNull();
	});

	it('keeps it in New agent', async () => {
		const props = { open: true, builtins: [], onClose: vi.fn(), onBlank: vi.fn(), onFromBuiltin: vi.fn(), onDescribe: vi.fn(), onImport: vi.fn() };
		const view = render(NewAgentDialog, { props });
		await fireEvent.click(screen.getByRole('radio', { name: /Describe it/ }));
		await fireEvent.input(screen.getByRole('textbox'), { target: { value: 'Reviews docs' } });
		back.get('newAgent')!();
		await view.rerender({ ...props, open: false });
		await view.rerender({ ...props, open: true });
		expect((screen.getByRole('textbox') as HTMLTextAreaElement).value).toBe('Reviews docs');
	});

	it('asks before discarding an edited MCP server form, and closes an untouched one', async () => {
		const props = { show: true, server: null, scope: 'local' as const, onSave: vi.fn(), onClose: vi.fn() };
		const view = render(McpServerForm, { props });
		const name = () => screen.getAllByRole('textbox')[0] as HTMLInputElement;
		back.get('mcpServer')!();
		expect(props.onClose).toHaveBeenCalledOnce();
		await fireEvent.input(name(), { target: { value: 'files' } });
		back.get('mcpServer')!();
		await tick();
		expect(props.onClose).toHaveBeenCalledOnce();
		await fireEvent.click(screen.getAllByRole('button', { name: 'Keep editing' })[1]);
		expect(name().value).toBe('files');
		back.get('mcpServer')!();
		await tick();
		await fireEvent.click(screen.getByRole('button', { name: 'Discard' }));
		expect(props.onClose).toHaveBeenCalledTimes(2);
		// The next server opened gets its own fields.
		await view.rerender({ ...props, show: false });
		await view.rerender({ ...props, show: true, server: { name: 'other', type: 'stdio', scope: 'project' } as never });
		expect(name().value).toBe('other');
	});

	it('asks while the server list is loading too, and a finished save takes the question with it', async () => {
		const onClose = vi.fn();
		// Each prop on its own signal, as ProjectMcpTab passes them: `rerender`
		// replaces them all at once, which refills the form.
		const show = writable(true);
		const loading = writable(false);
		const shown = fromStore(show);
		const busy = fromStore(loading);
		render(McpServerForm, { props: {
			server: null, scope: 'local', onSave: vi.fn(), onClose,
			get show() { return shown.current; },
			get loading() { return busy.current; }
		} });
		const name = () => screen.getAllByRole('textbox')[0] as HTMLInputElement;
		await fireEvent.input(name(), { target: { value: 'files' } });
		loading.set(true);
		await tick();
		back.get('mcpServer')!();
		await tick();
		expect(onClose).not.toHaveBeenCalled();
		expect(screen.getByRole('button', { name: 'Discard' })).toBeTruthy();
		loading.set(false);
		await tick();
		expect(name().value).toBe('files');
		// Saved behind the question: the next open does not start with it.
		show.set(false);
		await tick();
		show.set(true);
		await tick();
		expect(screen.queryByRole('button', { name: 'Discard' })).toBeNull();
	});
});
