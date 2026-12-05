import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { afterEach, describe, expect, it, vi } from 'vitest';
import SettingRowHarness from '$lib/test-stubs/SettingRowHarness.svelte';

afterEach(cleanup);

describe('SettingRow', () => {
	it('marks a changed value and resets it', async () => {
		const onReset = vi.fn();
		const { container } = render(SettingRowHarness, { id: 'general.timezone', value: 'UTC', onReset });
		const row = container.querySelector('[data-setting-anchor="general.timezone"]')!;
		expect(row.classList.contains('mod')).toBe(true);
		expect(row.getAttribute('title')).toBe('Changed from default');
		await fireEvent.click(screen.getByRole('button', { name: 'Reset Time zone to default' }));
		expect(onReset).toHaveBeenCalledOnce();
	});

	it('compares structured values and honours an explicit default', () => {
		const { container } = render(SettingRowHarness, {
			label: 'Agents',
			value: ['a', 'b'],
			defaultValue: ['a', 'b'],
			onReset: () => {}
		});
		expect(container.querySelector('.st-row')?.classList.contains('mod')).toBe(false);
	});

	it('hides reset and disables the expansion when read-only', () => {
		const { container } = render(SettingRowHarness, {
			id: 'general.timezone',
			value: 'UTC',
			onReset: () => {},
			readOnly: true,
			expandedText: 'Editor'
		});
		expect(screen.queryByRole('button', { name: /reset/i })).toBeNull();
		expect(container.querySelector('fieldset')?.disabled).toBe(true);
		expect(screen.getByText('Editor')).toBeTruthy();
	});
});
