/**
 * The prompts the phone's composer grows to hold (#1816): permission and
 * one-shot access approvals answered by sliding to approve or by Deny and
 * Approve; how long the answer lasts (Once, This chat, Always) behind one word
 * when the server offers it; questions as plain rows or a typed answer; "1 of
 * N" cycling.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import MobilePromptDock from './MobilePromptDock.svelte';
import { vaultSummary } from '$lib/stores/vault';
import { clearSentQuestions, markQuestionSent, unmarkQuestionSent } from '$lib/stores/session/sent-questions';

afterEach(() => {
	cleanup();
	vaultSummary.set(null);
});

const ALL_SCOPES = ['none', 'session', 'profile'];
const bash = { request_id: 'p1', tool_name: 'Bash', tool_input: { command: 'cd desktop && npm run dist:linux' }, remember_scopes: ALL_SCOPES };
const edit = { request_id: 'p2', tool_name: 'Edit', tool_input: { file_path: 'docs/install/linux.md' } };
const question = {
	request_id: 'q1', tool_use_id: 'tu1',
	questions: [{ question: 'Which install format should the guide lead with?', header: 'Format', multiSelect: false,
		options: [{ label: 'AppImage', description: 'Recommended' }, { label: '.deb package', description: '' }] }]
};

function renderDock(overrides: Record<string, unknown> = {}) {
	const onPermission = vi.fn();
	const onQuestion = vi.fn();
	const view = render(MobilePromptDock, { props: {
		sessionId: 's1', permissions: [bash], questions: [], working: true, connected: true, onPermission, onQuestion, ...overrides
	} });
	return { ...view, onPermission, onQuestion };
}

/** Wait out the arming delay that keeps a stray tap from answering. */
const armed = () => new Promise((resolve) => setTimeout(resolve, 350));

/** How long the answer lasts is one word; the choices open from it. */
const openScope = () => fireEvent.click(screen.getByRole('button', { name: /^Remember this answer/ }));
const pickScope = async (name: string) => {
	await openScope();
	await fireEvent.click(screen.getByRole('radio', { name }));
};

async function slide(dx: number) {
	const knob = screen.getByRole('slider');
	await fireEvent.pointerDown(knob, { pointerId: 3, button: 0, clientX: 200, clientY: 10 });
	await fireEvent.pointerMove(knob, { pointerId: 3, clientX: 200 + dx / 2, clientY: 10 });
	await fireEvent.pointerMove(knob, { pointerId: 3, clientX: 200 + dx, clientY: 10 });
	await fireEvent.pointerUp(knob, { pointerId: 3, clientX: 200 + dx, clientY: 10 });
}

