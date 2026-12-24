/**
 * The last answer a Settings page got, kept in memory for this tab so the page
 * opens with it at once while it asks again.
 *
 * - Kept for one signed-in account on one worker. Signing out, another account
 *   or a change of its rights drops everything at once.
 * - Memory only: a reload starts empty, and nothing is written to storage.
 * - While a kept answer stands in for one under way, the page title says
 *   "Refreshing" (`isRefreshing`).
 * - An answer asked for before an edit was saved is never used: the page calls
 *   `edited()` and the read asks again.
 *
 * Never keep a secret, and never use this for sign-in, security or permission
 * state: those pages wait for the fresh answer. The Vault keeps names only.
 */
import { untrack } from 'svelte';
import { SvelteMap } from 'svelte/reactivity';
import { apiUrl } from '$lib/api/runtime';
import { auth } from '$lib/stores/auth.svelte';
import type { CategoryId } from './types';

/** One kept answer, shared by every visit to its page. */
interface Slot {
	answer?: { value: unknown };
	/** Reads started, and the newest one whose answer was kept. */
	asked: number;
	answered: number;
	edits: number;
}

const slots = new Map<string, Slot>();
const refreshing = new SvelteMap<CategoryId, number>();
const onLeave: (() => void)[] = [];
let keptFor: string | null = null;

/** The account and worker answers belong to, or null when nobody is signed in. */
function account(): string | null {
	const status = untrack(() => auth.current?.status);
	const next = status?.authenticated
		? JSON.stringify([
				apiUrl('/'),
				status.preference_identity ?? status.username ?? null,
				!!status.is_admin,
				!!status.preview_access
			])
		: null;
	if (next !== keptFor) {
		const left = keptFor !== null;
		keptFor = next;
		for (const slot of slots.values()) slot.answer = undefined;
		if (left) for (const forget of onLeave) untrack(forget);
	}
	return next;
}

// Drop everything when the account leaves, not at the next visit.
auth.subscribe?.(() => void account());

/** Run `forget` when the account leaves: for a store that outlives its page. */
export function onAccountLeave(forget: () => void): void {
	onLeave.push(forget);
}

/** Whether this page shows a kept answer while the fresh one is under way. */
export function isRefreshing(page: CategoryId): boolean {
	return (refreshing.get(page) ?? 0) > 0;
}

function count(page: CategoryId, by: number): void {
	refreshing.set(page, Math.max(0, untrack(() => refreshing.get(page) ?? 0) + by));
}

export class LastAnswer<T> {
	readonly #page: CategoryId;
	readonly #slot: Slot;
	#turn = 0;
	/** A visit opened with the kept answer and no read has answered since. */
	#standsIn = false;

	/** `name` tells apart the answers one page keeps. */
	constructor(page: CategoryId, name = '') {
		this.#page = page;
		const key = `${page}:${name}`;
		let slot = slots.get(key);
		if (!slot) slots.set(key, (slot = { asked: 0, answered: 0, edits: 0 }));
		this.#slot = slot;
	}

	/** What a page may show as it opens, until a read answers. */
	open(): T | undefined {
		const last = account() === null ? undefined : (this.#slot.answer?.value as T | undefined);
		this.#standsIn = last !== undefined;
		return last;
	}

	/**
	 * Ask the worker and keep the answer. Undefined when a newer read of this
	 * page or another account took over: leave the page as it is. Throws what
	 * `ask` throws.
	 */
	async read(ask: () => Promise<T>): Promise<T | undefined> {
		const slot = this.#slot;
		const turn = ++this.#turn;
		const who = account();
		const current = () => turn === this.#turn && who === account();
		const standsIn = this.#standsIn;
		if (standsIn) count(this.#page, 1);
		try {
			for (;;) {
				const edits = slot.edits;
				const asked = ++slot.asked;
				const value = await ask();
				if (!current()) return undefined;
				if (edits !== slot.edits) continue;
				if (who !== null && asked > slot.answered) {
					slot.answered = asked;
					slot.answer = { value };
				}
				this.#standsIn = false;
				return value;
			}
		} catch (error) {
			if (!current()) return undefined;
			// Not `isForbidden`: stores the whole app loads use this, and access.svelte needs the settings shell.
			if ((error as { status?: number } | null)?.status === 403) this.forget();
			throw error;
		} finally {
			if (standsIn) count(this.#page, -1);
		}
	}

	/** An edit was saved. `now` is what the page holds after it, when it knows. */
	edited(now?: T): void {
		this.#slot.edits += 1;
		this.#slot.answer = now !== undefined && account() !== null ? { value: now } : undefined;
	}

	forget(): void {
		this.#slot.answer = undefined;
	}
}
