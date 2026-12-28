/** A prompt on the composer never takes text, or an Enter, meant for the message. */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { tick } from 'svelte';
import PermissionQueue from '../PermissionQueue.svelte';
import QuestionTray from './QuestionTray.svelte';
import { noteComposerTyping, TYPING_PAUSE_MS } from './prompt-focus';

const approval = { request_id: 'req-1', tool_name: 'Bash', tool_input: { command: 'ls' } };
const question = {
	request_id: 'q-1', tool_use_id: 't-1',
	questions: [{ question: 'Which colour?', header: 'Colour', multiSelect: false, options: [{ label: 'Teal', description: '' }] }]
};
let composer: HTMLTextAreaElement;
let later = 0;
const onRespond = vi.fn();
const panel = () => screen.getByRole('dialog');
const queue = (requests = [approval]) => render(PermissionQueue, { props: { requests, onRespond } });

beforeEach(() => {
	vi.useFakeTimers();
	onRespond.mockReset();
	composer = document.body.appendChild(document.createElement('textarea'));
	composer.dataset.composerEditor = '';
	composer.focus();
	// Every test's clock starts at zero: go past the last one's typing.
	vi.advanceTimersByTime((later += 60_000));
});
afterEach(() => {
	cleanup();
	vi.useRealTimers();
	document.body.innerHTML = '';
});

describe('an approval that arrives while the message box is in use', () => {
	it('leaves the focus there while it holds text, and Enter there approves nothing', async () => {
		composer.value = 'please also';
		queue();
		vi.advanceTimersByTime(5000);
		expect(document.activeElement).toBe(composer);
		await fireEvent.keyUp(composer, { key: 'o' });
		await fireEvent.keyDown(composer, { key: 'Enter' });
		await fireEvent.keyDown(composer, { key: 'Escape' });
		expect(onRespond).not.toHaveBeenCalled();
	});

	it('and so does a plan', async () => {
		composer.value = 'please also';
		queue([{ request_id: 'plan-1', tool_name: 'ExitPlanMode', tool_input: { plan: '1. Do it' } } as unknown as typeof approval]);
		vi.advanceTimersByTime(5000);
		expect(document.activeElement).toBe(composer);
		await fireEvent.keyDown(composer, { key: 'Enter' });
		await fireEvent.keyDown(composer, { key: 'Escape' });
		expect(onRespond).not.toHaveBeenCalled();
	});

	it('takes the focus once the box is empty and quiet, and only then its Enter counts', async () => {
		noteComposerTyping();
		queue();
		expect(document.activeElement).toBe(composer);
		vi.advanceTimersByTime(TYPING_PAUSE_MS - 1);
		expect(document.activeElement).toBe(composer);
		vi.advanceTimersByTime(300);
		expect(document.activeElement).toBe(panel());

		// An Enter on its way to the message box as the focus moves.
		await fireEvent.keyDown(panel(), { key: 'Enter' });
		expect(onRespond).not.toHaveBeenCalled();
		vi.advanceTimersByTime(500);
		await fireEvent.keyDown(panel(), { key: 'Enter' });
		expect(onRespond).toHaveBeenCalledWith(expect.objectContaining({ decision: 'allow' }));
	});

	it('keeps to the message box when the person clicks into it', async () => {
		noteComposerTyping();
		queue();
		await fireEvent.pointerDown(composer);
		vi.advanceTimersByTime(5000);
		expect(document.activeElement).toBe(composer);
	});

	it('never takes the focus out of another field', () => {
		const rename = document.body.appendChild(document.createElement('input'));
		rename.focus();
		queue();
		vi.advanceTimersByTime(5000);
		expect(document.activeElement).toBe(rename);
	});

	it('leaves a control the person went to by keyboard, and takes the focus from one they clicked', async () => {
		const button = document.body.appendChild(document.createElement('button'));
		// What Chromium answers for the two: jsdom has no keyboard to tell them apart.
		const visible = vi.spyOn(button, 'matches').mockImplementation((query) => query === ':focus-visible');
		button.focus();
		const view = queue();
		vi.advanceTimersByTime(5000);
		expect(document.activeElement).toBe(button);
		// Back in the empty message box, the prompt may have it.
		composer.focus();
		vi.advanceTimersByTime(300);
		expect(document.activeElement).toBe(panel());
		view.unmount();

		visible.mockReturnValue(false);
		button.focus();
		queue();
		expect(document.activeElement).toBe(panel());
	});

	it('holds to the same rule when the next request comes up', async () => {
		const view = queue([approval, { ...approval, request_id: 'req-2' }]);
		expect(document.activeElement).toBe(panel());
		composer.focus();
		composer.value = 'and';
		await view.rerender({ requests: [{ ...approval, request_id: 'req-2' }], onRespond });
		vi.advanceTimersByTime(5000);
		expect(document.activeElement).toBe(composer);
	});

	it('Allow All does not answer to an Enter within a moment of typing', async () => {
		queue([approval, { ...approval, request_id: 'req-2' }]);
		vi.advanceTimersByTime(600);
		const all = screen.getByRole('button', { name: 'Allow All' });
		all.focus();
		noteComposerTyping();
		expect(await fireEvent.keyDown(all, { key: 'Enter' })).toBe(false);
		await fireEvent.click(all, { detail: 0 });
		expect(onRespond).not.toHaveBeenCalled();
	});
});

