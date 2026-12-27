/**
 * The phone composer's tool button and the row of tools it holds
 * (docs/specs/phone-chat-controls.md): which mark the closed button carries,
 * and how the tools pop out of it and back in.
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

export type ToolMark = 'vault-waiting' | 'vault-error' | 'bypass' | 'away';

/** What the person must know with the tools put away, the most pressing first. */
export function toolMarks(
	vault: { state: VaultState } | null,
	setup: Pick<ComposerSetupState, 'bypass' | 'away'> | null
): ToolMark[] {
	const marks: ToolMark[] = [];
	if (vault?.state === 'waiting') marks.push('vault-waiting');
	if (vault?.state === 'error') marks.push('vault-error');
	if (setup?.bypass) marks.push('bypass');
	if (setup?.away) marks.push('away');
	return marks;
}

const MARK_WORDS: Record<ToolMark, string> = {
	'vault-waiting': 'the Vault is waiting for you',
	'vault-error': 'the Vault is unavailable',
	bypass: 'Bypass is on',
	away: 'Away mode is on'
};

/** The button draws one mark; its name says every one of them. */
export function toolButtonLabel(marks: readonly ToolMark[]): string {
	return marks.length ? `Tools: ${marks.map((mark) => MARK_WORDS[mark]).join(', ')}` : 'Tools';
}

const POP = spring(340, 0.24);
/** Between one tool and the next: a quick run, not a queue. */
const OUT_STEP = 26;
const BACK_STEP = 16;
/** Later tools leave together: the row never takes longer the more it holds. */
const MAX_STEPS = 6;

/** Each tool's own movement, so the next tap carries on from where it is now. */
const moving = new WeakMap<HTMLElement, Animation>();

interface Seat {
	tool: HTMLElement;
	/** Where it is drawn now, when it is on its way. */
	now: Keyframe | null;
	/** Inside the button. */
	tucked: string;
}

function seats(tools: readonly HTMLElement[], button: HTMLElement): Seat[] {
	const now = tools.map((tool) => {
		const running = moving.get(tool);
		if (running?.playState !== 'running') return null;
		const { transform, opacity } = getComputedStyle(tool);
		return { transform, opacity };
	});
	for (const tool of tools) moving.get(tool)?.cancel();
	const home = button.getBoundingClientRect();
	const x = home.left + home.width / 2;
	const y = home.top + home.height / 2;
	return tools.map((tool, i) => {
		const seat = tool.getBoundingClientRect();
		return { tool, now: now[i], tucked: `translate(${x - seat.left - seat.width / 2}px, ${y - seat.top - seat.height / 2}px) scale(0.3)` };
	});
}

function move(tool: HTMLElement, frames: Keyframe[], options: Parameters<typeof play>[2]): Animation | null {
	const animation = play(tool, frames, options);
	if (animation) moving.set(tool, animation);
	return animation;
}

/** The tools leave the button one after another and land in the row. */
export function popOut(tools: readonly HTMLElement[], button: HTMLElement | null): void {
	if (!button || reducedMotion()) return;
	seats(tools, button).forEach(({ tool, now, tucked }, i) => {
		const delay = now ? 0 : Math.min(i, MAX_STEPS) * OUT_STEP;
		move(tool, [now ?? { transform: tucked, opacity: 0 }, { opacity: 1, offset: 0.3 }, { transform: 'none', opacity: 1 }], { spring: POP, delay });
	});
}

/** The tools go back in, the farthest first. Resolves once the last is in, or when they turn round. */
export async function popBack(tools: readonly HTMLElement[], button: HTMLElement | null): Promise<void> {
	if (!button || reducedMotion()) return;
	const seen = tools.length - 1;
	const back = seats(tools, button).map(({ tool, now, tucked }, i) =>
		move(tool, [now ?? { transform: 'none', opacity: 1 }, { opacity: 1, offset: 0.45 }, { transform: tucked, opacity: 0 }], {
			spring: springs.quick, delay: Math.min(seen - i, MAX_STEPS) * BACK_STEP, fill: 'both'
		})
	);
	await Promise.all(back.map(settled));
}
