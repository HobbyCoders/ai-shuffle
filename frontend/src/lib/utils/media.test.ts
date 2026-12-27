/**
 * Tests for the shared media renderer (classification + markdown rewriting +
 * tool-result extraction) used by chat message cards.
 */

import { describe, it, expect } from 'vitest';
import {
	classifyMediaUrl,
	embedKind,
	clampRevealToMediaBoundary,
	toolResultMedia,
	filenameFromMediaUrl,
	mediaHtml,
	mediaFileLabel,
	toolResultMediaLabel
} from './media';
import { chatFileUrl } from './chat-files';
import { renderChatMarkdown } from './chat-markdown';
import { sanitizeHtml } from './sanitize';
import editResult from '../../../../tests/fixtures/media_edit_result.json';

// The chat reply's render: media markdown becomes players in marked's own
// image and link renderers (#1619).
const renderMedia = (text: string) => renderChatMarkdown(text, false, {});
const plain = (text: string) => renderChatMarkdown(text, false);

describe('classifyMediaUrl', () => {
	it('classifies the /api/generated-* serve routes', () => {
		expect(classifyMediaUrl('/api/generated-images/by-path?path=/w/x.png')).toBe('image');
		expect(classifyMediaUrl('/api/generated-videos/by-path?path=/w/x.mp4')).toBe('video');
		expect(classifyMediaUrl('/api/generated-audio/by-path?path=/w/x.wav')).toBe('audio');
	});

	it('classifies data: URIs', () => {
		expect(classifyMediaUrl('data:image/png;base64,AAAA')).toBe('image');
		expect(classifyMediaUrl('data:video/mp4;base64,AAAA')).toBe('video');
		expect(classifyMediaUrl('data:audio/mpeg;base64,AAAA')).toBe('audio');
	});

	it('classifies by file extension (external/direct + /api/files)', () => {
		expect(classifyMediaUrl('https://cdn.example.com/clip.webm')).toBe('video');
		expect(classifyMediaUrl('https://cdn.example.com/song.mp3?token=abc')).toBe('audio');
		expect(classifyMediaUrl('/api/files/by-path?path=%2Fwork%2Fart.webp')).toBe('image');
	});

	it('returns null for non-media URLs', () => {
		expect(classifyMediaUrl('/api/files/by-path?path=%2Fwork%2Freport.pdf')).toBeNull();
		expect(classifyMediaUrl('https://example.com/page')).toBeNull();
		expect(classifyMediaUrl('')).toBeNull();
	});
});

describe('embedKind (#1603)', () => {
	it('treats an artifact URL under the image sigil as a picture', () => {
		expect(embedKind('image', '/api/v1/artifacts/e0b8f9e9?session_id=s1')).toBe('image');
		expect(embedKind('image', 'https://w.example:8000/api/v1/artifacts/e0b8f9e9')).toBe('image');
		expect(embedKind('link', '/api/v1/artifacts/e0b8f9e9')).toBeNull();
		expect(embedKind('image', '/api/v1/artifacts/')).toBeNull();
	});
	it('reads the file type from the last path segment only', () => {
		// A worker-origin artifact URL names no type: the download gets a default name.
		expect(mediaHtml('image', 'https://w.example/api/v1/artifacts/abc')).toContain('download="generated-image.png"');
		expect(embedKind('link', '/work/v1.2/clip.mp4')).toBe('video');
		expect(embedKind('link', '/work/a.png')).toBeNull();
	});
});

