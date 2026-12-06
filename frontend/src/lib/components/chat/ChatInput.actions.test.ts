import { describe, expect, it } from 'vitest';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';

// Pin the actual composer markup without mocking its session/store graph.
const source = readFileSync(resolve(process.cwd(), 'src/lib/components/chat/ChatInput.svelte'), 'utf8');
// The circles right of the text: the send slot (Send, Talk or the spinner), then Stop.
const circles = source.split('<div class="send-cluster"')[1].split('\n\t\t\t\t\t</div>')[0];

describe('streaming composer actions', () => {
	it('routes existing remote-only attachments to session staging for picker and drop', () => {
		// One decision picks the endpoint (composerUploadTarget, #1659); the
		// attach control, picker, drop and large paste gate on the same one,
		// who runs the chat included.
		expect(source).toContain('`/sessions/${encodeURIComponent(target.sessionId)}/upload`');
		expect(source).toContain('attachmentBlockReason($activeSession.project, $activeSession.projectV2Id, projectLane, $activeSession.sessionId, $activeSession.isRemote)');
		expect(source.match(/attachBlockNow\(\)/g)?.length).toBeGreaterThanOrEqual(5);
		expect(source).not.toMatch(/attachmentBlockReason\(\s*\$activeSession\.project,[^)]*\$activeSession\.sessionId\s*\)/);
		// The attach circle is ChatInput's; the controls row carries no attach gate.
		const dock = readFileSync(resolve(process.cwd(), 'src/lib/components/chat/ControlsDock.svelte'), 'utf8');
		expect(dock).not.toContain('isRemoteOnlyCompose');
		expect(dock).not.toContain('attachmentBlockReason');
		expect(source).toContain('projectRulesLane(composerMode, projectlessSubagent)');
		const sender = readFileSync(resolve(process.cwd(), 'src/lib/stores/session/message-sender.ts'), 'utf8');
		// The send always carries the paths; the server admits or refuses each
		// one. A remote-only compose must never drop them on the way out.
		expect(sender).toContain('upload_paths: options?.pendingUploadPaths?.length ? options.pendingUploadPaths : undefined');
		expect(sender).not.toMatch(/upload_paths: \(?!remoteOnly/);
		expect(sender).not.toContain('!remoteOnly && pendingUploadPaths');
	});
	it('lets the owner message a subagent that has no project', () => {
		// A worker started from the owner's no-project chat is stored with no
		// mode (read as code) and no project. Its chat must follow the chat
		// lane's project rules, or every send says "Select a project first."
		expect(source).toMatch(/const projectlessSubagent = \$derived\(\s*!!\$activeSession\.sessionId && \$subagentChats\.has\(\$activeSession\.sessionId\)\s*&& !\$activeSession\.project && !\$activeSession\.projectV2Id\s*\);/);
		// The send guard and the attachment gates all read that one lane.
		expect(source).toContain('mode: projectLane');
		expect(source).not.toMatch(/projectRulesLane\(composerMode\)/);
	});

	it('counts serialized file references and legacy uploads as sendable content', () => {
		expect(source).toContain('const hasMessageContent = $derived(hasComposerDraft(inputValue) || uploadedFiles.length > 0)');
		expect(source).toContain('hasPrompt: !!finalPrompt.trim() || uploadedFiles.length > 0');
		expect(source).not.toContain('inputValue = editorRef?.getText()');
	});
});
