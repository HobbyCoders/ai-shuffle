/**
 * A subagent's own chat (a Task or Swarm child) is for reading the transcript
 * and messaging the subagent: no Git rail and no Vault control. Its
 * Vault requests show in its main chat instead (VaultPanel.test.ts).
 *
 * MainPanel and ChatView pull in the whole session/store graph, so, as in
 * chatview-mode-lanes.test.ts, these pin their source; the gates themselves are
 * rendered in git-header-visibility.test.ts, ContextPillBar.test.ts and
 * VaultPanel.test.ts.
 */
import { describe, expect, it } from 'vitest';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';

const read = (rel: string) => readFileSync(resolve(process.cwd(), 'src/lib', rel), 'utf8');
const stripComments = (source: string) =>
	source.replace(/<!--[\s\S]*?-->/g, '').replace(/\/\*[\s\S]*?\*\//g, '').replace(/^\s*\/\/.*$/gm, '');
const mainPanel = stripComments(read('components/layout/MainPanel.svelte'));
const chatView = stripComments(read('components/layout/ChatView.svelte'));

describe('subagent chat controls in MainPanel', () => {
	it('mounts the Vault control only outside a subagent chat', () => {
		// With the composer, not in the header: one mount, gated on the shared marker.
		const mount = chatView.match(/\{#if ([^}]*)\}\s*\{#key \$activeSession\.sessionId\}\s*<VaultPanel /);
		expect(mount?.[1]).toContain('!$subagentChats.has($activeSession.sessionId)');
		expect(chatView.match(/<VaultPanel /g)).toHaveLength(1);
		expect(mainPanel).not.toContain('VaultPanel');
	});
});