describe('media markdown in the chat render', () => {
	it('rewrites image markdown into an <img> player with controls', () => {
		const out = renderMedia('![cat](/api/generated-images/by-path?path=/w/cat.png)');
		expect(out).toContain('<img');
		expect(out).toContain('media-zoomable');
		expect(out).toContain('media-expand-btn');
		expect(out).toContain('media-download-btn');
		expect(out).toContain('alt="cat"');
	});

	it('rewrites link-syntax video and audio into players', () => {
		const v = renderMedia('See [clip](/api/generated-videos/by-path?path=/w/c.mp4)');
		expect(v).toContain('<video');
		const a = renderMedia('Listen [theme](/api/generated-audio/by-path?path=/w/t.wav)');
		expect(a).toContain('<audio');
	});

	it('shows the title of an audio player as text', () => {
		const url = '/api/generated-audio/by-path?path=/w/fly%20high.mp3';
		const title = (markdown: string) => {
			const root = document.createElement('div');
			root.innerHTML = sanitizeHtml(renderMedia(markdown));
			expect(root.querySelector('audio')?.getAttribute('aria-label')).toBe(root.querySelector('.generated-audio-title')?.textContent);
			return root.querySelector('.generated-audio-title')?.textContent;
		};
		expect(title(`[Fly High (Screamo)](${url})`)).toBe('Fly High (Screamo)');
		expect(title(`![Fly High](${url})`)).toBe('Fly High');
		expect(title(`[**Fly** & \`High\` <3](${url})`)).toBe('Fly & High <3');
		expect(title(`[Rock &amp; Roll](${url})`)).toBe('Rock & Roll');
		expect(title(`![Rock &amp; Roll](${url})`)).toBe('Rock & Roll');
		expect(title(`[**mix of \`a.wav\`** \`&amp;\`](${url})`)).toBe('mix of a.wav &amp;');
		expect(title(`[*see ![cover](/x.png)*](${url})`)).toBe('see cover');
		expect(title(`[\\*Live\\* &lt;b&gt;](${url})`)).toBe('*Live* <b>');
		// No label: the file name still tells two players apart.
		expect(title(`![](${url})`)).toBe('fly high.mp3');
	});

	it('leaves non-media links and plain text untouched', () => {
		const md = 'Read [the docs](https://example.com/docs) and ![](nope.txt)';
		expect(renderMedia(md)).toBe(plain(md));
	});

	it('embeds by URL kind under the image sigil (![] = "embed this media")', () => {
		// A video URL written with ![] still embeds as a <video>, not a broken <img>.
		const out = renderMedia('![v](/api/generated-videos/by-path?path=/w/c.mp4)');
		expect(out).toContain('<video');
		expect(out).not.toContain('<img');
	});

	it('leaves plain image links (not ![]) as links, not embeds', () => {
		const md = 'Download [the chart](/api/files/by-path?path=%2Fwork%2Fchart.png)';
		expect(renderMedia(md)).toBe(plain(md));
	});

	it('collapses a raw base64 image blob instead of dumping it', () => {
		const blob = 'A'.repeat(200);
		const out = renderMedia(`prefix "image_base64":"${blob}" suffix`);
		expect(out).toContain('media-placeholder');
		expect(out).not.toContain(blob);
	});
});

describe('clampRevealToMediaBoundary', () => {
	const md = 'See ![cat](/api/generated-images/by-path?path=/w/cat.png) now';
	const tokenStart = md.indexOf('![');
	const tokenEnd = md.indexOf(')') + 1;

	it('pulls a reveal that lands mid-token back to the token start', () => {
		const mid = tokenStart + 10;
		expect(clampRevealToMediaBoundary(md, mid)).toBe(tokenStart);
	});

	it('leaves non-media links to type out normally', () => {
		const link = 'Read [the docs](https://example.com/docs) please';
		const mid = link.indexOf('[') + 6;
		expect(clampRevealToMediaBoundary(link, mid)).toBe(mid);
	});
});

