/**
 * ChatView's per-lane empty state.
 *
 * Three things have to stay true and are all easy to break by accident:
 *  1. The cleared-session hero wins over the lane heroes: a cleared session
 *     shows its own title in EVERY lane. Reordering would make
 *     a cleared chat-lane session read as a brand-new one, the exact regression
 *     #558 fixed for the code lane.
 *  2. Every lane keeps the same mounted composer and its draft.
 *  3. Only desktop balances the hero and input; mobile scrolls natural content.
 *
 * Mounting ChatView pulls in the whole session/store graph (see
 * chatview-modal-stop-dock.test.ts, which makes the same call), so these pin the
 * source rather than the rendered output.
 */
import { describe, it, expect } from 'vitest';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';

// Vitest runs from `frontend/`, and `import.meta.url` is a Vite dev-server URL
// inside a transformed module — so resolve off cwd.
const src = (rel: string) =>
	readFileSync(resolve(process.cwd(), 'src/lib/components/layout', rel), 'utf8');

const chatView = src('ChatView.svelte');

/** Comments legitimately name the lanes and the components; only code counts. */
const stripComments = (source: string) =>
	source
		.replace(/<!--[\s\S]*?-->/g, '')
		.replace(/\/\*[\s\S]*?\*\//g, '')
		.replace(/^\s*\/\/.*$/gm, '');

const codeOnly = stripComments(chatView);

describe('ChatView — the new-session hero (#371 step 4)', () => {
	it('keeps the cleared-session hero apart from the new chat page', () => {
		// Every bound hero (cleared, loading from the hero layout, a mirrored
		// chat's first sync) shows its own hero; only an unbound chat is written on the page.
		const cleared = codeOnly.search(/\{(?:#if|:else if) heroKind !== 'new'\}/);
		expect(cleared).toBeGreaterThan(-1);
		expect(codeOnly).toMatch(/showNewSessionHero = \$derived\([^)]*heroKind === 'new'/);
		expect(codeOnly).toContain('newSession={showNewSessionHero}');
	});
});
