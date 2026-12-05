/** Settings hits in Spotlight: built from the Settings page's own index. */
import { describe, expect, it, vi } from 'vitest';
vi.mock('$lib/api/client', () => ({ api: { get: vi.fn() } }));
vi.mock('$lib/api/sessions', () => ({ searchSessionsPaginated: vi.fn() }));
import { settingsResults } from './search';
import { buildIndex, query } from '$lib/settings/search';

describe('settingsResults', () => {
	it('maps a hit to a row that opens its exact setting', () => {
		const open = vi.fn();
		const rows = settingsResults('time zone', buildIndex({ desktopApp: false }), query, open);
		const row = rows.find((r) => r.label === 'Time zone');
		expect(row).toMatchObject({ label: 'Time zone', description: 'General, Region' });
		expect(row?.id).toBe('setting:Time zone\u0000General, Region');
		row?.action?.();
		expect(open).toHaveBeenCalledWith({ category: 'general', anchor: 'general.timezone' });
	});

	it('keeps the index platform filter: desktop-app rows only in the desktop app', () => {
		const web = settingsResults('agents run as you', buildIndex({ desktopApp: false }), query, vi.fn());
		const app = settingsResults('agents run as you', buildIndex({ desktopApp: true }), query, vi.fn());
		expect(web.map((r) => r.label)).not.toContain('Agents run as you');
		expect(app.map((r) => r.label)).toContain('Agents run as you');
	});
});