describe('toolResultMedia', () => {
	const price = { currency: 'USD', unit: 'item', amount: '0.04', total: '0.04', status: 'estimated' };
	const choice = { source: 'openai', account: 'acct-1', model: 'gpt-image-1', worker: 'w-1' };
	// app/core/generation_resolver.py result("completed", …, result=output)
	const unified = (output: Record<string, unknown>) =>
		JSON.stringify({ status: 'completed', success: true, price, choice, result: output }, null, 2);
	const art = (hash: string, suffix = '') => `/api/v1/artifacts/${hash}${suffix}?session_id=s-1`;

	it('shows the saved 3D file once, not also fal’s expiring link to it', () => {
		const saved = '/api/files/by-path?path=%2Fw%2Fgenerated-models%2Fmodel.glb';
		const output = {
			success: true, output_url: saved, filename: 'model.glb', mime_type: 'model/gltf-binary',
			model_url: 'https://v3b.fal.media/files/x/model.glb', model_urls: { glb: 'https://v3b.fal.media/files/x/model.glb' }
		};
		expect(toolResultMedia(unified(output)).map((item) => item.src)).toEqual([saved]);
	});

	it('shows the file of a result the transcript cut off at 2000 characters', () => {
		const saved = '/api/files/by-path?path=%2Fw%2Fgenerated-models%2Fmodel.glb';
		const link = `https://v3b.fal.media/files/${'x'.repeat(300)}`;
		const output = {
			success: true, output_url: saved, filename: 'model.glb', mime_type: 'model/gltf-binary',
			model_url: link, model_urls: Object.fromEntries(['glb', 'fbx', 'obj', 'usdz', 'stl'].map((kind) => [kind, `${link}.${kind}`]))
		};
		const stored = JSON.stringify({ status: 'completed', success: true, price, choice, result: output }, null, 2).slice(0, 2000);
		expect(() => JSON.parse(stored)).toThrow();
		expect(toolResultMedia(stored)).toEqual([{ kind: 'file', src: saved, filename: 'model.glb' }]);
	});

	it('reads a cut-off list of files only as far as it is whole', () => {
		// What code that printed a result leaves of it: `file2` lost its note.
		const note = 'This file could not be saved here.';
		const files = ['/api/files/by-path?path=a.png', 'https://v3b.fal.media/1.png', 'https://v3b.fal.media/2.png'];
		const outputs = files.map((url, i) => ({ url, mime_type: 'image/png', ...(i ? { note } : {}) }));
		const whole = JSON.stringify({ status: 'completed', success: true, result: { success: true, image_url: files[0], outputs } }, null, 2);
		for (let end = whole.indexOf('"outputs"'); end < whole.length; end++) {
			const read = toolResultMedia(whole.slice(0, end));
			expect(read[0].src).toBe(files[0]);
			for (const item of read.slice(1)) expect(item.note, whole.slice(end - 40, end)).toBe(note);
			expect(read.length).toBe(1 + (whole.slice(0, end).match(/note.*\n\s*\}/g) ?? []).length);
		}
	});

	it('shows nothing for a job that is still running', () => {
		const running = { status: 'submitted', success: null, price, choice, job: { job_id: 'j', file_links: ['https://v3b.fal.media/x.glb'] } };
		expect(toolResultMedia(JSON.stringify(running))).toEqual([]);
	});

	it('reads the player from an edit whose source was inline audio', () => {
		// Written by tests/core/test_media_edit_spend_gate.py from a 64 KiB data: URI.
		expect(toolResultMedia(JSON.stringify(editResult, null, 2))).toEqual([
			{ kind: 'audio', src: '/api/generated-audio/by-path?path=out.wav', filename: 'out.wav' }
		]);
	});

	it('reads the old top-level shape for every kind', () => {
		expect(toolResultMedia('{"success":true,"image_url":"/w/a.png","filename":"a.png"}')).toEqual([
			{ kind: 'image', src: '/w/a.png', filename: 'a.png' }
		]);
		expect(toolResultMedia('{"success":true,"video_url":"/w/v.mp4"}')).toEqual([{ kind: 'video', src: '/w/v.mp4', filename: undefined }]);
		expect(toolResultMedia('{"success":true,"audio_url":"/w/t.wav"}')[0].kind).toBe('audio');
		expect(toolResultMedia('{"success":true,"audio_base64":"AAAA","mime_type":"audio/wav"}')[0].src).toBe('data:audio/wav;base64,AAAA');
		expect(toolResultMedia('{"success":true,"file_url":"/w/report.pdf","filename":"report.pdf"}')).toEqual([
			{ kind: 'file', src: '/w/report.pdf', filename: 'report.pdf' }
		]);
		// Old 3D results name a GLB.
		expect(toolResultMedia('{"success":true,"status":"SUCCEEDED","model_url":"https://cdn.example.com/m.glb"}')[0].kind).toBe('file');
	});

	it('reads the unified nested image result from native accounts, with every image', () => {
		// generation_sources.execute_local, native image routes.
		const items = toolResultMedia(unified({
			success: true, image_url: art('h1'), images: [{ image_url: art('h1') }, { image_url: art('h2') }], warning: null
		}));
		expect(items).toEqual([
			{ kind: 'image', src: art('h1'), filename: undefined },
			{ kind: 'image', src: art('h2'), filename: undefined }
		]);
	});

	it('reads the unified nested fal result: kind key, output_url and outputs list', () => {
		// generation_sources._artifact_result
		const image = toolResultMedia(unified({
			success: true, image_url: art('a'), output_url: art('a'), outputs: [{ url: art('a') }, { url: art('b') }]
		}));
		expect(image.map((i) => [i.kind, i.src])).toEqual([['image', art('a')], ['image', art('b')]]);

		const video = toolResultMedia(unified({
			success: true, video_url: art('v', '/video.mp4'), output_url: art('v', '/video.mp4'), outputs: [{ url: art('v', '/video.mp4') }]
		}));
		expect(video).toEqual([{ kind: 'video', src: art('v', '/video.mp4'), filename: undefined }]);

		const audio = toolResultMedia(unified({ success: true, audio_url: art('t'), output_url: art('t'), outputs: [{ url: art('t') }] }));
		expect(audio.map((i) => i.kind)).toEqual(['audio']);

		const model = toolResultMedia(unified({ success: true, output_url: art('m'), outputs: [{ url: art('m') }] }));
		expect(model).toEqual([{ kind: 'file', src: art('m'), filename: undefined }]);
	});

	it('links to the whole of a reply the row shows only the start of', () => {
		const reply = { kind: 'file', src: art('r'), filename: 'reply.json', label: 'Full reply', extra: true };
		const cut = { success: true, data: 'word word', data_url: art('r'), data_truncated: true };
		expect(toolResultMedia(unified(cut))).toEqual([reply]);
		expect(toolResultMediaLabel(toolResultMedia(unified(cut)))).toBe('');
		expect(mediaFileLabel(toolResultMedia(unified(cut))[0])).toBe('Full reply (JSON)');
		expect(toolResultMedia(unified({ ...cut, audio_url: art('t') })).map((i) => i.src)).toEqual([art('t'), art('r')]);
		expect(toolResultMedia(unified({ ...cut, data_truncated: undefined }))).toEqual([]);
		expect(toolResultMedia(unified({ ...cut, data_url: 'javascript:alert(1)' }))).toEqual([]);
	});

	it('shows nothing for a call that made nothing', () => {
		const envelope = (status: string, extra: Record<string, unknown> = {}) =>
			JSON.stringify({ status, success: false, price, ...extra });
		expect(toolResultMedia(envelope('refused', { reason: 'image_provider_restricted', error: 'no' }))).toEqual([]);
		expect(toolResultMedia(envelope('skipped', { reason: 'needs_confirmation', choice }))).toEqual([]);
		expect(toolResultMedia(envelope('needs-confirmation', { confirmation_token: 't', retry: { confirmed: true } }))).toEqual([]);
		expect(toolResultMedia(envelope('choose', { options: [] }))).toEqual([]);
		// A failed run keeps the backend's output under `result`.
		expect(toolResultMedia(envelope('failed', { result: { success: false, image_url: '/w/x.png' } }))).toEqual([]);
		// Even a stray success flag on a non-completed envelope, or a failed inner result.
		expect(toolResultMedia(JSON.stringify({ status: 'skipped', success: true, result: { success: true, image_url: '/w/x.png' } }))).toEqual([]);
		expect(toolResultMedia(JSON.stringify({ status: 'completed', success: true, result: { success: false, image_url: '/w/x.png' } }))).toEqual([]);
		// Discovery is "successful" but is not media.
		expect(toolResultMedia(JSON.stringify({ status: 'catalog', success: true, price, options: [{ model: 'm' }] }))).toEqual([]);
		expect(toolResultMedia('{"success":false,"error":"denied","image_url":"/w/x.png"}')).toEqual([]);
		expect(toolResultMedia('not json')).toEqual([]);
		expect(toolResultMedia(undefined)).toEqual([]);
	});

	it('drops sources that are not safe to render', () => {
		expect(toolResultMedia('{"success":true,"image_url":"javascript:alert(1)"}')).toEqual([]);
		expect(toolResultMedia('{"success":true,"file_url":"//evil.example/x"}')).toEqual([]);
	});
});