describe('permission prompt', () => {
	it('approves nothing while disconnected and says why', async () => {
		const { onPermission } = renderDock({ connected: false });
		await armed();
		await slide(300);
		const deny = screen.getByRole<HTMLButtonElement>('button', { name: 'Deny' });
		expect(deny.disabled).toBe(true);
		await fireEvent.click(deny);
		expect(onPermission).not.toHaveBeenCalled();
		expect(screen.getByText('Reconnect to answer')).toBeTruthy();
		expect(screen.queryByText('Approved')).toBeNull();
	});

	it('never says Approved for an answer that was not sent, and takes it again', async () => {
		const onPermission = vi.fn((): boolean => false);
		renderDock({ onPermission });
		await armed();
		await slide(300);
		expect(onPermission).toHaveBeenCalledOnce();
		expect(screen.queryByText('Approved')).toBeNull();
		await slide(300);
		expect(onPermission).toHaveBeenCalledTimes(2);
	});

	it('shows what runs above the composer, and the lasting answers behind one word', async () => {
		renderDock();
		const dock = screen.getByRole('region', { name: 'Waiting on you' });
		expect(within(dock).getByText('Bash')).toBeTruthy();
		expect(dock.querySelector('.cmd')?.textContent).toContain('cd desktop && npm run dist:linux');
		expect(screen.queryByRole('radiogroup')).toBeNull();
		expect(screen.getByRole('button', { name: /^Remember this answer/ }).textContent?.trim()).toBe('Once');
		await openScope();
		const group = within(dock).getByRole('radiogroup', { name: 'Remember this answer' });
		expect(within(group).getAllByRole('radio').map((r) => r.textContent?.trim())).toEqual(['Once', 'This chat', 'Always']);
		expect(within(group).getByRole('radio', { name: 'Just this once' }).getAttribute('aria-checked')).toBe('true');
	});

	it('holds what is asked apart from the answer, so on its side the phone scrolls one and keeps the other', () => {
		const { container } = renderDock();
		const [asked, answer] = [...container.querySelector('.prompt')!.children];
		expect(asked.querySelector('.p-headline')).toBeTruthy();
		expect(asked.querySelector('.cmd')?.textContent).toContain('npm run dist:linux');
		expect(within(answer as HTMLElement).getByRole('button', { name: /^Remember this answer/ })).toBeTruthy();
		expect(within(answer as HTMLElement).getByRole('slider')).toBeTruthy();
	});

	it('approves when the knob is slid right', async () => {
		const { onPermission } = renderDock();
		await slide(160);
		expect(onPermission).toHaveBeenCalledExactlyOnceWith({ request_id: 'p1', decision: 'allow', remember: 'none' });
		expect(await screen.findByRole('status')).toBeTruthy();
	});

	it('approves a watch with the whole scope it showed as its headline', async () => {
		const scope = 'When a CI run on branch "release" in example/project fails, tell you about it.';
		const watch = {
			request_id: 'w1', tool_name: 'ConfirmWatch', tool_input: { description: 'CI on main' },
			title: scope, description: `${scope} The agent calls this "CI on main".`
		};
		const { onPermission } = renderDock({ permissions: [watch] });
		expect(document.querySelector('.p-headline')?.textContent?.trim()).toBe(scope);
		await slide(160);
		expect(onPermission).toHaveBeenCalledExactlyOnceWith({ request_id: 'w1', decision: 'allow', remember: 'none', shown_scope: scope });
	});

	it('answers once: a second slide on the same request does nothing', async () => {
		const { onPermission } = renderDock();
		await slide(160);
		await waitFor(() => expect(screen.queryByRole('slider')).toBeNull());
		expect(onPermission).toHaveBeenCalledOnce();
	});

	it('holds back a tap that lands as the prompt appears, then approves for good with Always', async () => {
		const { onPermission } = renderDock();
		await fireEvent.click(screen.getByRole('button', { name: /Approve/ }));
		expect(onPermission).not.toHaveBeenCalled();
		await armed();
		await pickScope('Always for this agent');
		// The buttons and the note say the answer is kept for good.
		expect(screen.getByText(/Permanent\. Covers every Bash call this agent makes/)).toBeTruthy();
		await fireEvent.click(screen.getByRole('button', { name: /Always allow/ }));
		expect(onPermission).toHaveBeenCalledExactlyOnceWith({ request_id: 'p1', decision: 'allow', remember: 'profile' });
	});

	it('denies for the rest of the chat with This chat', async () => {
		const { onPermission } = renderDock();
		await armed();
		await pickScope('This chat until it goes idle');
		expect(screen.getByText(/until it goes idle or the worker restarts/)).toBeTruthy();
		await fireEvent.click(screen.getByRole('button', { name: /Deny in this chat/ }));
		expect(onPermission).toHaveBeenCalledExactlyOnceWith({ request_id: 'p1', decision: 'deny', remember: 'session' });
	});

	it('a live card starts one-shot until the pending refresh lists its scopes', async () => {
		const { remember_scopes: _drop, ...live } = bash;
		const view = renderDock({ permissions: [live] });
		expect(screen.queryByRole('button', { name: /^Remember this answer/ })).toBeNull();
		await view.rerender({ permissions: [bash] });
		expect(screen.getByRole('button', { name: /^Remember this answer/ })).toBeTruthy();
	});

	it('shows a refused answer plainly and takes another answer', async () => {
		const view = renderDock();
		const { onPermission } = view;
		await armed();
		await pickScope('Always for this agent');
		await fireEvent.click(screen.getByRole('button', { name: /Always allow/ }));
		await view.rerender({ permissions: [{ ...bash, remember_scopes: ['none', 'session'], answer_error: 'Pick again.' }] });
		expect((await screen.findByRole('alert')).textContent).toBe('Pick again.');
		await fireEvent.click(screen.getByRole('button', { name: /Approve/ }));
		expect(onPermission).toHaveBeenLastCalledWith({ request_id: 'p1', decision: 'allow', remember: 'none' });
		expect(onPermission).toHaveBeenCalledTimes(2);
	});

	it('offers only the lifetimes the server lists', async () => {
		renderDock({ permissions: [{ ...bash, remember_scopes: ['none', 'session'] }] });
		await openScope();
		expect(screen.getAllByRole('radio').map((r) => r.textContent?.trim())).toEqual(['Once', 'This chat']);
	});

	it('drops a slide when another request takes its place before the finger lifts', async () => {
		const { onPermission, rerender } = renderDock({ permissions: [bash, edit] });
		const knob = screen.getByRole('slider');
		await fireEvent.pointerDown(knob, { pointerId: 3, button: 0, clientX: 200, clientY: 10 });
		await fireEvent.pointerMove(knob, { pointerId: 3, clientX: 360, clientY: 10 });
		// Answered on another device: the next request is on show, under the finger.
		await rerender({ permissions: [edit] });
		expect(document.querySelector('.p-headline')?.textContent).toMatch(/edit|linux\.md/i);
		for (const node of [knob, screen.getByRole('slider')]) {
			await fireEvent.pointerUp(node, { pointerId: 3, clientX: 360, clientY: 10 });
		}
		expect(onPermission).not.toHaveBeenCalled();
		await slide(160);
		expect(onPermission).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ request_id: 'p2', decision: 'allow' }));
	});

	it('starts the next request at Once', async () => {
		const { onPermission } = renderDock({ permissions: [bash, { ...edit, remember_scopes: ALL_SCOPES }] });
		await armed();
		await pickScope('Always for this agent');
		await fireEvent.click(screen.getByRole('button', { name: '1 of 2. Show the next request' }));
		expect(screen.getByRole('button', { name: /^Remember this answer/ }).textContent?.trim()).toBe('Once');
		await armed();
		await fireEvent.click(screen.getByRole('button', { name: /Approve/ }));
		expect(onPermission).toHaveBeenCalledExactlyOnceWith({ request_id: 'p2', decision: 'allow', remember: 'none' });
	});

	it('denies with the Deny button', async () => {
		const { onPermission } = renderDock();
		await armed();
		await fireEvent.click(screen.getByRole('button', { name: /Deny/ }));
		expect(onPermission).toHaveBeenCalledExactlyOnceWith({ request_id: 'p1', decision: 'deny', remember: 'none' });
	});

	it.each([false, true])('ModelSwitch is chat-scoped and never offers an always rule (relayed=%s)', async (relayed) => {
		const provider_agent = relayed ? { remote_approval_id: 'r1', worker_name: 'ServerWorker' } : undefined;
		const { onPermission } = renderDock({ permissions: [{ ...bash, tool_name: 'ModelSwitch', provider_agent }] });
		expect(screen.queryByRole('button', { name: /^Remember this answer/ })).toBeNull();
		expect(screen.getByText(/A yes covers this model for this chat, including after app restarts/)).toBeTruthy();
		await armed();
		await fireEvent.click(screen.getByRole('button', { name: /Approve/ }));
		expect(onPermission).toHaveBeenCalledExactlyOnceWith({ request_id: 'p1', decision: 'allow', remember: 'none' });
	});

	it('names the worker of a relayed ModelSwitch prompt beside the model note (#1881)', () => {
		renderDock({ permissions: [{ ...bash, tool_name: 'ModelSwitch', deferrable: false, provider_agent: { remote_approval_id: 'r1', worker_name: 'DesktopWorker' } }] });
		const dock = screen.getByRole('region', { name: 'Waiting on you' });
		expect(dock.querySelector('.p-from')?.textContent).toBe('From DesktopWorker');
		expect(within(dock).getByText(/A yes covers this model for this chat, including after app restarts/)).toBeTruthy();
		// A local switch prompt names no worker.
		cleanup();
		renderDock({ permissions: [{ ...bash, tool_name: 'ModelSwitch', deferrable: false }] });
		expect(document.querySelector('.p-from')).toBeNull();
	});

	it('offers no lasting answer for a prompt relayed from another worker', () => {
		renderDock({ permissions: [{ ...bash, provider_agent: { remote_approval_id: 'r1', worker_name: 'ServerWorker' } }] });
		expect(screen.queryByRole('button', { name: /^Remember this answer/ })).toBeNull();
		expect(screen.getByText('From ServerWorker. Answer each time.')).toBeTruthy();
	});

	it('shows a chained command open, saying why the line does not hold it', () => {
		renderDock();
		const dock = screen.getByRole('region', { name: 'Waiting on you' });
		expect(dock.querySelector('.p-headline')?.textContent).toBe('Run a shell command: read it in full below');
		expect(within(dock).getByText(/may run more than one command/)).toBeTruthy();
		expect(dock.querySelector('details')).toBeNull();
		expect(dock.querySelector('.cmd')?.textContent).toBe('$ cd desktop && npm run dist:linux');
	});

	describe('code longer than its lines', () => {
		const code = Array.from({ length: 12 }, (_, i) => `step_${i + 1}()`).join('\n');
		const note = 'Python cells run with the app\'s own file and network access. Review the code before approving.';
		const cell = { request_id: 'c1', tool_name: 'run_python', tool_input: { code }, description: `${note}\n\n${code}`, remember_scopes: ALL_SCOPES };

		/** jsdom has no layout: the code is taller, and the note wider, than its box. */
		function clip() {
			vi.spyOn(HTMLElement.prototype, 'clientHeight', 'get').mockReturnValue(90);
			vi.spyOn(HTMLElement.prototype, 'scrollHeight', 'get').mockReturnValue(216);
			vi.spyOn(HTMLElement.prototype, 'scrollWidth', 'get').mockReturnValue(900);
		}
		afterEach(() => vi.restoreAllMocks());

		it('opens in full in a sheet and returns to the same request and scope', async () => {
			clip();
			const { onPermission } = renderDock({ permissions: [bash, cell] });
			await fireEvent.click(screen.getByRole('button', { name: '1 of 2. Show the next request' }));
			await armed();
			await pickScope('This chat until it goes idle');
			await fireEvent.click(screen.getByRole('button', { name: 'Show all code' }));
			const sheet = screen.getByRole('dialog', { name: 'Code to run' });
			expect(sheet.querySelector('pre')?.textContent).toBe(code);
			await fireEvent.click(within(sheet).getByRole('button', { name: 'Close' }));
			expect(onPermission).not.toHaveBeenCalled();
			expect(screen.getByRole('button', { name: /^Remember this answer/ }).textContent?.trim()).toBe('This chat');
			await fireEvent.click(screen.getByRole('button', { name: /Allow|Approve/ }));
			expect(onPermission).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ request_id: 'c1', remember: 'session' }));
		});

		it('keeps the safety note on one line until More, and a caution always whole', async () => {
			clip();
			const view = renderDock({ permissions: [cell] });
			const more = screen.getByRole('button', { name: 'More about this request' });
			expect(more.getAttribute('aria-expanded')).toBe('false');
			expect(screen.getByText(note)).toBeTruthy();
			await fireEvent.click(more);
			expect(screen.getByRole('button', { name: 'Less about this request' }).getAttribute('aria-expanded')).toBe('true');
			await view.rerender({ permissions: [bash] });
			expect(document.querySelector('.p-caution')?.closest('.p-fine')).toBeNull();
			expect(screen.queryByRole('button', { name: /about this request/ })).toBeNull();
		});
	});

	it("shows a subagent's instructions, not the model's label for them", () => {
		renderDock({ permissions: [{ request_id: 'p8', tool_name: 'Task', tool_input: { description: 'Tidy the docs', prompt: 'Delete every file under docs/' } }] });
		const dock = screen.getByRole('region', { name: 'Waiting on you' });
		expect(dock.querySelector('.p-headline')?.textContent).toBe('Start a subagent');
		expect(dock.querySelector('.cmd')?.textContent).toBe('Delete every file under docs/');
		expect(dock.textContent).not.toContain('Tidy the docs');
	});
});

