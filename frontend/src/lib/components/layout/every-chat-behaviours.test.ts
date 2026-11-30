/**
 * The behaviours that only the retired assistant home had now run in every
 * chat (#371 step 5): the chats it started listed with its running tasks, approvals
 * asked in words, and a call at any time (VoiceCallButton.test.ts mounts that
 * gate). No `assistantMode` flag remains to switch any of them off.
 *
 * MainPanel, ChatView, ChatInput and MessageArea pull in the whole session
 * graph when mounted (see chatview-mode-lanes.test.ts), so these are pinned at
 * the source level; ControlsDock and the task list are mounted in their own tests,
 * and the integrated view is checked in a browser.
 */
import { describe, expect, it } from 'vitest';
import { existsSync, readFileSync } from 'node:fs';
import { resolve } from 'node:path';

// HTML comments only: a block-comment pattern would also eat `accept="image/*"`.
const read = (rel: string) => readFileSync(resolve(process.cwd(), rel), 'utf8')
	.replace(/<!--[\s\S]*?-->/g, '');
const lib = (rel: string) => read(`src/lib/${rel}`);

const mainPanel = lib('components/layout/MainPanel.svelte');
const chatView = lib('components/layout/ChatView.svelte');
const chatInput = lib('components/chat/ChatInput.svelte');
const messageArea = lib('components/chat/MessageArea.svelte');
const approvalCard = lib('components/chat/ApprovalRequestCard.svelte');

describe('no assistant mode anywhere', () => {
	it('leaves no flag in the chat surface, composer or phone controls', () => {
		for (const rel of [
			'src/lib/components/layout/MainPanel.svelte',
			'src/lib/components/layout/ChatView.svelte',
			'src/lib/components/chat/ChatInput.svelte',
			'src/lib/components/chat/ControlsDock.svelte',
			'src/lib/components/chat/MessageArea.svelte',
			'src/lib/components/chat/composer-shell.ts',
			'src/lib/components/layout/NoProjectPill.svelte',
			'src/lib/components/chat/phone/MobileComposerControlsSheet.svelte'
		]) {
			expect(read(rel), rel).not.toMatch(/assistantMode|isAssistantHome|home_session_id/);
		}
	});

	it('has no Assistant page, sidebar row or assistant store', () => {
		expect(existsSync(resolve(process.cwd(), 'src/lib/components/assistant'))).toBe(false);
		expect(existsSync(resolve(process.cwd(), 'src/lib/stores/assistant.ts'))).toBe(false);
		expect(mainPanel).not.toContain('AssistantHome');
		expect(lib('components/layout/Sidebar.svelte')).not.toMatch(/Open your assistant|openAssistant/);
		expect(lib('components/layout/AppPage.svelte')).not.toContain("openFeaturePage('assistant')");
		expect(lib('stores/layout.svelte.ts')).not.toMatch(/\| 'assistant'/);
	});

	it('keeps export (in the chat actions menu) and Git on every chat', () => {
		// Export moved from a header icon into the title menu: gated only on the
		// open chat having messages.
		const titleMenu = lib('components/layout/SessionTitleMenu.svelte');
		expect(titleMenu).toMatch(
			/const canExport = \$derived\(\s*!!sessionId && \$activeSession\.sessionId === sessionId && \(\$activeSession\.messages\?\.length \?\? 0\) > 0\s*\);/
		);
		// The phone sheet carries the export rows itself; the desktop menu is the
		// shared SessionActionsMenu (also a sidebar row's right-click menu).
		expect(titleMenu.match(/\{#if canExport && sessionId\}/g)).toHaveLength(1);
		expect(titleMenu).toMatch(/<SessionActionsMenu[\s\S]*?\{canExport\}/);
		expect(lib('components/layout/SessionActionsMenu.svelte')).toMatch(
			/\{#if canExport\}[\s\S]*?<ChatExportActions \{sessionId\} menu/
		);
		expect(mainPanel).not.toContain('ChatExportActions');
		expect(mainPanel).toContain('const gitUiVisible = $derived(!!activeTab && shouldShowHeaderGitActions(headerGitInput));');
		expect(mainPanel).toContain('{#if activeTab && gitUiVisible}');
	});

	it('keeps the context chips and the browser toggle in every composer', () => {
		// A new session shows its own context row in their place until its first message.
		expect(chatInput).toMatch(/\{#if !phone && !newSession\}\s*<ContextPillBar \/>\s*\{\/if\}/);
		expect(chatInput).toMatch(/\{:else if newSession\}[\s\S]*?<NewSessionSentence \/>\s*\{\/if\}/);
		// The phone composer says the same in one line and keeps them in Chat controls.
		expect(chatInput).toMatch(/\{#if phone\}\s*<ComposerContextLine\s/);
		expect(chatInput).toMatch(/<ControlsDock[\s\S]*?\{onBrowserToggle\}/);
	});
});

describe('background work in the running-tasks list, in every chat', () => {
	it('lists started chats with the agents, not in a strip beside the composer', () => {
		expect(chatView).not.toContain('BackgroundWorkStrip');
		expect(lib('components/chat/RunningTasksList.svelte')).toContain('startedChats(');
		expect(messageArea).toMatch(/<RunningTasksList\s+sessionId=\{\$activeSession\.sessionId\}\s+presentation=\{\$activeSession\}\s+variant="inline"[\s\S]*?\/>/);
		expect(messageArea).not.toMatch(/\{#if [^}]*\}\s*<RunningTasksList/);
	});
});

describe('permission requests, in every chat', () => {
	it('answers every request on the prompt and keeps old in-words requests readable', () => {
		expect(chatView).toContain('const dialogPermissions = $derived($activeSession.pendingPermissions ?? []);');
		expect(chatView).not.toContain('isAssistantConfirm');
		expect(chatView).toContain('<PermissionQueue requests={dialogPermissions}');
		expect(messageArea).toContain('const assistantQuestion = $derived(currentAssistantQuestion($activeSession.pendingPermissions ?? []));');
		// The question stands in for the working dots in any chat.
		expect(messageArea).toMatch(/const showGapIndicator = \$derived\(\s*!assistantQuestion\s*&&/);
		// #483: the request is a card in the transcript, keyed by request id,
		// never a second copy floating after it.
		expect(messageArea).not.toContain('class="assistant-ask"');
		expect(messageArea).toContain('<ApprovalRequestCard data={approval} active={approval.request_id === activeApprovalId} />');
		expect(approvalCard).not.toMatch(/<button|onRespond|sendPermissionResponse/);
	});

	it('organizes every transcript with one presentation model', () => {
		expect(messageArea).toContain('const displayItems: DisplayItem[] = $derived(transcript.items);');
		const loop = messageArea.slice(messageArea.indexOf('{#each visibleItems as item'), messageArea.indexOf('{/each}', messageArea.indexOf('{#each visibleItems as item')));
		expect(loop).toContain('<WorkLogGroup');
	});
});
