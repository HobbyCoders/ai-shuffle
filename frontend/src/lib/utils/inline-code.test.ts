/**
 * Short inline code is marked so the prose styles keep it on one line;
 * long inline code stays unmarked and wraps as one cloned chip.
 */
import { describe, it, expect } from 'vitest';
import { renderInlineCode } from './inline-code';

describe('renderInlineCode', () => {
	it('escapes the code text', () => {
		expect(renderInlineCode({ text: `<a href='x'>&` })).toBe(
			'<code class="code-short">&lt;a href=&#39;x&#39;&gt;&amp;</code>'
		);
	});
});
