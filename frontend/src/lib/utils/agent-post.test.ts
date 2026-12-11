import { describe, expect, it } from 'vitest';
import { agentPostView, isAgentPost } from './agent-post';
import { renderUntrustedMarkdown, untrustedHref } from './chat-markdown';
import { sanitizeHtml } from './sanitize';

const view = (data: Record<string, unknown>, content = '') => agentPostView({ content, systemData: data });

describe('agentPostView', () => {
	it('builds the source line in order: duty, trigger, duration, cost', () => {
		const v = view({
			text: 'Main is red.', duty_name: 'Watch CI', trigger: 'CI failed on main',
			duration_ms: 134_000, cost_usd: 0.042, run_session_id: 'run-1'
		});
		expect(v).toEqual({ text: 'Main is red.', source: ['Watch CI', 'CI failed on main', '2m 14s', '$0.042'], runSessionId: 'run-1', title: null, progress: null, files: [] });
	});

	it('leaves out what is missing, never a placeholder', () => {
		const v = view({ text: 'Done.', duty_name: null, trigger: '  ', duration_ms: null, cost_usd: 0, run_session_id: null });
		expect(v).toEqual({ text: 'Done.', source: [], runSessionId: null, title: null, progress: null, files: [] });
	});

	it('gives only the morning brief its title line', () => {
		expect(view({ text: 'Good morning.', kind: 'brief', title: 'Morning brief, Wed 9 Dec' }).title).toBe('Morning brief, Wed 9 Dec');
		expect(view({ text: 'Done.', title: 'Morning brief, Wed 9 Dec' }).title).toBeNull();
		expect(view({ text: 'Good morning.', kind: 'brief', title: '  ' }).title).toBeNull();
	});

	it('leaves out a duration that would read 0s and a non-number cost', () => {
		expect(view({ text: 'x', duration_ms: 200, cost_usd: 'abc' }).source).toEqual([]);
	});

	it('falls back to the message content for the text', () => {
		expect(view({}, 'From content').text).toBe('From content');
	});

	it('reads a progress line: done and the time it was updated, only for kind progress', () => {
		expect(view({ text: 'Step 2 of 5', kind: 'progress', done: false, updated_at: '2026-12-09T19:14:00+00:00' }).progress)
			.toEqual({ done: false, updatedAt: '2026-12-09T19:14:00+00:00' });
		expect(view({ text: 'Done', kind: 'progress', done: true, updated_at: 'not a time' }).progress)
			.toEqual({ done: true, updatedAt: null });
		expect(view({ text: 'Done', kind: 'progress', done: 'yes' }).progress).toEqual({ done: false, updatedAt: null });
		expect(view({ text: 'x', done: true, updated_at: '2026-12-09T19:14:00+00:00' }).progress).toBeNull();
	});

	it('links each file to the artifact route scoped to the conversation, dropping malformed entries', () => {
		const hash = 'a'.repeat(64);
		const files = view({
			text: 'x', session_id: 'chat 1',
			files: [
				{ hash, name: '<b>q3</b>.csv', size: 1536, mime: 'text/csv' },
				{ hash: '../../etc/passwd', name: 'bad' },
				{ hash: 'B'.repeat(64), name: 'upper' },
				null,
				{ hash: 'b'.repeat(64), name: '  ', size: -1 }
			]
		}).files;
		expect(files).toEqual([
			{ hash, name: '<b>q3</b>.csv', size: 1536, href: `/api/v1/artifacts/${hash}?session_id=chat%201` },
			{ hash: 'b'.repeat(64), name: 'file', size: null, href: `/api/v1/artifacts/${'b'.repeat(64)}?session_id=chat%201` }
		]);
		const many = Array.from({ length: 7 }, (_, i) => ({ hash: String(i).repeat(64), name: `f${i}` }));
		expect(view({ text: 'x', files: many }).files).toHaveLength(5);
		expect(view({ text: 'x', files: 'nope' }).files).toEqual([]);
	});

	it('recognises the subtype', () => {
		expect(isAgentPost({ type: 'system', systemSubtype: 'agent_post' })).toBe(true);
		expect(isAgentPost({ type: 'system', systemSubtype: 'info' })).toBe(false);
		expect(isAgentPost({ type: 'text', systemSubtype: 'agent_post' })).toBe(false);
	});
});

