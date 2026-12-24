/**
 * The phone drawer's "+" on a project heading: a new chat in that project.
 *
 * New chat brings back an unsent draft with the project, branch and checkout it
 * was written for (`activeSession.newChat`). That place is the draft's own, so
 * the heading does not move it: the draft shows as it was left, and a notice
 * says why the chat is not in the project that was tapped. A draft with no
 * project takes the tapped one.
 */
import { get } from 'svelte/store';
import { activeSession } from '$lib/stores/active-session';
import { notify } from '$lib/stores/notifications';

export interface ChatPlace {
	/** Its id on this worker; empty when only the shared catalog knows it. */
	project: string;
	projectV2Id: string | null;
}

/** `start` opens the new chat; `place` is the heading's project, null for "No project". */
export function startChatIn(start: () => void, place: ChatPlace | null): void {
	start();
	const compose = get(activeSession);
	if (!compose.project && !compose.projectV2Id) {
		if (place) activeSession.setProject(place.project, place.projectV2Id, { user: true });
		return;
	}
	const same = !!place && (compose.projectV2Id && place.projectV2Id
		? compose.projectV2Id === place.projectV2Id
		: !!compose.project && compose.project === place.project);
	if (!same) {
		notify.banner('This is your unsent draft, in its own project. Send or clear it to start somewhere else.', {
			severity: 'info', persist: false, duration_ms: 6000
		});
	}
}
