/** The phone app's Notifications sheet: whole messages, their actions, Dismiss and Clear. */
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/svelte';

vi.mock('$lib/api/client', () => ({
	api: { get: vi.fn(async () => []), post: vi.fn(async () => ({})), delete: vi.fn(async () => ({})) },
	getErrorMessage: (e: Error) => e.message,
	isApiError: () => false
}));

const { default: NotificationCenter } = await import('./NotificationCenter.svelte');
const { notify } = await import('$lib/stores/notifications');
const { platform } = await import('$lib/stores/platform.svelte');

beforeEach(() => {
	notify.clearAll();
	platform.set('mobile');
});
afterEach(() => {
	cleanup();
	platform.set('desktop');
});

const sheet = () => screen.queryByRole('dialog', { name: 'Notifications' });
const open = () => fireEvent.click(screen.getByRole('button', { name: /^Notifications/ }));

it('opens as a sheet, and an action closes it before it runs', async () => {
	const onClick = vi.fn();
	notify.error('The worker could not be reached', { action: { label: 'Fix with AI', onClick } });
	render(NotificationCenter);
	await open();
	expect(within(sheet()!).getByText('The worker could not be reached')).toBeTruthy();
	await fireEvent.click(within(sheet()!).getByRole('button', { name: 'Fix with AI' }));
	expect(onClick).toHaveBeenCalledOnce();
	await vi.waitFor(() => expect(sheet()).toBeNull());
});

it('dismisses one and clears the rest', async () => {
	notify.error('First');
	notify.error('Second');
	render(NotificationCenter);
	await open();
	await fireEvent.click(within(sheet()!).getAllByRole('button', { name: 'Dismiss notification' })[0]);
	await vi.waitFor(() => expect(within(sheet()!).getAllByRole('button', { name: 'Dismiss notification' })).toHaveLength(1));
	await fireEvent.click(within(sheet()!).getByRole('button', { name: 'More' }));
	await fireEvent.click(within(sheet()!).getByRole('button', { name: 'Clear all' }));
	expect(within(sheet()!).getByText('All caught up')).toBeTruthy();
});
