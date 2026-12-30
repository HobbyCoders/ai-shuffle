/**
 * One account as the usage displays draw it. ContextUsageBar builds these from
 * the usage stores; UsagePanel only lays them out.
 */
import type { UsageSeverity } from './context-usage';
import type { ComposerPlanLow } from './composer-shell';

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
	/** What is left before rounding, for comparing; null when nothing says what is left. */
	left: number | null;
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
	/** The chat model's own weekly limit ("Weekly Opus"), spent beside the windows in `main`. */
	modelQuota?: UsageSlot;
	/** A dollar balance; `onKey` when it is one key's limit. */
	balance: { amount: string; onKey: boolean; danger: boolean } | null;
	/** The dollars lead even when the account also reports windows. */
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

/** The pane a phone sheet shows in its header. */
export interface UsagePane {
	title: string;
	/** Quiet, after the title: the account's plan. */
	subtitle: string | null;
	back: () => void;
}

/** An account before it has a name of its own among the others. */
export interface NamedAccount {
	id: string;
	name: string;
	subtext: string | null;
	/** The name its owner gave it in Settings. */
	rowName: string | null;
	subscription: boolean;
	/** What it is when names do not tell: "API key" or "Account". */
	kind: string;
}

/** "API" and "Subscription" are said only where they tell two accounts apart. */
export function accountPlan({ name, subtext, label }: { name: string; subtext: string | null; label: string }): string | null {
	return (subtext === 'API' || subtext === 'Subscription') && label === name ? null : subtext;
}

/** The brand, with the subtext when another account shares the brand with a different one. */
function brandLabel(account: Pick<NamedAccount, 'name' | 'subtext'>, all: Pick<NamedAccount, 'name' | 'subtext'>[]): string {
	const shared = account.subtext != null && all.some((o) => o.name === account.name && o.subtext !== account.subtext);
	return shared ? `${account.name} · ${account.subtext}` : account.name;
}

/**
 * Names no two accounts share, on screen or in a control's label. Accounts of
 * one brand and kind go by the names their owner gave them. Where two still
 * read the same ("Antigravity Personal", a plan and a key), the one that is no
 * plan says what it is, and only then are they numbered.
 */
export function nameAccounts<T extends NamedAccount>(entries: T[]): (T & { twin: boolean; label: string })[] {
	const named = entries.map((s) => {
		if (!entries.some((o) => o !== s && o.name === s.name && o.subtext === s.subtext)) return { ...s, twin: false, label: '' };
		const full = s.rowName?.trim() ?? '';
		const repeatsBrand = full.toLowerCase().startsWith(s.name.toLowerCase());
		const own = repeatsBrand ? full.slice(s.name.length).replace(/^[\s·:,–-]+/, '') : full;
		return { ...s, twin: true, subtext: own || s.subtext, label: '' };
	});
	const plain = named.map((s) => s.subtext);
	const marked = new Set<number>();
	const relabel = () => named.forEach((s, i) => {
		s.label = marked.has(i) ? `${s.name} · ${s.subtext}` : brandLabel(s, named);
	});
	const reads = (i: number) => `${named[i].name} ${accountPlan(named[i]) ?? ''}`.trim().toLowerCase();
	const alike = (i: number) => named.flatMap((_, j) => (j !== i && reads(j) === reads(i) ? [j] : []));
	const mark = (i: number, number: number) => {
		const what = [named[i].subscription ? '' : named[i].kind, number > 1 ? number : ''].filter(Boolean).join(' ');
		const own = plain[i] === 'API' ? null : plain[i];
		named[i].subtext = own ? `${own} (${what})` : what;
		named[i].twin = true;
		marked.add(i);
	};
	relabel();
	const order = named.map((_, i) => i).sort((a, b) => named[a].id.localeCompare(named[b].id));
	// An account is the odd one out beside its key, so it is marked first.
	for (const isKey of [false, true]) {
		order.filter((i) => !named[i].subscription && (named[i].kind === 'API key') === isKey && alike(i).length).forEach((i) => mark(i, 1));
		relabel();
	}
	for (const i of order) {
		for (let number = 2; alike(i).some((j) => order.indexOf(j) < order.indexOf(i)); number++) {
			mark(i, number);
			relabel();
		}
	}
	return named;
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

/** `lowestFirst`: a quota that is nearly used up leads, whichever it is, as the phone's status line names it. */
export function usageFigure(account: UsageAccount, lowestFirst = false): UsageFigure {
	const slot = (lowestFirst ? lowQuota(account) : null) ?? leadSlot(account.main);
	const { balance } = account;
	if (balance && (account.balanceLeads || !slot)) {
		// A key's limit runs low as its window does.
		const low = balance.onKey && slot ? slot.severity : 'neutral';
		return { kind: 'balance', text: balance.amount, suffix: ' left', severity: balance.danger ? 'danger' : low, slot: null };
	}
	if (slot) return { kind: 'window', text: `${slot.pct}%`, suffix: account.suffix, severity: slot.severity, slot };
	return { kind: 'none', text: account.note ?? '—', suffix: '', severity: 'neutral', slot: null };
}

export const KEY_REFUSED = 'Key refused';
/** From here a plan is worth a word on the composer; the rest forgives float noise in a share of dollars. */
const PLAN_LOW_PCT = 10 + 1e-6;

/**
 * The quota nearest its end among those this chat's next message spends, once
 * 10% or less is left, for the account that pays for it. The phone's status
 * line warns about it and the Usage sheet then leads with it.
 */
export function lowQuota({ main, modelQuota }: UsageAccount): UsageSlot | null {
	return [...main, ...(modelQuota ? [modelQuota] : [])]
		.filter((slot) => slot.left != null && slot.left <= PLAN_LOW_PCT)
		.reduce<UsageSlot | null>((least, slot) => (!least || slot.left! < least.left! ? slot : least), null);
}

/** What the phone's status line says about the account that pays for the chat, or null. */
export function planWarning(account: UsageAccount): ComposerPlanLow | null {
	if (account.note === KEY_REFUSED) return { text: KEY_REFUSED, over: true };
	const left = lowQuota(account)?.pct;
	const { balance } = account;
	if (balance && usageFigure(account).kind === 'balance') {
		if (balance.danger) return { text: 'Credits used up', over: true };
		// A sum alone never says it is low: only a key's own limit has a size.
		return balance.onKey && left != null ? { text: `Key ${balance.amount} left`, over: false } : null;
	}
	if (left == null) return null;
	return left <= 0 ? { text: 'Plan used up', over: true } : { text: `Plan ${left}% left`, over: false };
}

/** What is left of the account that pays for the chat, whether or not it runs low; null when nothing says. */
export function planLeft(account: UsageAccount): string | null {
	const warning = planWarning(account);
	if (warning) return warning.text;
	const figure = usageFigure(account, true);
	if (figure.kind === 'none') return null;
	return figure.kind === 'window' ? `Plan ${figure.text}${figure.suffix}` : `${figure.text}${figure.suffix}`;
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
