import { afterEach, describe, expect, it } from 'vitest';
import { focusableWithin, focusTrap } from './focus-trap';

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

describe('focusTrap', () => {
	const flush = () => new Promise<void>((resolve) => setTimeout(resolve, 0));
	const traps: Array<{ destroy(): void }> = [];
	afterEach(() => {
		while (traps.length) traps.pop()!.destroy();
	});

	function dialog(html: string, options?: Parameters<typeof focusTrap>[1]) {
		const node = mount(html);
		node.tabIndex = -1;
		traps.push(focusTrap(node, options));
		return node;
	}

	it('falls back to the first Tab stop when the initial element cannot take focus', async () => {
		const node = dialog('<input id="name" disabled><button>Save</button>', { initial: '#name' });
		await flush();
		expect(document.activeElement?.textContent).toBe('Save');
		expect(node.contains(document.activeElement)).toBe(true);
	});

	it('puts focus back on the dialog when the focused control is removed', async () => {
		const node = dialog('<button id="remove">Remove</button><button>Save</button>');
		await flush();
		const remove = node.querySelector<HTMLButtonElement>('#remove')!;
		remove.focus();
		remove.remove();
		await flush();
		expect(document.activeElement).toBe(node);
	});

	it('leaves that to the innermost dialog when two are open', async () => {
		const outer = dialog('<button>Outer</button>');
		const inner = dialog('<button id="gone">Inner</button><button>Stay</button>');
		await flush();
		inner.querySelector<HTMLButtonElement>('#gone')!.focus();
		outer.append(document.createElement('span'));
		inner.querySelector('#gone')!.remove();
		await flush();
		expect(document.activeElement).toBe(inner);
	});
});
