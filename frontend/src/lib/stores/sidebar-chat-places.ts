/**
 * The places of the chats the user moved in the sidebar (see
 * components/layout/sidebar/chat-order.ts), kept with the account so every
 * window, phone and worker shows the same order.
 *
 * A list of pairs, not an object: the server does not keep an object's key
 * order, and the order here (last moved, last) is what decides which entries
 * go once there are more than MAX_PLACES. A chat that is dropped only goes
 * back to its start-time place.
 */
import { preferenceSync } from '$lib/services/preferences';
import { createPersistedStore, type PersistedSync } from './persisted';

export type ChatPlace = [id: string, place: number];
export const MAX_PLACES = 500;

function normalize(raw: unknown): ChatPlace[] | undefined {
	if (!Array.isArray(raw)) return undefined;
	const places = new Map<string, number>();
	for (const entry of raw) {
		if (!Array.isArray(entry)) continue;
		const [id, place] = entry;
		if (typeof id === 'string' && Number.isFinite(place)) places.set(id, place);
	}
	return [...places].slice(-MAX_PLACES);
}

export function createChatPlaces(sync: PersistedSync, storage?: Storage) {
	const store = createPersistedStore<ChatPlace[]>({ key: 'sidebar_chat_places', ui: true, initial: [], normalize }, sync, storage);
	return {
		subscribe: store.subscribe,
		get current() { return store.current; },
		save(changed: ReadonlyMap<string, number>) {
			store.update((places) => [...places.filter(([id]) => !changed.has(id)), ...changed].slice(-MAX_PLACES));
		}
	};
}

let storage: Storage | undefined;
try { storage = globalThis.localStorage; } catch { /* SSR or blocked storage. */ }
export const sidebarChatPlaces = createChatPlaces(preferenceSync, storage);
