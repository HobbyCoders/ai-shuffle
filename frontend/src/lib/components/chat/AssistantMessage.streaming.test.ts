/**
 * A streaming reply keeps each settled block on screen and renders it once.
 * What it ends as must be, to the letter, what the same text renders as when
 * the chat is opened later; what it shows on the way must be sanitised and the
 * same document as the full render of the text so far.
 */
import { cleanup, render } from '@testing-library/svelte';
import { tick } from 'svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import * as markdown from '$lib/utils/chat-markdown';
import { sanitizeHtml } from '$lib/utils/sanitize';
import { isHighlightReady } from '$lib/utils/shiki';
import AssistantMessage, { finishedMessageCache } from './AssistantMessage.svelte';
// The highlighter's core, loaded with this file: on a busy CI runner its first
// load alone can outlast a test's wait. Grammars still load on demand.
import 'shiki/core';
import 'shiki/engine/javascript';
import 'shiki/themes/github-dark-default.mjs';
import 'shiki/themes/github-light-default.mjs';

beforeEach(() => {
	// Few cores: no typewriter, so each rerender shows exactly the text it was given.
	vi.spyOn(navigator, 'hardwareConcurrency', 'get').mockReturnValue(2);
});
afterEach(() => { cleanup(); finishedMessageCache.clear(); vi.restoreAllMocks(); });

const show = (props: { content: string; streaming: boolean; gallerySources?: ReadonlySet<string> }) => render(AssistantMessage, props);
type View = ReturnType<typeof show>;
const prose = (view: View) => view.container.querySelector('.abody') as HTMLElement;
/** The markup without Svelte's own marker comments. A placed page loads on its own: only its place counts. */
function markup(view: View): string {
	const copy = prose(view).cloneNode(true) as HTMLElement;
	copy.querySelectorAll('.html-artifact').forEach((el) => el.replaceWith('[page]'));
	return copy.innerHTML.replace(/<!--.*?-->/g, '');
}

function opened(content: string, gallerySources?: ReadonlySet<string>): string {
	finishedMessageCache.clear();
	const view = show({ content, streaming: false, gallerySources });
	const html = markup(view);
	view.unmount();
	return html;
}

const FORBIDDEN = 'script, style, iframe, object, embed, form, select, textarea, template, [onerror], [onclick], [onload], a[href^="javascript:"]';

/** The document apart from the cursor, highlighting and registry ids, which only settled code and tables carry. */
function shape(root: HTMLElement): string {
	const copy = root.cloneNode(true) as HTMLElement;
	copy.querySelectorAll('.streaming-cursor, .html-artifact-pending').forEach((el) => el.remove());
	copy.querySelectorAll('.codeblock code').forEach((el) => { el.textContent = el.textContent; });
	copy.querySelectorAll('[data-cb-id], [data-table-id]').forEach((el) => {
		el.removeAttribute('data-cb-id');
		el.removeAttribute('data-table-id');
	});
	copy.normalize();
	return copy.innerHTML.replace(/<!--.*?-->/g, '').replace(/>\s+</g, '><').trim();
}

function shownInFull(text: string): string {
	const root = document.createElement('div');
	root.innerHTML = sanitizeHtml(markdown.renderChatMarkdown(text, false, {}));
	return shape(root);
}

async function stream(content: string, size: number, check?: (view: View, text: string) => void): Promise<View> {
	const view = show({ content: content.slice(0, size), streaming: true });
	for (let n = size; ; n += size) {
		const text = content.slice(0, n);
		if (n > size) await view.rerender({ content: text, streaming: true });
		await tick();
		check?.(view, text);
		if (n >= content.length) break;
	}
	await view.rerender({ content, streaming: false });
	await tick();
	return view;
}