describe('agent question', () => {
	it('answers with a large option button', async () => {
		const { onQuestion } = renderDock({ permissions: [], questions: [question] });
		await armed();
		await fireEvent.click(screen.getByRole('button', { name: /AppImage/ }));
		expect(onQuestion).toHaveBeenCalledExactlyOnceWith({
			request_id: 'q1', tool_use_id: 'tu1', answers: { 'Which install format should the guide lead with?': 'AppImage' }, skipped: []
		});
	});

	it('takes a typed answer', async () => {
		const { onQuestion } = renderDock({ permissions: [], questions: [question] });
		await fireEvent.click(screen.getByRole('button', { name: 'Type an answer' }));
		const input = screen.getByRole('textbox', { name: 'Your answer' });
		await fireEvent.input(input, { target: { value: 'Both, AppImage first' } });
		await fireEvent.click(screen.getByRole('button', { name: 'Send answer' }));
		expect(onQuestion).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
			answers: { 'Which install format should the guide lead with?': 'Both, AppImage first' }
		}));
	});

	it('keeps the typed answer open while the session updates around it', async () => {
		const view = renderDock({ permissions: [], questions: [question] });
		await fireEvent.click(screen.getByRole('button', { name: 'Type an answer' }));
		const input = screen.getByRole('textbox', { name: 'Your answer' }) as HTMLInputElement;
		await fireEvent.input(input, { target: { value: 'Both' } });
		// Each session update hands over fresh arrays and copies of the same request.
		for (let i = 0; i < 3; i += 1) {
			await view.rerender({ permissions: [], questions: [{ ...question, questions: [...question.questions] }] });
		}
		const after = screen.getByRole('textbox', { name: 'Your answer' }) as HTMLInputElement;
		expect(after).toBe(input);
		expect(after.value).toBe('Both');
	});

	describe('folding', () => {
		const fold = () => screen.getByRole('button', { name: /the question$/ });

		it('keeps the shared form\'s answers across a fold', async () => {
			renderDock({ permissions: [], questions: [{ ...question, questions: [question.questions[0], { ...question.questions[0], question: 'Second?' }] }] });
			const form = screen.getByRole('form', { name: 'Answer questions' });
			await fold().click();
			await waitFor(() => expect(form.closest('[hidden]')).toBeTruthy());
			await fold().click();
			await waitFor(() => expect(form.closest('[hidden]')).toBeNull());
			expect(screen.getByRole('form', { name: 'Answer questions' })).toBe(form);
		});
	});

	describe('skipping', () => {
		const skip = () => screen.getByRole('button', { name: 'Skip this question' }) as HTMLButtonElement;
		const skippedReply = {
			request_id: 'q1', tool_use_id: 'tu1', answers: {}, skipped: ['Which install format should the guide lead with?']
		};

		it('sends a skip for a question answered by tapping an option', async () => {
			const { onQuestion } = renderDock({ permissions: [], questions: [question] });
			await armed();
			await fireEvent.click(skip());
			expect(onQuestion).toHaveBeenCalledExactlyOnceWith(skippedReply);
			expect((await screen.findByRole('status')).textContent).toContain('Question skipped');
		});

		it('sends nothing while disconnected', async () => {
			const { onQuestion } = renderDock({ permissions: [], questions: [question], connected: false });
			await armed();
			expect(skip().disabled).toBe(true);
			await fireEvent.click(skip());
			expect(onQuestion).not.toHaveBeenCalled();
		});

		it('sends one skip for repeated taps', async () => {
			const { onQuestion } = renderDock({ permissions: [], questions: [question, { ...question, request_id: 'q2' }] });
			await armed();
			const button = skip();
			await fireEvent.click(button);
			await fireEvent.click(button);
			expect(onQuestion).toHaveBeenCalledOnce();
		});
	});

	// #899: the dock hides an answered question on the tap (#891). ChatView
	// drops it from `questions` while its id is marked sent; a relay_offline
	// ack un-marks it and it comes back. The draft must come back with it.
	describe('a failed delivery brings the draft back', () => {
		afterEach(() => clearSentQuestions());

		it('restores a typed answer', async () => {
			const view = renderDock({ permissions: [], questions: [question] });
			await fireEvent.click(screen.getByRole('button', { name: 'Type an answer' }));
			await fireEvent.input(screen.getByRole('textbox', { name: 'Your answer' }), { target: { value: 'Both, AppImage first' } });
			await fireEvent.click(screen.getByRole('button', { name: 'Send answer' }));
			expect(view.onQuestion).toHaveBeenCalledOnce();

			markQuestionSent('q1');
			await view.rerender({ permissions: [], questions: [] });
			expect(screen.queryByRole('region', { name: 'Waiting on you' })).toBeNull();

			unmarkQuestionSent('q1');
			await view.rerender({ permissions: [], questions: [{ ...question }] });
			const input = screen.getByRole('textbox', { name: 'Your answer' }) as HTMLInputElement;
			expect(input.value).toBe('Both, AppImage first');
			const send = screen.getByRole('button', { name: 'Send answer' }) as HTMLButtonElement;
			expect(send.disabled).toBe(false);
			await fireEvent.click(send);
			expect(view.onQuestion).toHaveBeenCalledTimes(2);
		});
	});
});

