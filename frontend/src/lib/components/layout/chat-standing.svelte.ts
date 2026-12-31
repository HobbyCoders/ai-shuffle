/**
 * How the listed chats stand, for a page that shows them: the same rows and the
 * same status rule as the side panel (`rowStatus`), so a chat is never "Needs
 * you" in one and not in the other. Call it while a component initializes.
 */
import { fromStore } from 'svelte/store';
import type { Session } from '$lib/api/client';
import type { LineState } from '$lib/components/ui/StateLine.svelte';
import { activeSession, backgroundPermissions } from '$lib/stores/active-session';
import { clusterCatalogIncomplete, clusterProjects, projectCatalogReady, projects, sessions } from '$lib/stores/app-data.svelte';
import { chatPreferences } from '$lib/stores/chatPreferences.svelte';
import { proseQuestionDismissals, proseQuestionSessions } from '$lib/stores/session/prose-questions';
import { openProseSetAside, waitingProseSessions } from '$lib/stores/session/prose-waits';
import { streamingSessions } from '$lib/stores/streaming-sessions';
import { vaultPending } from '$lib/stores/vault';
import {
	foldedProjectKeys, groupedProjectKey, isAttentionStatus, isSnoozeDue, isVisibleSidebarSession, liveProjectKeys,
	openSessionNeeds, rowState, rowStatus, sessionNeedsInput, sessionTimestamp, workloadCounts, workloadSummary,
	type SessionCardStatus
} from './session-card-data';

export interface StandingChat {
	session: Session;
	status: SessionCardStatus;
	mark: LineState;
	/** What it wants or does, in the side panel's words; '' for one at rest. */
	line: string;
	/** Its last activity (ms). */
	at: number;
}

/** A group of chats summed up: "2 need you, 1 working", or null when all rest. */
export interface Standing { mark: LineState; summary: string | null; at: number }

/** What needs the user first, then what failed, works and rests. */
export const RANK: Record<LineState, number> = { needs: 0, failed: 1, working: 2, done: 3 };
const WANTS: Partial<Record<SessionCardStatus, string>> = {
	needs_permission: 'Wants your approval', has_question: 'Asked a question', await: 'Waiting for your reply', failed: 'Stopped with an error'
};
const NOBODY: ReadonlySet<string> = new Set();

export function markOf(status: SessionCardStatus): LineState {
	return isAttentionStatus(status) ? 'needs' : status === 'failed' ? 'failed' : status === 'working' || status === 'parked' ? 'working' : 'done';
}

export function standingOf(chats: readonly StandingChat[]): Standing {
	let mark: LineState = 'done', at = 0;
	for (const chat of chats) {
		if (RANK[chat.mark] < RANK[mark]) mark = chat.mark;
		at = Math.max(at, chat.at);
	}
	return { mark, summary: workloadSummary(workloadCounts(chats, NOBODY)), at };
}

export function chatStanding() {
	const list = fromStore(sessions), open = fromStore(activeSession), streaming = fromStore(streamingSessions);
	const waiting = fromStore(backgroundPermissions), vault = fromStore(vaultPending);
	const prose = fromStore(proseQuestionSessions), dismissed = fromStore(proseQuestionDismissals);
	const here = fromStore(projects), cluster = fromStore(clusterProjects);
	const ready = fromStore(projectCatalogReady), incomplete = fromStore(clusterCatalogIncomplete);

	const live = $derived(ready.current ? liveProjectKeys(here.current, cluster.current) : null);
	const folded = $derived(foldedProjectKeys(cluster.current));
	const grouped = $derived(chatPreferences.current?.groupToolCalls !== false);
	const openId = $derived(open.current?.sessionId ?? null);
	const sending = $derived(open.current?.optimisticStreaming ? openId : null);
	const proseWaits = $derived(waitingProseSessions(prose.current));
	const openNeeds = $derived(openSessionNeeds(
		open.current ?? {}, grouped, !!openId && proseWaits.has(openId),
		openProseSetAside(dismissed.current, openId, open.current?.messages)
	));

	/** Every active chat by project, those that need the user first, then the newest. */
	const byProject = $derived.by(() => {
		const now = Date.now();
		const out = new Map<string, StandingChat[]>();
		for (const session of list.current) {
			const active = !!session.is_active || isSnoozeDue(session, now);
			if (!active || !isVisibleSidebarSession(session, live, incomplete.current)) continue;
			const status = rowStatus(session, {
				streaming: streaming.current.has(session.id) || session.id === sending,
				optimisticStreaming: session.id === sending,
				attention: waiting.current.get(session.id),
				vaultPending: vault.current.get(session.id),
				isActive: active,
				open: sessionNeedsInput(session.id === openId, openNeeds, grouped && proseWaits.has(session.id))
			});
			const said = rowState(status, { nextWakeAt: session.next_wake_at, now })?.word ?? '';
			const chat = { session, status, mark: markOf(status), line: WANTS[status] ?? said, at: sessionTimestamp(session) };
			const key = groupedProjectKey(session, folded);
			const chats = out.get(key);
			if (chats) chats.push(chat);
			else out.set(key, [chat]);
		}
		for (const chats of out.values()) chats.sort((a, b) => RANK[a.mark] - RANK[b.mark] || b.at - a.at);
		return out;
	});

	return {
		/** The active chats of one project, by what names it on this worker and across them. */
		in(project: { localId: string | null; projectV2Id: string | null; linkGroupId?: string | null }): StandingChat[] {
			const keys = new Set<string>();
			if (project.linkGroupId) keys.add(project.linkGroupId);
			else if (project.localId) keys.add(`local:${project.localId}`);
			if (project.projectV2Id) {
				keys.add(project.projectV2Id);
				for (const c of cluster.current) if (c.project_v2_id === project.projectV2Id && c.origin) keys.add(c.origin);
			}
			const chats = [...keys].flatMap((key) => byProject.get(key) ?? []);
			return keys.size > 1 ? chats.sort((a, b) => RANK[a.mark] - RANK[b.mark] || b.at - a.at) : chats;
		}
	};
}
