import { describe, expect, it } from 'vitest';
import {
	parseElementHit,
} from './inspect';

const rect = { x: 10, y: 20, width: 100, height: 40 };

describe('parseElementHit', () => {
	it('parses a full descriptor', () => {
		const el = parseElementHit({
			selector: '#cta',
			tag: 'button',
			id: 'cta',
			classes: ['btn'],
			rect,
			role: 'button',
			text: 'Get started',
			html: '<button id="cta">Get started</button>',
			attrs: { id: 'cta', type: 'submit' },
		});
		expect(el).not.toBeNull();
		expect(el!.selector).toBe('#cta');
		expect(el!.text).toBe('Get started');
		expect(el!.attrs).toEqual({ id: 'cta', type: 'submit' });
	});

	it('returns null for misses and malformed payloads', () => {
		expect(parseElementHit(null)).toBeNull();
		expect(parseElementHit('string')).toBeNull();
		expect(parseElementHit({ tag: 'div' })).toBeNull(); // no selector
		expect(parseElementHit({ selector: '#x', tag: 'div' })).toBeNull(); // no rect
		expect(parseElementHit({ selector: '#x', tag: 'div', rect: { x: NaN } })).toBeNull();
	});

	it('drops non-string classes and caps page-provided lengths', () => {
		const el = parseElementHit({
			selector: 'x'.repeat(1000),
			tag: 'div',
			id: null,
			classes: ['ok', 42, null, 'also-ok'],
			rect,
			html: 'h'.repeat(5000),
		});
		expect(el!.classes).toEqual(['ok', 'also-ok']);
		expect(el!.selector.length).toBe(500);
		expect(el!.html!.length).toBe(1000);
	});
});
