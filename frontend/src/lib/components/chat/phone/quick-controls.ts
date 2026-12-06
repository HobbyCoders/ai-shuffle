/**
 * Pure half of the phone's chat controls (issue #1816): the quick bar under
 * the composer, the sheets its cells open, and the docked slide-to-answer
 * prompt. The components own the pointer listeners and the
 * rendering; the decisions live here so they can be tested without touch.
 */

/** The tool-access mode a swipe must never land on. */
export const BYPASS = 'bypassPermissions';

/** Movement before a press on the quick bar becomes a drag. Below it, a tap. */
export const DRAG_SLOP = 6;
/** Sideways travel on the permission chip that counts as one step. */
export const STEP_DISTANCE = 28;
/** A flick this fast (px/ms) closes the sheet whatever the distance. */
export const FLICK_VELOCITY = 0.4;
/** Dragged down past this share of its height, letting go closes the sheet. */
export const SETTLE_FRACTION = 0.3;
/** How far the knob must travel (share of its rail half) to answer. */
export const ANSWER_FRACTION = 0.8;

export type DragAxis = 'vertical' | 'horizontal';

/** Which axis a first real movement picks, or null while it is still a tap. */
export function dragAxis(dx: number, dy: number): DragAxis | null {
	if (Math.hypot(dx, dy) <= DRAG_SLOP) return null;
	return Math.abs(dy) >= Math.abs(dx) ? 'vertical' : 'horizontal';
}

/**
 * The value one sideways swipe on the permission chip moves to. A swipe moves
 * one level (right raises, left lowers), stays inside the list, and never
 * lands on `guard` (Bypass) unless the chat is already there.
 */
export function stepValue(values: readonly string[], current: string | null, dx: number, guard?: string): string | null {
	if (!values.length || Math.abs(dx) < STEP_DISTANCE) return current;
	const start = current === null ? -1 : values.indexOf(current);
	const from = start === -1 ? (dx > 0 ? -1 : values.length) : start;
	const next = Math.min(values.length - 1, Math.max(0, from + (dx > 0 ? 1 : -1)));
	if (guard && values[next] === guard && current !== guard) return current;
	return values[next] ?? current;
}

/** Whether a drag that pulled the open panel down should close it. */
export function settlesClosed(offset: number, height: number, velocity: number): boolean {
	if (velocity > FLICK_VELOCITY) return true;
	if (velocity < -FLICK_VELOCITY) return false;
	return height > 0 && offset > height * SETTLE_FRACTION;
}

/** Position of the slide knob as a share of its travel, -1 (deny) to 1 (approve). */
export function knobFraction(dx: number, travel: number): number {
	if (travel <= 0) return 0;
	return Math.max(-1, Math.min(1, dx / travel));
}

export type SlideAnswer = 'approve' | 'deny';

/** What letting go of the knob at `fraction` answers, or null to spring back. */
export function slideAnswer(fraction: number): SlideAnswer | null {
	if (fraction >= ANSWER_FRACTION) return 'approve';
	if (fraction <= -ANSWER_FRACTION) return 'deny';
	return null;
}

/** Recent pointer samples, enough to read a release velocity. */
export class VelocityTracker {
	private samples: { at: number; pos: number }[] = [];

	add(pos: number, at = performance.now()): void {
		this.samples.push({ at, pos });
		while (this.samples.length > 2 && at - this.samples[0].at > 100) this.samples.shift();
	}

	/** px/ms over the last ~100ms; positive means down (or right). */
	velocity(): number {
		const s = this.samples;
		if (s.length < 2) return 0;
		const a = s[0];
		const b = s[s.length - 1];
		return (b.pos - a.pos) / Math.max(1, b.at - a.at);
	}
}

/** Short labels for the quick bar's permission chip. */
export const ACCESS_SHORT: Record<string, string> = {
	default: 'Ask first',
	auto: 'Auto',
	acceptEdits: 'Edits',
	bypassPermissions: 'Bypass'
};

/** Plain names for the Permissions sheet. */
export const ACCESS_LABEL: Record<string, string> = {
	default: 'Ask first',
	auto: 'Auto',
	acceptEdits: 'Accept edits',
	bypassPermissions: 'Bypass'
};

/** What each mode does, said under its name in the Permissions sheet before the tap. */
export const ACCESS_LINE: Record<string, string> = {
	default: 'Asks before every tool',
	auto: 'The provider checks each tool call and approves safe ones',
	acceptEdits: 'File edits run without asking; every other tool asks',
	bypassPermissions: 'Runs every tool unasked'
};

/**
 * The effort word on the model chip: the level that runs. A pinned level is
 * the person's; on Auto it is the model's default, shown muted (`auto`).
 * Null where there is no level to show (no adjustable effort, or Auto's
 * level is not known): the chip then shows the model name alone.
 */
export function chipEffort(
	options: readonly { value: string; label: string }[],
	value: string | null,
	defaultValue: string | null
): { label: string; auto: boolean } | null {
	const pinned = options.find((o) => o.value === value);
	if (pinned) return { label: pinned.label, auto: false };
	const picked = options.find((o) => o.value === defaultValue);
	return picked ? { label: picked.label, auto: true } : null;
}

/** "2 agents · 1 shell" for the running-tasks summary row. */
export function taskSummary(tasks: readonly { kind: string }[]): string {
	const agents = tasks.filter((t) => t.kind !== 'shell').length;
	const shell = tasks.length - agents;
	const parts: string[] = [];
	if (agents) parts.push(`${agents} agent${agents === 1 ? '' : 's'}`);
	if (shell) parts.push(`${shell} shell`);
	return parts.join(' · ');
}
