/** Rendered export controls: private backup and opt-in sharing stay independent. */
import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { render, screen, fireEvent, cleanup, waitFor } from '@testing-library/svelte';
import ChatExportActions from './ChatExportActions.svelte';
import { exportSession } from '$lib/api/sessions';
import { notify } from '$lib/stores/notifications';
vi.mock('$lib/api/sessions', () => ({ exportSession: vi.fn() }));
vi.mock('$lib/stores/notifications', () => ({ notify: vi.fn() }));
// The desktop dropdown's rows are menu items; the phone sheet's are plain buttons.
let role: 'menuitem' | 'button' = 'button';
const backup = () => screen.getByRole(role, { name: 'Download private backup (.jsonl)' });
const sharing = () => screen.getByRole(role, { name: 'Export for sharing (.md)' });
beforeEach(() => vi.resetAllMocks());
afterEach(cleanup);

for (const menu of [true, false]) {
	const sheet = !menu;
	describe(menu ? 'desktop dropdown rows' : 'phone sheet rows', () => {
		beforeEach(() => { role = menu ? 'menuitem' : 'button'; });
		it('keeps the existing raw JSONL request unchanged', async () => {
			render(ChatExportActions, { sessionId: 'synthetic-session', menu, sheet });
			await fireEvent.click(backup());
			expect(exportSession).toHaveBeenCalledExactlyOnceWith('synthetic-session', 'jsonl');
		});
		it('requests only opt-in sharing Markdown and reminds the owner to review', async () => {
			render(ChatExportActions, { sessionId: 'synthetic-session', menu, sheet });
			await fireEvent.click(sharing());
			expect(exportSession).toHaveBeenCalledExactlyOnceWith('synthetic-session', 'markdown', { shareSafe: true });
			expect(notify).toHaveBeenCalledWith(expect.stringMatching(/review content before sharing/), { severity: 'success' });
		});
		it('reports a sharing failure and never downloads a raw backup instead', async () => {
			vi.mocked(exportSession).mockRejectedValue(new Error('synthetic failure'));
			render(ChatExportActions, { sessionId: 'synthetic-session', menu, sheet });
			await fireEvent.click(sharing());
			expect(exportSession).toHaveBeenCalledTimes(1);
			expect(notify).toHaveBeenCalledWith(expect.stringMatching(/Private backup was not downloaded/), { severity: 'error' });
			expect((sharing() as HTMLButtonElement).disabled).toBe(false);
		});
	});
}

it('keeps a running export blocked when the menu closes and reopens', async () => {
	role = 'menuitem';
	let finish!: () => void;
	vi.mocked(exportSession).mockReturnValue(new Promise<void>((resolve) => { finish = resolve; }));
	const first = render(ChatExportActions, { sessionId: 'synthetic-session', menu: true });
	await fireEvent.click(sharing());
	first.unmount();

	// Reopened while the first request is still running: no duplicate download.
	render(ChatExportActions, { sessionId: 'synthetic-session', menu: true });
	expect((sharing() as HTMLButtonElement).disabled).toBe(true);
	expect(sharing().getAttribute('aria-busy')).toBe('true');
	await fireEvent.click(sharing());
	expect(exportSession).toHaveBeenCalledTimes(1);
	cleanup();

	// Another chat is not blocked by it.
	render(ChatExportActions, { sessionId: 'other-synthetic-session', menu: true });
	expect((sharing() as HTMLButtonElement).disabled).toBe(false);
	cleanup();

	render(ChatExportActions, { sessionId: 'synthetic-session', menu: true });
	finish();
	await waitFor(() => expect((sharing() as HTMLButtonElement).disabled).toBe(false));
});