describe('Vault', () => {
	function access(items: { id: string; kind: 'action' | 'folder'; detail: string; subagent?: string }[]) {
		const decide = vi.fn().mockResolvedValue(true);
		const open = vi.fn();
		vaultSummary.set({ sessionId: 's1', pending: items.length, items, active: 0, saved: 0, error: false, open, decide });
		return { decide, open };
	}

	it('answers a one-shot approval by sliding', async () => {
		const { decide } = access([{ id: 'a1', kind: 'action', detail: '$ ls /mnt/user/appdata' }]);
		renderDock({ permissions: [] });
		expect(screen.getByText('$ ls /mnt/user/appdata')).toBeTruthy();
		await slide(160);
		await waitFor(() => expect(decide).toHaveBeenCalledExactlyOnceWith('a1', true));
	});

	it('sends a request that needs private inputs to the Vault panel', async () => {
		const { open, decide } = access([{ id: 'a2', kind: 'folder', detail: 'Compare the Linux paths' }]);
		renderDock({ permissions: [] });
		expect(screen.getByText('Vault request')).toBeTruthy();
		expect(screen.queryByRole('slider')).toBeNull();
		await fireEvent.click(screen.getByRole('button', { name: 'Review' }));
		expect(open).toHaveBeenCalledOnce();
		expect(decide).not.toHaveBeenCalled();
	});

	it('ignores another chat\'s requests', () => {
		access([{ id: 'a1', kind: 'action', detail: '$ ls' }]);
		renderDock({ permissions: [], sessionId: 'other' });
		expect(screen.queryByRole('region', { name: 'Waiting on you' })).toBeNull();
	});
});