describe('mediaHtml', () => {
	it('escapes attribute values to prevent breakout', () => {
		const html = mediaHtml('image', '/api/generated-images/by-path?path=/w/x.png', 'a"><script>');
		expect(html).not.toContain('"><script>');
		expect(html).toContain('&quot;');
	});
});

describe('session-routed media download names', () => {
	const name = 'a & b (新)+1.mp4';
	const byPath = `/api/generated-videos/by-path?path=${encodeURIComponent(`/work/generated-videos/${name}`)}`;
	const byName = `/api/generated-videos/${encodeURIComponent(name)}`;

	it.each([byPath, byName])('keeps the original filename once %s is routed to the session owner', (raw) => {
		expect(filenameFromMediaUrl(raw)).toBe(name);
		const routed = chatFileUrl(raw, 'remote-chat');
		expect(new URL(routed, 'https://viewer').searchParams.get('session_id')).toBe('remote-chat');
		expect(filenameFromMediaUrl(routed)).toBe(name);
		expect(filenameFromMediaUrl(`https://worker${routed}`)).toBe(name);
	});

	it('treats a plus in a query path as the space the server decodes it to', () => {
		expect(filenameFromMediaUrl('/api/generated-images/by-path?path=%2Fw%2Fmy+shot.png&session_id=c')).toBe('my shot.png');
	});
});
