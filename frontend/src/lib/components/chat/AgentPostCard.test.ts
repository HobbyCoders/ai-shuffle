import { render } from '@testing-library/svelte';
import { describe, expect, it } from 'vitest';
import AgentPostCard from './AgentPostCard.svelte';
import type { ChatMessage } from '$lib/stores/types';

const card = (data: Record<string, unknown>) =>
	render(AgentPostCard, {
		message: { id: 'agent-post:p1', role: 'system', type: 'system', systemSubtype: 'agent_post', content: '', systemData: data } as ChatMessage
	});

describe('AgentPostCard', () => {
	it('shows the duty name and trigger as plain text, never Markdown or HTML', () => {
		const view = card({
			text: 'Done.', duty_name: '**Watch** [CI](https://evil.example)', trigger: '<img src=x onerror=alert(1)>',
			run_session_id: 'run-1'
		});
		const source = view.container.querySelector('.post-source')!;
		expect(source.querySelector('strong, img')).toBeNull();
		// The only link in the source line is the card's own "Show the work".
		expect([...source.querySelectorAll('a')].map((a) => a.textContent)).toEqual(['Show the work']);
		expect(source.textContent).toContain('**Watch** [CI](https://evil.example)');
		expect(source.textContent).toContain('<img src=x onerror=alert(1)>');
	});

	it('heads the morning brief with its title line as plain text, and no other post', () => {
		const brief = card({ text: 'Two things came in.', kind: 'brief', title: 'Morning brief, Wed 9 Dec <b>x</b>' });
		const title = brief.container.querySelector('.post-title')!;
		expect(title.textContent).toBe('Morning brief, Wed 9 Dec <b>x</b>');
		expect(title.querySelector('b')).toBeNull();
		// A title on an ordinary post (or a missing kind) is not shown.
		expect(card({ text: 'Done.', title: 'Morning brief, Wed 9 Dec' }).container.querySelector('.post-title')).toBeNull();
	});

	it('opens a link in the post text away from the app, and shows a disallowed one as text', () => {
		const view = card({ text: '[Run](https://ci.example/run) and [Log](/api/files/by-path?path=x)' });
		const links = [...view.container.querySelectorAll('.post-body a')];
		expect(links.map((a) => [a.textContent, a.getAttribute('target'), a.getAttribute('rel')]))
			.toEqual([['Run', '_blank', 'noopener noreferrer']]);
		expect(view.container.querySelector('.post-body')!.textContent).toContain('Log');
	});
});
