import { describe, expect, it, vi } from 'vitest';
import { agentPostCard, deepLinkFocus, focusAgentPost, validPostId } from './deep-link-focus';

function cards(...ids: string[]): HTMLElement {
	const root = document.createElement('div');
	for (const id of ids) {
		const card = document.createElement('div');
		card.setAttribute('data-agent-post', id);
		root.appendChild(card);
	}
	return root;
}

describe('deep link focus (#2261)', () => {
	it('keeps a well-formed post id with its chat, and nothing else', () => {
		expect(deepLinkFocus('?session=s1&focus=Ab_9-x', 's1')).toEqual({ sessionId: 's1', postId: 'Ab_9-x' });
		expect(deepLinkFocus('?session=s1', 's1')).toBeNull();
		expect(deepLinkFocus('?focus=abc', null)).toBeNull();
		// A task's progress line: its task id may hold . and :.
		expect(deepLinkFocus('?session=s1&focus=task-progress:build.v2:42', 's1')?.postId).toBe('task-progress:build.v2:42');
		// Anything that could reach a selector or markup is refused outright.
		for (const bad of ['"], *[x="', 'a b', 'a/b', 'a?b', 'a&b', 'a#b', '', 'x'.repeat(201)]) {
			expect(validPostId(bad)).toBe(false);
			expect(deepLinkFocus(`?focus=${encodeURIComponent(bad)}`, 's1')).toBeNull();
		}
	});

	it('finds the card by its exact attribute value', () => {
		const root = cards('abc', 'abcd', 'task-progress:abc');
		expect(agentPostCard(root, 'abc')?.getAttribute('data-agent-post')).toBe('abc');
		expect(agentPostCard(root, 'task-progress:abc')?.getAttribute('data-agent-post')).toBe('task-progress:abc');
		expect(agentPostCard(root, 'ab')).toBeNull();
		expect(agentPostCard(root, '"]')).toBeNull();
	});

	it('scrolls the card to the middle and rings it; false when it is not drawn', () => {
		const root = cards('p1');
		const card = root.firstElementChild as HTMLElement;
		const scroll = vi.fn();
		const animate = vi.fn();
		Object.assign(card, { scrollIntoView: scroll, animate });
		expect(focusAgentPost('p1', root)).toBe(true);
		expect(scroll).toHaveBeenCalledWith(expect.objectContaining({ block: 'center' }));
		expect(animate).toHaveBeenCalledOnce();
		expect(focusAgentPost('missing', root)).toBe(false);
		expect(scroll).toHaveBeenCalledOnce();
	});

	it('goes to the card in one step while a reply streams, whose rows would end an animation', () => {
		const root = cards('p1');
		const log = document.createElement('div');
		log.setAttribute('role', 'log');
		log.setAttribute('aria-busy', 'true');
		log.append(root);
		const scroll = vi.fn();
		Object.assign(root.firstElementChild!, { scrollIntoView: scroll, animate: vi.fn() });
		expect(focusAgentPost('p1', log)).toBe(true);
		expect(scroll).toHaveBeenCalledExactlyOnceWith({ block: 'center', behavior: 'auto' });
	});
});
