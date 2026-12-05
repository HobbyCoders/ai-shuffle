/**
 * Tests for diff-parser utilities.
 *
 * Covers: parseDiff, toSideBySide, countChanges, and the new
 * effectiveDiffMode helper that switches to unified on mobile.
 */

import { describe, it, expect } from 'vitest';
import { parseDiff, toSideBySide, countChanges } from './diff-parser';

// ── Sample diffs ────────────────────────────────────────────────────────

const SIMPLE_DIFF = `diff --git a/src/foo.ts b/src/foo.ts
index abc1234..def5678 100644
--- a/src/foo.ts
+++ b/src/foo.ts
@@ -1,3 +1,4 @@
 const a = 1;
-const b = 2;
+const b = 22;
+const c = 3;
 const d = 4;`;

const NEW_FILE_DIFF = `diff --git a/src/new.ts b/src/new.ts
new file mode 100644
index 0000000..abc1234
--- /dev/null
+++ b/src/new.ts
@@ -0,0 +1,5 @@
+export function hello() {
+  console.log('hello');
+}
+
+export default hello;`;

// ── parseDiff ───────────────────────────────────────────────────────────

describe('parseDiff', () => {
	it('parses a simple modification diff', () => {
		const result = parseDiff(SIMPLE_DIFF);
		expect(result.hunks).toHaveLength(1);
		expect(result.oldFile).toBe('src/foo.ts');
		expect(result.newFile).toBe('src/foo.ts');
	});

	it('parses a new file diff', () => {
		const result = parseDiff(NEW_FILE_DIFF);
		expect(result.oldFile).toBeNull();
		expect(result.newFile).toBe('src/new.ts');
		expect(result.hunks).toHaveLength(1);
	});

	it('counts additions and deletions correctly', () => {
		const result = parseDiff(SIMPLE_DIFF);
		const counts = countChanges(result);
		expect(counts.additions).toBe(2);
		expect(counts.deletions).toBe(1);
	});
});

// ── toSideBySide ────────────────────────────────────────────────────────

describe('toSideBySide', () => {
	it('pairs deletions and additions in changed rows', () => {
		const parsed = parseDiff(SIMPLE_DIFF);
		const pairs = toSideBySide(parsed.hunks);

		// Should have: header, context(a=1), changed(b=2 -> b=22), addition(c=3), context(d=4)
		const changedPairs = pairs.filter(p => p.type === 'changed');
		expect(changedPairs.length).toBeGreaterThanOrEqual(1);

		// First changed pair: deletion on left, addition on right
		expect(changedPairs[0].left).not.toBeNull();
		expect(changedPairs[0].left!.type).toBe('deletion');
		expect(changedPairs[0].right).not.toBeNull();
		expect(changedPairs[0].right!.type).toBe('addition');
	});

	it('fills blank side when additions outnumber deletions', () => {
		const parsed = parseDiff(SIMPLE_DIFF);
		const pairs = toSideBySide(parsed.hunks);

		// The extra addition (const c = 3) should have null on left
		const additionOnly = pairs.filter(p => p.type === 'changed' && p.left === null);
		expect(additionOnly.length).toBe(1);
		expect(additionOnly[0].right!.content).toContain('const c = 3');
	});
});

// ── effectiveDiffMode ───────────────────────────────────────────────────

describe('effectiveDiffMode', () => {
	it('returns unified on any viewport when unified is requested', async () => {
		const { effectiveDiffMode } = await import('./diff-parser');
		expect(effectiveDiffMode('unified', 400)).toBe('unified');
		expect(effectiveDiffMode('unified', 1200)).toBe('unified');
	});

	it('uses 640px as the breakpoint', async () => {
		const { effectiveDiffMode } = await import('./diff-parser');
		expect(effectiveDiffMode('side-by-side', 639)).toBe('unified');
		expect(effectiveDiffMode('side-by-side', 640)).toBe('side-by-side');
	});
});
