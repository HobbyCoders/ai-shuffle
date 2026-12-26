/** Customize tabs says what a check does: only the first few checked places get a tab. */
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { FileText, FolderGit2 } from 'lucide-svelte';
import { sidebarWorkspace } from '$lib/stores/sidebar-prefs.svelte';
import WorkspaceCustomize from './WorkspaceCustomize.svelte';
import type { WorkspaceNavItem } from './workspace-items';

const item = (id: string, label: string) => ({ id, label, icon: label === 'Files' ? FileText : FolderGit2, on: false }) as unknown as WorkspaceNavItem;
const items = [item('project', 'Projects'), item('file-browser', 'Files'), item('notes', 'Notes'), item('automations', 'Automations')];
const boxes = () => screen.getAllByRole('checkbox').map((box) => [box.getAttribute('aria-label'), box.getAttribute('aria-checked')]);
const places = () => [...document.querySelectorAll('[data-cid] .lock')].map((el) => el.textContent);

function page(phone: boolean) {
	return render(WorkspaceCustomize, { props: { items, phone, tabSeats: phone ? 2 : 0, onClose: vi.fn() } });
}

beforeEach(() => {
	sidebarWorkspace.arrange(items.map((entry) => entry.id));
	for (const { id } of items) sidebarWorkspace.toggle(id);
});
afterEach(cleanup);

/** Leave exactly these places checked. */
async function check(...labels: string[]) {
	for (const [i, box] of screen.getAllByRole('checkbox').entries()) {
		if ((box.getAttribute('aria-checked') === 'true') !== labels.includes(items[i].label)) await fireEvent.click(box);
	}
}

describe('Customize tabs', () => {
	it('promises a tab only while there is a seat, and marks every row Tab or More', async () => {
		page(true);
		await check('Projects', 'Files', 'Notes');
		expect(boxes()).toEqual([
			['Move Projects to More', 'true'],
			['Move Files to More', 'true'],
			['Keep Notes under More and take it off the web sidebar', 'true'],
			['Keep Automations under More and show it on the web sidebar', 'false']
		]);
		expect(places()).toEqual(['Tab', 'Tab', 'More', 'More']);
		await check('Projects');
		expect(boxes()[3]).toEqual(['Show Automations in the tabs', 'false']);
	});

	it('gives an unchecked place above the seats its tab back, without moving a row', async () => {
		page(true);
		await check('Files', 'Notes');
		expect(boxes()[0]).toEqual(['Show Projects in the tabs', 'false']);
		await check('Projects', 'Files', 'Notes');
		expect(places()).toEqual(['Tab', 'Tab', 'More', 'More']);
		expect([...document.querySelectorAll('[data-cid]')].map((el) => (el as HTMLElement).dataset.cid)).toEqual(items.map((entry) => entry.id));
	});

	it('says the web sidebar is shared, and leaves the web dialog as it was', async () => {
		page(true);
		expect(screen.getByText(/Changes to places and order also apply to the web sidebar\./)).toBeTruthy();
		cleanup();
		page(false);
		await check('Projects');
		expect(screen.getByText('Checked items sit on the rail. The rest wait under More. Drag a handle to reorder.')).toBeTruthy();
		expect(boxes().slice(0, 2)).toEqual([['Move Projects to More', 'true'], ['Show Files on the rail', 'false']]);
		expect(places()).toEqual([]);
	});
});