const documents: [string, string][] = [
	['prose, headings and rules', '# Title\n\nOne **bold** and `code`.\n\n---\n\nSetext\n===\n\nTwo\nlines  \nhere.\n\n###### Six\nend'],
	['a setext underline that rewrites what was settled', 'Title\n<!--\n---\n\nAfter\n\nMore'],
	['HTML left open across blocks', 'Zero.\n\nOne.\n\nIntro <a href="/docs">label\n\nhttps://e.co/clip.mp4\n\n<b>x\n\ny</b>\n\nend'],
	['inline HTML closed two blocks later', 'A <b>x\n\ny\n\nz</b>\n\nTwo\n\nThree'],
	['HTML blocks', 'Zero.\n\nOne.\n\n<details>\n<summary>s</summary>\n\n- in\n\n</details>\n\nTwo\n\n<div>\nraw\n</div>\n\nend'],
	['hostile HTML', 'Zero.\n\nOne <img src=x onerror="alert(1)"> two.\n\nThree [x](javascript:alert(1))\n\n<script>alert(1)</script>\n\nFour\n\n<style>*{display:none}</style>\n\n<iframe src="/x"></iframe>\n\n<form><input name="a"><button>Pay</button></form>\n\nend'],
	['reference links defined at the end', 'See [the docs][d] and ![img][i].\n\nMore text.\n\n- [d]\n\n[d]: https://e.co\n[i]: /a.png\n\nend'],
	['footnotes', 'Claim[^1] and more[^note].\n\nNext paragraph.\n\n[^1]: The source.\n[^note]: Another\n    line.\n\nend'],
	['nested lists', '- a\n  - b\n    - c\n\n      para in c\n  - d\n- e\n\nText\n\n* x\n\n* loose\n\nend'],
	['numbered lists around paragraphs', '1. one\n2. two\n\nA paragraph.\n\n3. three\n4. four\n\n   inside four\n\n5. five\n\nend'],
	['fences in lists', '1. Run:\n\n   ```sh\n   echo hi\n\n   echo bye\n   ```\n\n2. Then:\n\n    ```ts\n    const a = 1;\n    ```\n\nend'],
	['fences', 'Look:\n\n```ts title="a.ts"\nconst a = "<b>";\n\n![x](/a.png)\n```\n\n~~~~\n~~~\n~~~~\n\n```sh\nls\n```\n\nend'],
	['an unclosed fence', 'Look:\n\nHere\n\n```py\nprint(1)\n\nprint(2)\n'],
	['tables', 'Lead\n\n| A | B |\n| - | -: |\n| 1 | `x` |\n| [l](/a) | 3 |\n\nafter\n\n| C |\n| - |\n\nend'],
	['tasks and quotes', '- [ ] open\n- [x] done\n\n> quote\nlazy\n>\n> - in quote\n\n> second\n\nend'],
	['media and file links', 'Here:\n\n![Pic](/api/generated-images/a.png)\n\n[Clip](/api/generated-videos/c.mp4)\n\n[page](/api/files/by-path?path=%2Fw%2Fr.txt)\n\nend'],
	['a page placed in the reply', 'Zero.\n\nOpen [it](/api/files/by-path?path=%2Fw%2Fr.html) now.\n\nAfter it.\n\nend'],
	['CRLF line endings', 'One.\r\n\r\n- a\r\n- b\r\n\r\nTwo.\r\n'],
	['a base64 blob split by a blank line', `One.\n\n"image_base64":\n\n"${'A'.repeat(120)}"\n\nend`],
	['a base64 blob that is the last block', `One.\n\n"image_base64":\n\n"${'A'.repeat(120)}"`],
	['a base64 blob in dumped JSON, twice', `Zero.\n\nOne.\n\n{\n  "image_base64": "${'A'.repeat(120)}",\n  "mime": "image/png"\n}\n\nTwo.\n\n- x "image_base64":"${'B'.repeat(110)}" y\n\nThree.\n\nend`],
	['base64 that is code or only a mention', `The \`image_base64\` field.\n\n\`\`\`json\n{"image_base64": "${'A'.repeat(120)}"}\n\`\`\`\n\n"image_base64": "short"\n\nend`],
	['trailing blank lines', 'One.\n\n- a\n- b \n\n\n'],
	['entities, breaks and emoji', 'a &amp; b &lt;i&gt;<br>c\n\n<br>\n\n\u00a0\u{1F600} é\n\nend']
];

