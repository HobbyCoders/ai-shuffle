/**
 * What the open chat wants or is doing, in one line for its row. Only the open
 * chat's prompts and running tool are known in the browser; every other row says
 * its state (session-card-data), because nothing here may guess.
 */
import type { ChatMessage } from '$lib/stores/types';
import type { PermissionRequest, UserQuestionRequest } from '$lib/api/client';
import { approvalSummary } from '$lib/components/permission-summary';
import { liveToolLabel } from '$lib/utils/tool-preview';
import type { SessionCardStatus } from '../session-card-data';

export interface OpenChatState {
	pendingPermissions?: readonly PermissionRequest[] | null;
	pendingQuestions?: readonly UserQuestionRequest[] | null;
	messages?: readonly ChatMessage[] | null;
}

const text = (value: unknown) => (typeof value === 'string' ? value.trim().replace(/\s+/g, ' ') : '');
const fileName = (input?: Record<string, unknown>) => text(input?.file_path ?? input?.path ?? input?.notebook_path).split(/[\\/]/).pop() ?? '';

function permissionLine(request: PermissionRequest): string {
	const asked = text(request.assistant_confirm?.question);
	if (asked) return asked;
	// The row is no place to read an input in full, so it does not say to.
	const headline = approvalSummary(request).headline.replace(/: read (?:it in full|the copy) below$/, '');
	return headline ? `Wants to ${headline[0].toLowerCase()}${headline.slice(1)}` : 'Wants your approval';
}

/** The tool running now, newest first; null between tools. */
function activityLine(messages: readonly ChatMessage[]): string | null {
	for (let i = messages.length - 1; i >= 0; i--) {
		const message = messages[i];
		if (message.role === 'user') return null;
		if (message.type !== 'tool_use' || message.toolStatus !== 'running' || message.toolQueued) continue;
		const label = liveToolLabel(message.toolName ?? '', message.toolInput, message.partialToolInput);
		const file = ['Reading', 'Editing'].includes(label) ? fileName(message.toolInput) : '';
		return file ? `${label} ${file}` : label;
	}
	return null;
}

export function openChatLine(state: OpenChatState, status: SessionCardStatus): string | null {
	if (status === 'needs_permission') {
		const request = state.pendingPermissions?.[0];
		return request ? permissionLine(request) : null;
	}
	if (status === 'has_question') return text(state.pendingQuestions?.[0]?.questions?.[0]?.question) || null;
	if (status === 'working') return state.messages ? activityLine(state.messages) : null;
	return null;
}