describe('typing on a prompt', () => {
	it.each([['p', {}], ['?', { shiftKey: true }], ['v', { ctrlKey: true }], ['@', { ctrlKey: true, altKey: true, modifierAltGraph: true }]])(
		'%s goes to the message box', async (key, init) => {
			queue();
			await fireEvent.keyDown(panel(), { key, ...init });
			expect(document.activeElement).toBe(composer);
		});

	it.each([[' ', {}], ['Enter', {}], ['Escape', {}], ['Tab', {}], ['ArrowDown', {}], ['c', { ctrlKey: true }]])(
		'%s stays with the approval', async (key, init) => {
			queue();
			await fireEvent.keyDown(panel(), { key, ...init });
			expect(document.activeElement).toBe(panel());
		});

	it('brings the focus back once that message is sent', async () => {
		queue();
		await fireEvent.keyDown(panel(), { key: 'p' });
		composer.value = 'p';
		vi.advanceTimersByTime(5000);
		expect(document.activeElement).toBe(composer);
		composer.value = '';
		vi.advanceTimersByTime(300);
		expect(document.activeElement).toBe(panel());
	});

	it('leaves someone who went to the empty message box there', async () => {
		queue();
		composer.focus();
		vi.advanceTimersByTime(5000);
		expect(document.activeElement).toBe(composer);
	});

	it('goes to the message box from a question too, but not out of its own answer field', async () => {
		render(QuestionTray, { props: { requests: [question], onRespond } });
		expect(document.activeElement).toBe(composer);
		const field = screen.getByLabelText('Or write your own answer');
		field.focus();
		await fireEvent.keyDown(field, { key: 'b' });
		expect(document.activeElement).toBe(field);
		const option = screen.getByRole('radio', { name: 'Teal' });
		option.focus();
		await fireEvent.keyDown(option, { key: 'b' });
		expect(document.activeElement).toBe(composer);
	});
});

describe('when the question is answered', () => {
	const answer = async () => {
		const view = render(QuestionTray, { props: { requests: [question], onRespond } });
		screen.getByRole('radio', { name: 'Teal' }).focus();
		await view.rerender({ requests: [question], onRespond, sent: new Set(['q-1']) });
		await tick();
	};
	afterEach(() => { vi.unstubAllGlobals(); });

	it('the focus goes back to the message box', async () => {
		vi.stubGlobal('matchMedia', (query: string) => ({ matches: query === '(pointer: fine)' }));
		await answer();
		expect(document.activeElement).toBe(composer);
	});

	it('a touch screen keeps its keyboard down', async () => {
		vi.stubGlobal('matchMedia', () => ({ matches: false }));
		await answer();
		expect(document.activeElement).not.toBe(composer);
	});
});
