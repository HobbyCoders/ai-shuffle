import { api, isRouteMissing } from '$lib/api/client';
import type { Session } from '$lib/api/sessions';
import { sessions } from '$lib/stores/app-data.svelte';
import { slimSessionReadEnabled } from '$lib/stores/away-mode.svelte';
import { fromStore } from 'svelte/store';

type Identity = Pick<Session, 'id' | 'title' | 'hidden' | 'parent_session_id'>;

async function loadIdentity(id: string, isCancelled: () => boolean): Promise<Identity | null> {
	const path = `/sessions/${encodeURIComponent(id)}`;
	if (slimSessionReadEnabled()) {
		try {
			// Share the transcript-free read with away mode and the owner panel.
			// A small message_limit only bounds the old response, not its work.
			const live = await api.getShared<{ session_meta?: Partial<Identity> }>(
				`${path}/live?include_messages=false&owner_fields=true`
			);
			const meta = live?.session_meta;
			if (meta?.id === id && typeof meta.hidden === 'boolean'
				&& (meta.title === null || typeof meta.title === 'string')
				&& (meta.parent_session_id === null || typeof meta.parent_session_id === 'string')) {
				return meta as Identity;
			}
		} catch (error) {
			// Only canonical route absence (or 405/501) warrants compatibility.
			// Flattened display text can also be 'Not Found' for an upstream
			// error; it must not revive a transcript read for a modern worker.
			if (!isRouteMissing(error)) throw error;
		}
	}
	// Older workers do not include all identity fields. Do not revive a
	// transcript lookup for a breadcrumb the owner has already left.
	return isCancelled() ? null : api.get<Identity>(`${path}?message_limit=1`);
}

/**
 * The chat a subagent's chat belongs to. Call it while a component is being
 * created. `id` is null for an ordinary chat; `chat` stays null for a parent
 * that is gone or not readable, which is not a place to go.
 */
export function parentChat(sessionId: () => string | null | undefined) {
	const list = fromStore(sessions);
	let loadedChild = $state<Identity | null>(null);
	let loadedParent = $state<Identity | null>(null);
	const child = $derived(list.current.find(s => s.id === sessionId()) ?? (loadedChild?.id === sessionId() ? loadedChild : null));
	// Delegated transcripts are list-hidden; a normal fork is not a subagent.
	const parentId = $derived(child?.hidden && child.parent_session_id !== sessionId() ? child.parent_session_id : null);
	const parent = $derived(list.current.find(s => s.id === parentId) ?? (loadedParent?.id === parentId ? loadedParent : null));

	$effect(() => {
		const id = sessionId();
		if (!id || child) return;
		let cancelled = false;
		// Hidden transcripts and deep links may have no sidebar row.
		void loadIdentity(id, () => cancelled)
			.then(row => { if (!cancelled) loadedChild = row; })
			.catch(() => { /* Keep the current title when metadata is unavailable. */ });
		return () => { cancelled = true; };
	});
	$effect(() => {
		const id = parentId;
		if (!id || parent) return;
		let cancelled = false;
		void loadIdentity(id, () => cancelled)
			.then(row => { if (!cancelled) loadedParent = row; })
			.catch(() => { /* A deleted or inaccessible parent is not a navigation target. */ });
		return () => { cancelled = true; };
	});
	return {
		get id() { return parentId; },
		get chat() { return parent; }
	};
}