describe('renderUntrustedMarkdown', () => {
	const render = (text: string) => sanitizeHtml(renderUntrustedMarkdown(text));

	it('renders markdown as assistant prose does', () => {
		const html = render('**Main** is red: [run](https://ci.example/run/1)\n\n- one\n- two');
		expect(html).toContain('<strong>Main</strong>');
		expect(html).toContain('<a href="https://ci.example/run/1" target="_blank" rel="noopener noreferrer">run</a>');
		expect(html).toContain('<li>one</li>');
	});

	const anchors = (html: string) => {
		const box = document.createElement('div');
		box.innerHTML = html;
		return [...box.querySelectorAll('a')].map((a) => ({ href: a.getAttribute('href'), target: a.target, rel: a.rel, text: a.textContent }));
	};

	it.each([
		['https', '[Run](https://ci.example/run/1)', 'https://ci.example/run/1'],
		['http', '[Run](http://ci.example/run)', 'http://ci.example/run'],
		['mailto', '[Mail me](mailto:ops@example.com)', 'mailto:ops@example.com'],
		['autolink', '<https://ci.example/a>', 'https://ci.example/a'],
		['bare URL', 'see https://ci.example/b now', 'https://ci.example/b'],
		['reference', '[Run][r]\n\n[r]: https://ci.example/ref', 'https://ci.example/ref']
	])('links a %s address, opened away from the app', (_, text, href) => {
		const links = anchors(render(text));
		expect(links).toHaveLength(1);
		expect(links[0]).toMatchObject({ href, target: '_blank', rel: 'noopener noreferrer' });
	});

	it.each([
		['data:', '[Invoice](data:text/html;base64,PHNjcmlwdD4=)', 'Invoice'],
		['data: autolink', '<data:text/html,hi>', 'data:text/html,hi'],
		['javascript:', '[Click](javascript:alert(1))', 'Click'],
		['blob:', '[File](blob:https://app.example/1234)', 'File'],
		['vbscript:', '[x](vbscript:msgbox)', 'x'],
		['app-relative /api', '[Log](/api/files/by-path?path=%2Fetc%2Fpasswd)', 'Log'],
		['relative', '[Log](logs/today.txt)', 'Log'],
		['protocol-relative', '[Verify](//evil.example/login)', 'Verify'],
		['scheme with a tab', '[Pay](java\tscript:alert(1))', 'Pay'],
		['entity-encoded tab', '[Pay](java&#9;script:alert(1))', 'Pay'],
		['entity-encoded newline in https', '[Pay](ht&#10;tps://evil.example)', 'Pay'],
		['leading space-like control', '[Pay](&#1;https://evil.example)', 'Pay'],
		['scheme-only http', '[Pay](http:evil.example)', 'Pay'],
		['reference to data:', '[Doc][d]\n\n[d]: data:text/html,hi', 'Doc'],
		['autolinked ftp', '<ftp://files.example/x>', 'ftp://files.example/x']
	])('renders a %s link as its text alone', (_, text, shown) => {
		const html = render(text);
		expect(anchors(html)).toEqual([]);
		expect(html).toContain(shown);
	});

	it('accepts only plain web and mail addresses', () => {
		expect(untrustedHref('https://ci.example/x')).toBe('https://ci.example/x');
		expect(untrustedHref('MAILTO:a@example.com')).toBe('mailto:a@example.com');
		for (const href of ['', ' https://x.example', 'https://x.example/a b', 'https://\u0000x.example', 'https:///path', 'https://\\evil.example', 'https://@evil.example',
			'//x.example', '/api/files', 'data:text/html,x', 'javascript:alert(1)', 'http:x.example']) {
			expect(untrustedHref(href), JSON.stringify(href)).toBeNull();
		}
	});

	it('registers no table export for a post', () => {
		const html = render('| a | b |\n| - | - |\n| 1 | 2 |');
		expect(html).toContain('<table');
		expect(html).not.toContain('data-table-id');
	});

	it('leaves ordinary chat links as they were', async () => {
		const { renderChatMarkdown } = await import('./chat-markdown');
		const html = renderChatMarkdown('[Log](/api/files/by-path?path=x) [Run](https://ci.example/run)', true);
		expect(html).toContain('href="/api/files/by-path?path=x"');
		expect(html).not.toContain('target="_blank"');
	});

	it('shows raw HTML as text', () => {
		const html = render('Hi <b onclick="x()">there</b>\n\n<div style="position:fixed">overlay</div>');
		expect(html).not.toContain('<b');
		expect(html).not.toContain('<div style');
		expect(html).toContain('&lt;b onclick="x()"&gt;there&lt;/b&gt;');
	});

	it('loads no image, remote or inline', () => {
		const html = render('![tracking pixel](https://tracker.example/p.gif) and ![x](data:image/png;base64,AAAA)');
		expect(html).not.toContain('<img');
		expect(html).toContain('tracking pixel');
	});

	it('gives code blocks no terminal buttons', () => {
		const html = render('```bash\nrm -rf /tmp/x\n```');
		expect(html).toContain('rm -rf /tmp/x');
		expect(html).not.toContain('code-run-btn');
	});

	it('leaves the ordinary renderer as it was', async () => {
		const { renderChatMarkdown } = await import('./chat-markdown');
		expect(renderChatMarkdown('<b>x</b> ![a](https://e.example/a.png)', true)).toContain('<b>x</b>');
		expect(renderChatMarkdown('![a](https://e.example/a.png)', true)).toContain('<img');
	});
});
