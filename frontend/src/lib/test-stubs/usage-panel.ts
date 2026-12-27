/** Finds its way through the usage panel: the desktop popover, or one mounted in a phone sheet. */
import { fireEvent } from '@testing-library/svelte';
import { tick } from 'svelte';

export const text = (el: Element | null | undefined) => (el?.textContent ?? '').replace(/\s+/g, ' ').trim();
/** The last one on the page: a test may mount the ring and a sheet's page. */
export const panel = () => [...document.querySelectorAll<HTMLElement>('.pane')].at(-1)!;
export const hero = () => text(panel().querySelector('.hero'));
/** The control that opens a pane: 'context', 'all' or an account id. */
export const line = (id: string) => panel().querySelector<HTMLButtonElement>(`[data-pane="${id}"]`)!;
export async function press(el: Element) {
	await fireEvent.click(el);
	await tick();
	await tick();
}
/** Opens or closes the desktop popover. */
export const pressRing = () => press(document.querySelector('.usage-indicator')!);

const backButton = () => panel().closest('[role="dialog"]')?.querySelector('.back');
export async function toMain() {
	for (let back = backButton(); back; back = backButton()) await press(back);
}
/** Every line of "All accounts", in order. */
export async function allAccounts(): Promise<string[]> {
	await toMain();
	if (!line('all')) return [];
	await press(line('all'));
	return [...panel().querySelectorAll('.account')].map(text);
}
/** Opens the pane of the account whose line starts with `name`, and returns what it says. */
export async function openAccount(name: string): Promise<string> {
	await allAccounts();
	const row = [...panel().querySelectorAll('.account')].find((el) => text(el).startsWith(name));
	if (!row) throw new Error(`No account "${name}" in: ${text(panel())}`);
	await press(row);
	return text(panel().querySelector('.details'));
}
/** The limits of the open account, as "name: figure, reset". */
export const limits = () => [...panel().querySelectorAll('[role="meter"]')]
	.map((el) => `${el.getAttribute('aria-label')}: ${el.getAttribute('aria-valuetext')}`);
export const metaLine = () => text(panel().querySelector('.meta-text'));
