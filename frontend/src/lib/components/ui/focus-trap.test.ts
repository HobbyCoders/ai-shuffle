import { afterEach, describe, expect, it } from 'vitest';
import { focusableWithin } from './focus-trap';

afterEach(() => {
	document.body.innerHTML = '';
});

function mount(html: string): HTMLElement {
	const node = document.createElement('div');
	node.innerHTML = html;
	document.body.append(node);
	return node;
}

describe('focusableWithin', () => {
	it('counts audio and video with native controls as Tab stops', () => {
		const node = mount('<button>Close</button><video controls></video><audio controls></audio><video></video>');
		expect(focusableWithin(node).map((el) => el.tagName)).toEqual(['BUTTON', 'VIDEO', 'AUDIO']);
	});

	it('skips an element with no box of its own, which the browser never focuses', () => {
		const node = mount('<button>Close</button><button style="display: contents">Zoom</button>');
		expect(focusableWithin(node).map((el) => el.textContent)).toEqual(['Close']);
	});
});
