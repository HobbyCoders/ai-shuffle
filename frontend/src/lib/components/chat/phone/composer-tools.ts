/**
 * The phone composer's tool button and the panel it holds
 * (docs/specs/phone-chat-controls.md): which mark the closed button carries,
 * and how the panel springs out of it and back in.
 */
import { play, settled } from '$lib/motion/move';
import { reducedMotion, spring, springs } from '$lib/motion/spring';
import type { VaultSummary } from '$lib/stores/vault';
import type { ComposerSetupState } from '../composer-shell';

export type VaultState = 'idle' | 'active' | 'waiting' | 'error';

/** The Vault as a tool: its state and name, or null where it has nothing to show (the desktop chip's rule). */
export function vaultTool(vault: VaultSummary | null, newChat: boolean): { state: VaultState; label: string } | null {
	if (newChat || !vault?.manageable || !vault.toggle) return null;
	if (vault.pending > 0) return { state: 'waiting', label: `Vault: ${vault.pending} waiting for you` };
	if (vault.error) return { state: 'error', label: 'Vault: unavailable' };
	if (vault.active > 0) return { state: 'active', label: `Vault: ${vault.active} active` };
	return { state: 'idle', label: 'Vault' };
}

export type ToolMark = 'vault-waiting' | 'vault-error' | 'away';

/** What the person must know with the tools put away, the most pressing first. */
export function toolMarks(
	vault: { state: VaultState } | null,
	setup: Pick<ComposerSetupState, 'away'> | null
): ToolMark[] {
	const marks: ToolMark[] = [];
	if (vault?.state === 'waiting') marks.push('vault-waiting');
	if (vault?.state === 'error') marks.push('vault-error');
	if (setup?.away) marks.push('away');
	return marks;
}

const MARK_WORDS: Record<ToolMark, string> = {
	'vault-waiting': 'the Vault is waiting for you',
	'vault-error': 'the Vault is unavailable',
	away: 'Away mode is on'
};

/** The button draws one mark; its name says every one of them. */
export function toolButtonLabel(marks: readonly ToolMark[]): string {
	return marks.length ? `Tools: ${marks.map((mark) => MARK_WORDS[mark]).join(', ')}` : 'Tools';
}

const POP = spring(340, 0.24);

/** The panel's own movement, so the next tap carries on from where it is now. */
const moving = new WeakMap<HTMLElement, Animation>();

function move(panel: HTMLElement, button: HTMLElement, out: boolean): Animation | null {
	const running = moving.get(panel);
	const { transform, opacity } = getComputedStyle(panel);
	const now = running?.playState === 'running' ? { transform, opacity } : null;
	running?.cancel();
	const seat = panel.getBoundingClientRect();
	const home = button.getBoundingClientRect();
	const transformOrigin = `${home.left + home.width / 2 - seat.left}px ${home.top + home.height / 2 - seat.top}px`;
	const tucked = { transform: 'scale(0.2)', opacity: 0 };
	const frames: Keyframe[] = out
		? [now ?? tucked, { opacity: 1, offset: 0.25 }, { transform: 'none', opacity: 1 }]
		: [now ?? { transform: 'none', opacity: 1 }, { opacity: 1, offset: 0.35 }, tucked];
	const animation = play(panel, frames.map((frame) => ({ transformOrigin, ...frame })), out ? { spring: POP } : { spring: springs.quick, fill: 'both' });
	if (animation) moving.set(panel, animation);
	return animation;
}

/** The panel springs out of the button. */
export function panelOut(panel: HTMLElement, button: HTMLElement | null): void {
	if (button && !reducedMotion()) move(panel, button, true);
}

/** The panel goes back into the button. Resolves once it is in, or when it turns round. */
export async function panelBack(panel: HTMLElement | null, button: HTMLElement | null): Promise<void> {
	if (panel && button && !reducedMotion()) await settled(move(panel, button, false));
}
