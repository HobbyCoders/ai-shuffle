import { cleanup, render, waitFor } from '@testing-library/svelte';
import { afterEach, describe, expect, it, vi } from 'vitest';
import HtmlArtifactPanel from './HtmlArtifactPanel.svelte';
import { loadHtmlPreview } from '$lib/utils/htmlPreview';

vi.mock('$lib/utils/htmlPreview', async (original) => ({
	...(await original<typeof import('$lib/utils/htmlPreview')>()),
	loadHtmlPreview: vi.fn()
}));
vi.stubGlobal('URL', class extends URL {
	static createObjectURL = vi.fn(() => 'blob:panel-download');
	static revokeObjectURL = vi.fn();
});
afterEach(() => { cleanup(); vi.clearAllMocks(); });

const href = '/api/files/by-path?path=%2Fwork%2Fpanel.html';

describe('HTML artifact side panel', () => {
	it('shows the page full height in the panel viewer, scrollable', async () => {
		vi.mocked(loadHtmlPreview).mockResolvedValue('<h1>Panel</h1>');
		const view = render(HtmlArtifactPanel, { href, filename: 'panel.html', sessionId: 'panel-chat' });
		await waitFor(() => expect(view.container.querySelector('iframe')).not.toBeNull());
		const frame = view.container.querySelector('iframe')!;
		expect(frame.getAttribute('sandbox')).toBe('allow-scripts');
		const doc = new DOMParser().parseFromString(frame.srcdoc, 'text/html');
		expect(doc.getElementById('ais-host-mode')?.textContent).toBe(''); // not the inline no-scroll mode
		expect(view.getByRole('region', { name: 'HTML artifact: panel.html' })).toBeTruthy();
		expect(vi.mocked(loadHtmlPreview)).toHaveBeenCalledWith(href, expect.any(AbortSignal), 'panel-chat');
	});
});
