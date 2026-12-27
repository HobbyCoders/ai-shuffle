/**
 * One account as the usage displays draw it. ContextUsageBar builds these from
 * the usage stores; the phone's page and the desktop popover only lay them out.
 */
import type { UsageSeverity } from './context-usage';

/**
 * A window row as drawn: a reported window, or a placeholder for a baseline
 * window that has no reading yet. Placeholders keep the section's rows in
 * place, so a first report fills a row in rather than adding one.
 */
export interface UsageSlot {
	type: string;
	label: string;
	/** Null for a placeholder: the row shows "—" and an empty bar. */
	pct: number | null;
	severity: UsageSeverity;
	resetText: string;
}

export interface UsageMeta {
	text: string;
	/** Guidance the user can act on, rather than the check time. */
	guidance: boolean;
	/** The full text plus the check time, for the tooltip. */
	title: string;
}

export interface UsageAccount {
	id: string;
	name: string;
	/** Plan, "API" or device, or the account's own name when another reads the same; null when nothing is known. */
	subtext: string | null;
	/** Another account has the same brand and kind, so only `label` names this one. */
	twin: boolean;
	/** The name, with the subtext when another account shares the brand. */
	label: string;
	subscription: boolean;
	/** The current chat runs on this account, or its tools last billed it. */
	inChat: boolean;
	slots: UsageSlot[];
	/** What a slot's percentage counts: " left", " used" or nothing. */
	suffix: string;
	/** The windows the main screen may lead with, the preferred one first. */
	main: UsageSlot[];
	/** A dollar balance; `onKey` when it is one key's limit. */
	balance: { amount: string; onKey: boolean; danger: boolean } | null;
	/** The balance leads even when the account also reports windows. */
	balanceLeads: boolean;
	/** The credits line as a sentence, or null. */
	credits: string | null;
	/** Why there is no figure, in a word or two ("Key refused"). */
	note: string | null;
	/** Why there is no figure, as a line. */
	pending: string;
	needsSignIn: boolean;
	meta: UsageMeta;
	link: { href: string; text: string; label: string } | null;
}

/** The one figure an account shows where there is room for one. */
export interface UsageFigure {
	kind: 'window' | 'balance' | 'none';
	/** "72%", "$18.11", "Key refused" or "—". */
	text: string;
	/** " left" or " used", kept apart so a tight row can drop it. */
	suffix: string;
	severity: UsageSeverity;
	slot: UsageSlot | null;
}

const RANK: Record<UsageSeverity, number> = { neutral: 0, warning: 1, danger: 2 };

/** The preferred window, unless another one is running lower. */
export function leadSlot(main: UsageSlot[]): UsageSlot | null {
	return main
		.filter((slot) => slot.pct != null)
		.reduce<UsageSlot | null>((best, slot) => (!best || RANK[slot.severity] > RANK[best.severity] ? slot : best), null);
}

export function usageFigure(account: UsageAccount): UsageFigure {
	const slot = leadSlot(account.main);
	const { balance } = account;
	if (balance && (account.balanceLeads || !slot)) {
		return { kind: 'balance', text: balance.amount, suffix: ' left', severity: balance.danger ? 'danger' : 'neutral', slot: null };
	}
	if (slot) return { kind: 'window', text: `${slot.pct}%`, suffix: account.suffix, severity: slot.severity, slot };
	return { kind: 'none', text: account.note ?? '—', suffix: '', severity: 'neutral', slot: null };
}

const words = (text: string) => text.toLowerCase().split(/[^a-z0-9.]+/).filter(Boolean);

/**
 * The Antigravity quota group a model spends, of the group names its agent
 * reports ("Gemini Models", "Claude and GPT models", "Gemini 4 Argon"): the one
 * named after the model itself, else its family's. Null when no name says so,
 * or when the model only shares a word with another model's own group.
 */
export function quotaGroupFor(groups: string[], modelId: string | null, modelLabel = ''): string | null {
	const model = new Set(words(`${modelId ?? ''} ${modelLabel}`));
	const isFamily = (group: string) => /\bmodels?$/i.test(group);
	const families = groups.filter(isFamily).map((group) => ({ group, names: words(group).filter((w) => !/^(and|models?)$/.test(w)) }));
	const own = groups.filter((group) => !isFamily(group)).map((group) => ({ group, names: words(group) }));
	const exact = own.filter(({ names }) => names.every((w) => model.has(w))).sort((a, b) => b.names.length - a.names.length)[0];
	if (exact) return exact.group;
	const brands = new Set(families.flatMap(({ names }) => names));
	if (own.some(({ names }) => names.some((w) => /^[a-z]/.test(w) && !brands.has(w) && model.has(w)))) return null;
	return families.find(({ names }) => names.some((w) => model.has(w)))?.group ?? null;
}

/** "5-hour limit" on the large line, "5-hour" and "Week" on the narrow one. */
export function slotName(slot: UsageSlot, short: boolean): string {
	if (slot.type === 'five_hour') return short ? '5-hour' : '5-hour limit';
	if (slot.type === 'seven_day') return short ? 'Week' : 'Weekly limit';
	if (short && /, weekly$/i.test(slot.label)) return 'Week';
	if (short && /, 5-hour$/i.test(slot.label)) return '5-hour';
	return slot.label;
}
