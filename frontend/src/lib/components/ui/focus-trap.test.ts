import { afterEach, describe, expect, it } from 'vitest';
import { focusTrap } from './focus-trap';

afterEach(() => {
	document.body.innerHTML = '';
});

function mount(html: string): HTMLElement {
	const node = document.createElement('div');
	node.innerHTML = html;
	document.body.append(node);
	return node;
}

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

	it('puts focus back on the dialog when the focused control is removed', async () => {
		const node = dialog('<button id="remove">Remove</button><button>Save</button>');
		await flush();
		const remove = node.querySelector<HTMLButtonElement>('#remove')!;
		remove.focus();
		remove.remove();
		await flush();
		expect(document.activeElement).toBe(node);
	});

	it('recovers in the earlier dialog when focus was there and a later one is also open', async () => {
		const gallery = dialog('<button id="fit">Fit</button><button>Close</button>');
		await flush();
		const prompt = dialog('<button>Allow</button>');
		await flush();
		expect(prompt.contains(document.activeElement)).toBe(true);
		const fit = gallery.querySelector<HTMLButtonElement>('#fit')!;
		fit.focus();
		fit.remove();
		await flush();
		expect(document.activeElement).toBe(gallery);
	});
});
