/**
 * Chats listed outside the drawer: the phone's search before anything is typed,
 * and its new-chat screen. Same visibility rules as the sidebar's list.
 */
import { derived } from 'svelte/store';
import type { Session } from '$lib/api/client';
import { clusterCatalogIncomplete, clusterProjects, projectCatalogReady, projects, sessionListStatus, sessions } from '$lib/stores/app-data.svelte';
import { ownerAgent } from '$lib/stores/agent.svelte';
import { formatAgo, isArchived, isVisibleSidebarSession, liveProjectKeys, sessionTimestamp } from './session-card-data';

/** Every chat the sidebar may list, newest first; empty until a list has arrived. */
export const recentChats = derived(
	[sessions, sessionListStatus, projects, clusterProjects, projectCatalogReady, clusterCatalogIncomplete],
	([$sessions, $status, $projects, $cluster, $ready, $incomplete]) => {
		if ($status !== 'ready') return [];
		const live = $ready ? liveProjectKeys($projects, $cluster) : null;
		return $sessions
			.filter((s) => !isArchived(s) && isVisibleSidebarSession(s, live, $incomplete))
			.sort((a, b) => sessionTimestamp(b) - sessionTimestamp(a));
	}
);

/** The chats in `waiting` (its order), and the rest. The owner's agent has its own row in the drawer, so it is listed only while it waits. */
export function splitWaiting(chats: Session[], waiting: readonly string[], openId?: string | null): { waiting: Session[]; rest: Session[] } {
	const byId = new Map(chats.map((s) => [s.id, s]));
	return {
		waiting: waiting.flatMap((id) => (id === openId ? [] : (byId.get(id) ?? []))),
		rest: chats.filter((s) => s.id !== openId && !waiting.includes(s.id) && !ownerAgent.isConversation(s.id))
	};
}

export function chatTitle(session: Session): string {
	const agent = ownerAgent.isConversation(session.id) ? ownerAgent.current?.name : null;
	return agent || session.title?.trim() || 'Untitled chat';
}

/** "my-app · 3m ago"; the age alone for a chat without a project. */
export function chatPlace(session: Session, projectNames: { id: string; name: string }[], now: number): string {
	const project = session.project_name || projectNames.find((p) => p.id === session.project_id)?.name;
	const age = formatAgo(Math.max(0, now - sessionTimestamp(session)));
	return project ? `${project} · ${age}` : age;
}