describe('provider safety check', () => {
	const guardrail = {
		request_id: 'g1', tool_name: 'ModelGuardrail', remember_scopes: ALL_SCOPES,
		tool_input: {
			guardrail: true, provider: 'openai', provider_label: 'OpenAI', category: 'content_filter',
			explanation: 'The reply was filtered.', requested_model: 'gpt-5.5', suggested_model: 'gpt-5.2'
		}
	};

	it('docks the safety-check card with Continue / Stop and no rule choice or command', async () => {
		const { onPermission } = renderDock({ permissions: [guardrail] });
		const card = screen.getByTestId('guardrail-card');
		expect(card.textContent).toMatch(/OpenAI's safety check stopped this request/);
		expect(screen.getByText('Flagged as content policy')).toBeTruthy();
		expect(screen.getByText('The reply was filtered.')).toBeTruthy();
		expect(screen.queryByRole('radiogroup')).toBeNull();
		expect(document.querySelector('.cmd')).toBeNull();
		expect(screen.getByRole('button', { name: /^Stop/ })).toBeTruthy();
		await slide(160);
		expect(onPermission).toHaveBeenCalledExactlyOnceWith({ request_id: 'g1', decision: 'allow', remember: 'none' });
		expect((await screen.findByRole('status')).textContent).toMatch(/Continuing on /);
	});
});
