/**
 * Rewind API types and functions
 */

import { api } from './client';

// ============================================================================
// Rewind Types
// ============================================================================

export interface RewindExecuteResponse {
	success: boolean;
	message: string;
	chat_rewound: boolean;
	files_rewound: boolean;
	messages_removed: number;
	error: string | null;
	partial_success: boolean;  // True if chat rewound but files didn't (when files were requested)
	warning: string | null;    // Warning message for partial success scenarios
	unsent_restored?: boolean;
	restored_prompt?: string;
	restored_upload_paths?: string[];
	restored_upload_references?: UploadReference[];
}

/** An owner-recorded attachment, never inferred from a local path match. */
export interface UploadReference {
    owner_id: string;
    event_id: string;
    index: number;
    path: string;
}

// ============================================================================
// Rewind API Functions
// ============================================================================

/**
 * Execute a rewind operation to a specific checkpoint
 * @param sessionId - The session to rewind
 * @param targetUuid - UUID of the checkpoint to rewind to ('' when the message has none)
 * @param includeResponse - If true, keep Claude's response to the target message
 * @param targetRole - The role of the target message ("user" or "assistant")
 * @param targetEventId - For a user message without a uuid: the durable id of
 *   its row. The worker that owns the chat resolves exactly that message and
 *   refuses, changing nothing, when it does not know the id or the text differs.
 * @param targetContent - The target message's content, sent verbatim as the
 *   second check on that id.
 */
export async function executeRewind(
	sessionId: string,
	targetUuid: string,
	includeResponse: boolean = true,
	targetRole: 'user' | 'assistant' = 'user',
	targetEventId: string | null = null,
	targetContent: string | null = null,
	targetNotSentId: string | null = null
): Promise<RewindExecuteResponse> {
	const payload: Record<string, unknown> = {
		target_uuid: targetUuid,
		restore_chat: true,
		// File restore isn't supported: the backend refuses it for every session.
		restore_files: false,
		include_response: includeResponse,
		target_role: targetRole
	};
	if (targetNotSentId) {
		payload.target_not_sent_id = targetNotSentId;
		payload.restore_chat = false;
		payload.restore_files = false;
	} else if (!targetUuid && targetEventId) {
		payload.target_uuid = '';
		payload.target_event_id = targetEventId;
		payload.target_content = targetContent;
	}
	return api.post<RewindExecuteResponse>(`/commands/rewind/execute/${sessionId}`, payload);
}