describe('a streamed reply', () => {
	it.each(documents)('ends as the reply opened later: %s', async (_name, content) => {
		const expected = opened(content);
		for (const size of [5, 17, 64, 1000]) {
			const view = await stream(content, size);
			expect(markup(view), `chunks of ${size}`).toBe(expected);
			view.unmount();
		}
	}, 60_000);

	it('ends as the reply opened later when every document is one long reply', async () => {
		// Reference links and raw HTML end the splitting, so they come last.
		const late = /^(HTML|hostile|reference|a page|CRLF|a base64|a setext)/;
		const content = [...documents].sort((a, b) => +late.test(a[0]) - +late.test(b[0]))
			.filter(([name]) => !/^(CRLF|an unclosed|a page)/.test(name)).map(([, text]) => text).join('\n\n');
		const expected = opened(content);
		for (const size of [23, 211]) {
			const view = await stream(content, size);
			expect(markup(view), `chunks of ${size}`).toBe(expected);
			view.unmount();
		}
	}, 60_000);

	it.each(documents)('shows only sanitised markup, and the text so far, on the way: %s', async (_name, content) => {
		await stream(content, 9, (view, text) => {
			expect(prose(view).querySelector(FORBIDDEN), text).toBeNull();
			expect(shape(prose(view)), text).toBe(shownInFull(text));
		});
	}, 60_000);

	it('renders each settled block once and keeps its elements through the end', async () => {
		// A mention of the field a raw image comes in must not cost the kept blocks.
		const content = Array.from({ length: 30 }, (_, i) => `Paragraph ${i} with some \`image_base64\` in it.\n\n- item a\n- item b\n\n`).join('');
		const parse = vi.spyOn(markdown, 'renderChatMarkdown');
		let first: Element | null = null;
		const view = await stream(content, 11, (current) => {
			const p = prose(current).querySelector('p');
			// The first paragraph settles once a second block has started.
			if (!first && prose(current).querySelector('ul')) first = p;
			if (first) expect(p).toBe(first);
		});
		expect(prose(view).querySelector('p')).toBe(first);
		const settled = parse.mock.calls.filter(([, highlight]) => highlight).reduce((sum, [text]) => sum + text.length, 0);
		expect(settled).toBe(content.length);
		// Opening the chat again must not parse the reply either.
		parse.mockClear();
		view.unmount();
		show({ content, streaming: false });
		expect(parse).not.toHaveBeenCalled();
	});

	it('starts over from the first block whose text was rewritten', async () => {
		const view = show({ content: 'One.\n\nTwo.\n\nThree.\n\nFour', streaming: true });
		await view.rerender({ content: 'One.\n\n2.\n\nThree.\n\nFour more', streaming: true });
		expect(shape(prose(view))).toBe(shownInFull('One.\n\n2.\n\nThree.\n\nFour more'));
		await view.rerender({ content: 'Other', streaming: false });
		expect(markup(view)).toBe(opened('Other'));
	});

	// 0.3s alone; a whole shard on a busy runner took 19s and, twice, over 20s.
	const GRAMMAR_LOAD_MS = 60_000;
	it('highlights settled code once its grammar loads, in a list too', async () => {
		const content = 'Look:\n\n```rust\nlet a = 1;\n```\n\n1. In a list:\n\n    ```rust\n    let b = 2;\n    ```\n\nNext\n\nLast words here.';
		const view = show({ content: content.slice(0, -10), streaming: true });
		const lit = () => prose(view).querySelectorAll('.codeblock code span').length;
		expect(lit()).toBe(0);
		await vi.waitFor(() => expect(isHighlightReady('rust')).toBe(true), { timeout: GRAMMAR_LOAD_MS });
		await tick();
		expect(lit()).toBeGreaterThan(0);
		await view.rerender({ content, streaming: false });
		await tick();
		expect(markup(view)).toBe(opened(content));
		expect([...prose(view).querySelectorAll('.codeblock code')].every((code) => code.querySelector('span'))).toBe(true);
	}, 90_000);

	// Each test takes a language no other uses: a grammar loads once per file.
	const loaded = async (lang: string) => {
		await vi.waitFor(() => expect(isHighlightReady(lang)).toBe(true), { timeout: GRAMMAR_LOAD_MS });
		await tick();
	};

	it('replaces only the code block when its grammar loads after the end', async () => {
		const content = '# Title\n\n[Voice](/api/generated-audio/v.mp3)\n\nSome words.\n\n```sql\nselect 1;\n```';
		const view = await stream(content, 7);
		const kept = [...prose(view).querySelectorAll('h1, audio, p')];
		expect(kept).toHaveLength(3);
		expect(prose(view).querySelector('.codeblock code span')).toBeNull();
		await loaded('sql');
		expect(prose(view).querySelector('.codeblock code span')).not.toBeNull();
		expect([...prose(view).querySelectorAll('h1, audio, p')]).toEqual(kept);
		kept.forEach((el) => expect(el.isConnected).toBe(true));
		// The kept copy for reopening has the colours too, without another parse.
		const html = markup(view);
		const parse = vi.spyOn(markdown, 'renderChatMarkdown');
		view.unmount();
		expect(markup(show({ content, streaming: false }))).toBe(html);
		expect(parse).not.toHaveBeenCalled();
	}, 90_000);

	it.each([
		['go', true, '1. Run:\n\n    ```go\n    x := 1\n    ```\n'],
		['css', true, '> - quoted\n>\n>   ```css\n>   a { color: red }\n>   ```'],
		['yaml', false, 'Words.\n\n- ```yaml\n  a: 1\n  ```']
	])('highlights code whose only %s fence is nested, with no further text (streamed: %s)', async (lang, streamed, content) => {
		const view = streamed ? await stream(content, 6) : show({ content, streaming: false });
		expect(prose(view).querySelector('.codeblock')).not.toBeNull();
		expect(prose(view).querySelector('.codeblock code span')).toBeNull();
		await loaded(lang);
		expect(prose(view).querySelector('.codeblock code span')).not.toBeNull();
		const html = markup(view);
		view.unmount();
		expect(markup(show({ content, streaming: false }))).toBe(html);
	}, 90_000);

	const pictures = ['/api/generated-images/a1.png', '/api/generated-images/b1.png'];
	/** Streamed, with the gallery taking the pictures at the end of the reply and some time after it. */
	async function endsAsOpenedWithGallery(content: string) {
		const gallerySources = new Set(pictures);
		const expected = opened(content, gallerySources);
		for (const size of [9, 1000]) {
			finishedMessageCache.clear();
			for (const late of [false, true]) {
				const view = show({ content: content.slice(0, size), streaming: true });
				for (let n = size; n < content.length; n += size) await view.rerender({ content: content.slice(0, n + size), streaming: true });
				if (late) await view.rerender({ content, streaming: false });
				await view.rerender({ content, streaming: false, gallerySources });
				expect(markup(view), `chunks of ${size}, late: ${late}`).toBe(expected);
				view.unmount();
			}
			const again = show({ content, streaming: false, gallerySources });
			expect(markup(again), 'opened again').toBe(expected);
			again.unmount();
		}
	}

	// A hidden picture renders as nothing, so what follows it can end up first in
	// its piece, and the sanitiser drops a <title> that comes first (#1627).
	it.each([
		['a title', '<title style="display:block">Visible caption</title>\n\nEnd.'],
		['a template', '<template>x</template>\n\nEnd.'],
		['a comment and a title', '<!-- c -->\n\n<title>Caption</title>\n\nEnd.'],
		...documents
	])('ends as the reply opened later when the gallery takes the pictures before %s', async (_name, rest) => {
		await endsAsOpenedWithGallery(`# Heading\n\n${pictures.map((src) => `![p](${src})\n\n`).join('')}${rest}`);
	}, 60_000);

	// The sanitiser can drop the picture and leave its controls and caption, so
	// the markup on screen does not say that a hidden picture was in it.
	it.each([
		['a button', `View <button>![Pic](${pictures[0]}) Caption</button>`],
		['a link', `See <a href="/docs">![Pic](${pictures[0]}) Caption</a> here.`],
		['a summary', `<details><summary>\n\n![Pic](${pictures[0]}) Caption\n\n</summary>\n\nBody\n\n</details>`],
		['a table cell', `<table><tr><td>\n\n![Pic](${pictures[0]}) Caption\n\n</td></tr></table>`],
		['a cell of a markdown table', `| A | B |\n| - | - |\n| <button>![Pic](${pictures[0]}) Caption</button> | ![Pic](${pictures[1]}) |`]
	])('ends as the reply opened later when the gallery takes a picture inside %s', async (_name, raw) => {
		for (const content of [raw, `One.\n\n- two\n\n${raw}\n\nEnd.`]) await endsAsOpenedWithGallery(content);
	}, 60_000);

	it.each([9, 60, 1000])('replaces only the block whose picture the gallery takes when the reply ends (chunks of %s)', async (size) => {
		const image = '/api/generated-images/a.png';
		const content = `# Title\n\n[Voice](/api/generated-audio/v.mp3)\n\n![Pic](${image})\n\nSome words.\n\nLast words.`;
		const gallerySources = new Set([image]);
		const opened = show({ content, streaming: false, gallerySources });
		const expected = markup(opened);
		opened.unmount();
		const view = show({ content: content.slice(0, size), streaming: true });
		for (let n = size; n < content.length; n += size) await view.rerender({ content: content.slice(0, n + size), streaming: true });
		expect(prose(view).querySelector('img')).not.toBeNull();
		const kept = [...prose(view).querySelectorAll('h1, audio')];
		expect(kept).toHaveLength(2);
		await view.rerender({ content, streaming: false, gallerySources });
		expect([...prose(view).querySelectorAll('h1, audio')]).toEqual(kept);
		kept.forEach((el) => expect(el.isConnected).toBe(true));
		expect(markup(view)).toBe(expected);
	});

	it('keeps the other blocks when a page is placed in the reply at its end', async () => {
		const content = '# Title\n\n[Voice](/api/generated-audio/v.mp3)\n\nOpen [it](/api/files/by-path?path=%2Fw%2Fr.html).\n\nLast words.';
		const view = show({ content: content.slice(0, -3), streaming: true });
		const kept = [...prose(view).querySelectorAll('h1, audio')];
		expect(kept).toHaveLength(2);
		await view.rerender({ content, streaming: false });
		expect(prose(view).querySelector('.html-artifact')).not.toBeNull();
		kept.forEach((el) => expect(el.isConnected).toBe(true));
	});

	it('drops the buttons of a settled reply that streams again', async () => {
		const content = 'One.\n\n| A |\n| - |\n| 1 |\n\nTwo.\n\n';
		const view = show({ content, streaming: false });
		await tick();
		expect(prose(view).querySelector('.md-table-bar')).not.toBeNull();
		await view.rerender({ content: content + 'Three', streaming: true });
		await tick();
		expect(prose(view).querySelector('.md-table-bar')).toBeNull();
	});
});
