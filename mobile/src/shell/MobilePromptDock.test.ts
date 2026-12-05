/**
 * The docked prompts above the phone's composer (#1816): permission and
 * one-shot access approvals answered by sliding (right approves, left denies)
 * or by the tappable Deny / Approve; how long the answer lasts (Once, This
 * chat, Always) when the server offers it; questions as large
 * option buttons or a typed answer; "1 of N" cycling.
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

async function slide(dx: number) {
	const knob = screen.getByRole('slider');
	await fireEvent.pointerDown(knob, { pointerId: 3, button: 0, clientX: 200, clientY: 10 });
	await fireEvent.pointerMove(knob, { pointerId: 3, clientX: 200 + dx / 2, clientY: 10 });
	await fireEvent.pointerMove(knob, { pointerId: 3, clientX: 200 + dx, clientY: 10 });
	await fireEvent.pointerUp(knob, { pointerId: 3, clientX: 200 + dx, clientY: 10 });
}

describe('permission prompt', () => {
	it('shows the tool and its command above the composer', () => {
		renderDock();
		const dock = screen.getByRole('region', { name: 'Waiting on you' });
		expect(within(dock).getByText('Bash')).toBeTruthy();
		expect(dock.querySelector('.cmd')?.textContent).toContain('cd desktop && npm run dist:linux');
		const group = within(dock).getByRole('radiogroup', { name: 'Remember this answer' });
		expect(within(group).getAllByRole('radio').map((r) => r.textContent?.trim())).toEqual(['Once', 'This chat', 'Always']);
		expect(within(group).getByRole('radio', { name: 'Just this once' }).getAttribute('aria-checked')).toBe('true');
	});

	it('approves when the knob is slid right', async () => {
		const { onPermission } = renderDock();
		await slide(160);
		expect(onPermission).toHaveBeenCalledExactlyOnceWith({ request_id: 'p1', decision: 'allow', remember: 'none' });
		expect(await screen.findByRole('status')).toBeTruthy();
	});

	it('denies when the knob is slid left', async () => {
		const { onPermission } = renderDock();
		await slide(-160);
		expect(onPermission).toHaveBeenCalledExactlyOnceWith({ request_id: 'p1', decision: 'deny', remember: 'none' });
	});

	it('answers once: a second slide on the same request does nothing', async () => {
		const { onPermission } = renderDock();
		await slide(160);
		await waitFor(() => expect(screen.queryByRole('slider')).toBeNull());
		expect(onPermission).toHaveBeenCalledOnce();
	});

	it('takes the arrow keys on the knob', async () => {
		const { onPermission } = renderDock();
		const knob = screen.getByRole('slider');
		await fireEvent.keyDown(knob, { key: 'ArrowLeft' });
		expect(onPermission).not.toHaveBeenCalled();
		await fireEvent.keyDown(knob, { key: 'ArrowLeft' });
		expect(onPermission).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ decision: 'deny' }));
	});

	it('holds back a tap that lands as the prompt appears, then approves for good with Always', async () => {
		const { onPermission } = renderDock();
		await fireEvent.click(screen.getByRole('button', { name: /Approve/ }));
		expect(onPermission).not.toHaveBeenCalled();
		await armed();
		await fireEvent.click(screen.getByRole('radio', { name: 'Always for this agent' }));
		// The buttons and the note say the answer is kept for good.
		expect(screen.getByText(/Permanent\. Covers every Bash call this agent makes/)).toBeTruthy();
		await fireEvent.click(screen.getByRole('button', { name: /Always allow/ }));
		expect(onPermission).toHaveBeenCalledExactlyOnceWith({ request_id: 'p1', decision: 'allow', remember: 'profile' });
	});

	it('denies for the rest of the chat with This chat', async () => {
		const { onPermission } = renderDock();
		await armed();
		await fireEvent.click(screen.getByRole('radio', { name: 'This chat until it goes idle' }));
		expect(screen.getByText(/until it goes idle or the worker restarts/)).toBeTruthy();
		await fireEvent.click(screen.getByRole('button', { name: /Deny in this chat/ }));
		expect(onPermission).toHaveBeenCalledExactlyOnceWith({ request_id: 'p1', decision: 'deny', remember: 'session' });
	});

	it('offers no choice when the server can only answer this request once', () => {
		renderDock({ permissions: [{ ...bash, remember_scopes: ['none'] }] });
		expect(screen.queryByRole('radiogroup')).toBeNull();
		cleanup();
		// A frame with no capability list is treated the same way.
		const { remember_scopes: _drop, ...plain } = bash;
		renderDock({ permissions: [plain] });
		expect(screen.queryByRole('radiogroup')).toBeNull();
	});

	it('a live card starts one-shot until the pending refresh lists its scopes', async () => {
		const { remember_scopes: _drop, ...live } = bash;
		const view = renderDock({ permissions: [live] });
		expect(screen.queryByRole('radiogroup')).toBeNull();
		await view.rerender({ permissions: [bash] });
		expect(screen.getByRole('radiogroup', { name: 'Remember this answer' })).toBeTruthy();
	});

	it('shows a refused answer plainly and takes another answer', async () => {
		const view = renderDock();
		const { onPermission } = view;
		await armed();
		await fireEvent.click(screen.getByRole('radio', { name: 'Always for this agent' }));
		await fireEvent.click(screen.getByRole('button', { name: /Always allow/ }));
		await view.rerender({ permissions: [{ ...bash, remember_scopes: ['none', 'session'], answer_error: 'Pick again.' }] });
		expect((await screen.findByRole('alert')).textContent).toBe('Pick again.');
		await fireEvent.click(screen.getByRole('button', { name: /Approve/ }));
		expect(onPermission).toHaveBeenLastCalledWith({ request_id: 'p1', decision: 'allow', remember: 'none' });
		expect(onPermission).toHaveBeenCalledTimes(2);
	});

	it('offers only the lifetimes the server lists', () => {
		renderDock({ permissions: [{ ...bash, remember_scopes: ['none', 'session'] }] });
		expect(screen.getAllByRole('radio').map((r) => r.textContent?.trim())).toEqual(['Once', 'This chat']);
	});

	it('starts the next request at Once', async () => {
		const { onPermission } = renderDock({ permissions: [bash, { ...edit, remember_scopes: ALL_SCOPES }] });
		await armed();
		await fireEvent.click(screen.getByRole('radio', { name: 'Always for this agent' }));
		await fireEvent.click(screen.getByRole('button', { name: '1 of 2. Show the next request' }));
		expect(screen.getByRole('radio', { name: 'Just this once' }).getAttribute('aria-checked')).toBe('true');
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
		expect(screen.queryByRole('radiogroup')).toBeNull();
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

	it.each([false, true])('offers only Approve and Deny, no Defer, on a ModelSwitch prompt (relayed=%s)', (relayed) => {
		const provider_agent = relayed ? { remote_approval_id: 'r1', worker_name: 'DesktopWorker' } : undefined;
		renderDock({ permissions: [{ ...bash, tool_name: 'ModelSwitch', deferrable: false, provider_agent }] });
		const dock = screen.getByRole('region', { name: 'Waiting on you' });
		expect(within(dock).queryByRole('button', { name: /defer/i })).toBeNull();
		expect(within(dock).queryByText(/defer/i)).toBeNull();
		expect(within(dock).getByRole('button', { name: /Approve/ })).toBeTruthy();
		expect(within(dock).getByRole('button', { name: /Deny/ })).toBeTruthy();
	});

	it('offers no lasting answer for a prompt relayed from another worker', () => {
		renderDock({ permissions: [{ ...bash, provider_agent: { remote_approval_id: 'r1', worker_name: 'ServerWorker' } }] });
		expect(screen.queryByRole('radiogroup')).toBeNull();
		expect(screen.getByText('From ServerWorker. Answer each time.')).toBeTruthy();
	});

	it('says what will run in one line and folds a short command underneath', () => {
		renderDock({ permissions: [{ ...bash, tool_input: { command: 'ls -la' } }] });
		const dock = screen.getByRole('region', { name: 'Waiting on you' });
		expect(dock.querySelector('.p-headline')?.textContent).toBe('Run a shell command: ls -la');
		const fold = dock.querySelector('details.p-fold') as HTMLDetailsElement;
		expect(fold.open).toBe(false);
		expect(fold.querySelector('summary')?.textContent).toBe('Show the exact command');
		expect(fold.querySelector('.cmd')?.textContent).toBe('$ ls -la');
	});

	it('shows a chained command open, saying why the line does not hold it', () => {
		renderDock();
		const dock = screen.getByRole('region', { name: 'Waiting on you' });
		expect(dock.querySelector('.p-headline')?.textContent).toBe('Run a shell command: read it in full below');
		expect(within(dock).getByText(/may run more than one command/)).toBeTruthy();
		expect(dock.querySelector('details')).toBeNull();
		expect(dock.querySelector('.cmd')?.textContent).toBe('$ cd desktop && npm run dist:linux');
	});

	it('names a Python cell plainly, with its safety note outside the code', () => {
		const note = 'Python cells run with the app\'s own file and network access. Review the code before approving.';
		const code = "from tools.Bash import Bash\nprint(Bash(command='ls'))";
		renderDock({ permissions: [{ request_id: 'p9', tool_name: 'run_python', title: 'Run Python code', tool_input: { code }, description: `${note}\n\n${code}` }] });
		const dock = screen.getByRole('region', { name: 'Waiting on you' });
		expect(dock.querySelector('.p-headline')?.textContent).toBe('Run Python code');
		expect(dock.querySelector('.p-tool')?.textContent).toBe('Python');
		expect(dock.textContent).not.toContain('run_python');
		expect(dock.querySelector('.p-note')?.textContent).toBe(note);
		expect(dock.querySelector('.cmd')?.textContent).toBe(code);
	});

	it("shows a subagent's instructions, not the model's label for them", () => {
		renderDock({ permissions: [{ request_id: 'p8', tool_name: 'Task', tool_input: { description: 'Tidy the docs', prompt: 'Delete every file under docs/' } }] });
		const dock = screen.getByRole('region', { name: 'Waiting on you' });
		expect(dock.querySelector('.p-headline')?.textContent).toBe('Start a subagent');
		expect(dock.querySelector('.cmd')?.textContent).toBe('Delete every file under docs/');
		expect(dock.textContent).not.toContain('Tidy the docs');
	});

	it('keeps the request\'s own explanation of a computer-control request beside its arguments', () => {
		renderDock({ permissions: [{ request_id: 'p7', tool_name: 'mcp__computer-use__request_access', tool_input: { apps: ['Finder'], reason: 'tidy' }, title: 'Computer control access', description: 'Claude wants to control: Finder\nReason: tidy' }] });
		const dock = screen.getByRole('region', { name: 'Waiting on you' });
		expect(dock.querySelector('.p-headline')?.textContent).toBe('Use request_access (from the computer-use tool server)');
		expect(dock.querySelector('.p-tool')?.textContent).toBe('request_access · computer-use · Computer control access');
		expect(dock.querySelector('.p-desc')?.textContent).toBe('Claude wants to control: Finder\nReason: tidy');
		expect(dock.querySelector('.cmd')?.textContent).toContain('"Finder"');
	});

	it('leads a spend approval with its question, saying the total has no limit', () => {
		const ask = 'Run fal-ai/x for this video with no price limit? fal charges $0.30 per second. The total is not bounded.';
		renderDock({ permissions: [{ request_id: 'p8', tool_name: 'ApproveGenerationSpend', tool_input: { kind: 'video', model: 'fal-ai/x', price: 'not bounded' }, title: ask, display_name: 'Approve spend', description: ask }] });
		const dock = screen.getByRole('region', { name: 'Waiting on you' });
		expect(dock.querySelector('.p-headline')?.textContent).toBe(ask);
		expect(dock.querySelector('.p-tool')?.textContent).toBe('Approve spend');
		// Said once, in the headline that wraps whole.
		expect(dock.querySelector('.p-desc')).toBeNull();
	});

	it('says a relayed request is a shortened copy and never folds it', () => {
		renderDock({ permissions: [{ ...bash, tool_input: { command: 'ls -la' }, provider_agent: { worker_name: 'Build box', remote_approval_id: 'r1' } }] });
		const dock = screen.getByRole('region', { name: 'Waiting on you' });
		expect(dock.querySelector('details')).toBeNull();
		expect(dock.textContent).not.toContain('exact');
		expect(within(dock).getByText(/shortened copy sent from Build box/)).toBeTruthy();
		expect(dock.querySelector('.cmd')?.textContent).toBe('$ ls -la');
	});

	it('cycles several waiting requests with "1 of N"', async () => {
		renderDock({ permissions: [bash, edit], questions: [question] });
		const next = screen.getByRole('button', { name: '1 of 3. Show the next request' });
		expect(next.textContent).toContain('1 of 3');
		await fireEvent.click(next);
		expect(screen.getByText('Edit')).toBeTruthy();
		await fireEvent.click(screen.getByRole('button', { name: '2 of 3. Show the next request' }));
		expect(screen.getByText('Which install format should the guide lead with?')).toBeTruthy();
		await fireEvent.click(screen.getByRole('button', { name: '3 of 3. Show the next request' }));
		expect(screen.getByText('Bash')).toBeTruthy();
	});

	it('renders nothing when nothing waits', () => {
		renderDock({ permissions: [] });
		expect(screen.queryByRole('region', { name: 'Waiting on you' })).toBeNull();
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

	it('keeps the options tappable while the session updates around them', async () => {
		const view = renderDock({ permissions: [], questions: [question] });
		await armed();
		await view.rerender({ permissions: [], questions: [{ ...question }] });
		const option = screen.getByRole('button', { name: /AppImage/ }) as HTMLButtonElement;
		expect(option.disabled).toBe(false);
		await fireEvent.click(option);
		expect(view.onQuestion).toHaveBeenCalledOnce();
	});

	describe('folding', () => {
		const fold = () => screen.getByRole('button', { name: /the question$/ });

		it('folds to its header and opens again with the typed answer kept', async () => {
			renderDock({ permissions: [], questions: [question] });
			await fireEvent.click(screen.getByRole('button', { name: 'Type an answer' }));
			const input = screen.getByRole('textbox', { name: 'Your answer' }) as HTMLInputElement;
			await fireEvent.input(input, { target: { value: 'Both' } });

			expect(fold().getAttribute('aria-expanded')).toBe('true');
			await fireEvent.click(fold());
			expect(fold().getAttribute('aria-expanded')).toBe('false');
			expect(fold().getAttribute('aria-label')).toBe('Show the question');
			expect(screen.queryByRole('textbox', { name: 'Your answer' })).toBeNull();
			// The header keeps one line of the question; the body is hidden.
			expect(within(fold().closest('.p-head') as HTMLElement).getByText(question.questions[0].question)).toBeTruthy();
			expect(screen.queryByRole('button', { name: 'Skip this question' })).toBeNull();

			await fireEvent.click(fold());
			const after = screen.getByRole('textbox', { name: 'Your answer' }) as HTMLInputElement;
			expect(after).toBe(input);
			expect(after.value).toBe('Both');
		});

		it('stays folded while the session updates, and a new question arrives open', async () => {
			const view = renderDock({ permissions: [], questions: [question] });
			await fireEvent.click(fold());
			await view.rerender({ permissions: [], questions: [{ ...question }] });
			expect(fold().getAttribute('aria-expanded')).toBe('false');

			await view.rerender({ permissions: [], questions: [{ ...question, request_id: 'q2', tool_use_id: 'tu2' }] });
			expect(fold().getAttribute('aria-expanded')).toBe('true');
			expect(screen.getByRole('button', { name: /AppImage/ })).toBeTruthy();
		});

		it('keeps the shared form\'s answers across a fold', async () => {
			renderDock({ permissions: [], questions: [{ ...question, questions: [question.questions[0], { ...question.questions[0], question: 'Second?' }] }] });
			const form = screen.getByRole('form', { name: 'Answer questions' });
			await fold().click();
			await waitFor(() => expect(form.closest('[hidden]')).toBeTruthy());
			await fold().click();
			await waitFor(() => expect(form.closest('[hidden]')).toBeNull());
			expect(screen.getByRole('form', { name: 'Answer questions' })).toBe(form);
		});

		it('still says to reconnect while folded and offline', async () => {
			const view = renderDock({ permissions: [], questions: [question] });
			await fireEvent.click(fold());
			const head = () => fold().closest('.p-head') as HTMLElement;
			expect(within(head()).getByText(question.questions[0].question)).toBeTruthy();

			await view.rerender({ permissions: [], questions: [question], connected: false });
			expect(fold().getAttribute('aria-expanded')).toBe('false');
			expect(within(head()).getByText('Reconnect to answer')).toBeTruthy();
			expect(within(head()).queryByText(question.questions[0].question)).toBeNull();
		});
	});

	it('uses the shared question form for a multi-part request', () => {
		renderDock({ permissions: [], questions: [{ ...question, questions: [question.questions[0], { ...question.questions[0], question: 'Second?' }] }] });
		expect(screen.getByRole('form', { name: 'Answer questions' })).toBeTruthy();
	});

	it('uses the shared form, with its picker and Not now, for a model question', () => {
		renderDock({ permissions: [], questions: [{ ...question, questions: [{ question: 'Which model should subagents use?', header: 'Subagent model', multiSelect: false, options: [], picker: 'model' }] }] });
		expect(screen.getByRole('form', { name: 'Answer questions' })).toBeTruthy();
		expect(screen.getByRole('button', { name: 'Not now' })).toBeTruthy();
		expect(screen.queryByRole('textbox', { name: 'Your answer' })).toBeNull();
		expect(screen.queryByRole('button', { name: 'Skip this question' })).toBeNull();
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

		it('holds back a tap that lands as the question appears', async () => {
			const { onQuestion } = renderDock({ permissions: [], questions: [question] });
			expect(skip().disabled).toBe(true);
			await fireEvent.click(skip());
			expect(onQuestion).not.toHaveBeenCalled();
		});

		it('stays available after choosing to type an answer', async () => {
			const { onQuestion } = renderDock({ permissions: [], questions: [question] });
			await armed();
			await fireEvent.click(screen.getByRole('button', { name: 'Type an answer' }));
			await fireEvent.click(skip());
			expect(onQuestion).toHaveBeenCalledExactlyOnceWith(skippedReply);
		});

		it('is offered on a question with no options', async () => {
			const open = { ...question, questions: [{ ...question.questions[0], options: [] }] };
			const { onQuestion } = renderDock({ permissions: [], questions: [open] });
			await armed();
			await fireEvent.click(skip());
			expect(onQuestion).toHaveBeenCalledExactlyOnceWith(skippedReply);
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

		it('keeps the shared form\'s Skip and Send next to each other on the phone', () => {
			renderDock({ permissions: [], questions: [{ ...question, questions: [question.questions[0], { ...question.questions[0], question: 'Second?', header: 'Second' }] }] });
			const actions = screen.getByRole('group', { name: 'Answer actions' });
			expect(within(actions).getByRole('button', { name: 'Skip this question' })).toBeTruthy();
			expect(within(actions).getByRole('button', { name: 'Send answers' })).toBeTruthy();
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

		it('restores selections, written answers and skips in a multi-part request', async () => {
			const multi = {
				...question,
				questions: [question.questions[0], { question: 'Which distro first?', header: 'Distro', multiSelect: true,
					options: [{ label: 'Ubuntu', description: '' }, { label: 'Fedora', description: '' }, { label: 'Arch', description: '' }] },
				{ question: 'Anything else?', header: 'Notes', multiSelect: false, options: [] }]
			};
			const view = renderDock({ permissions: [], questions: [multi] });
			await fireEvent.click(screen.getByRole('radio', { name: /\.deb package/ }));
			await fireEvent.click(screen.getByRole('button', { name: /^Distro/ }));
			await fireEvent.click(screen.getByRole('checkbox', { name: /Ubuntu/ }));
			await fireEvent.click(screen.getByRole('checkbox', { name: /Arch/ }));
			await fireEvent.click(screen.getByRole('button', { name: /^Notes/ }));
			await fireEvent.click(screen.getByRole('button', { name: /Skip this question/ }));
			// Every part answered or skipped: the skip sent the request.
			expect(view.onQuestion).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
				answers: { 'Which install format should the guide lead with?': '.deb package', 'Which distro first?': 'Ubuntu, Arch' },
				skipped: ['Anything else?']
			}));

			markQuestionSent('q1');
			await view.rerender({ permissions: [], questions: [] });
			unmarkQuestionSent('q1');
			await view.rerender({ permissions: [], questions: [{ ...multi }] });

			// The skipped part is still the one on show, and still skipped.
			expect(screen.getByRole('button', { name: /Skipped — undo/ }).getAttribute('aria-pressed')).toBe('true');
			await fireEvent.click(screen.getByRole('button', { name: /^Distro/ }));
			expect((screen.getByRole('checkbox', { name: /Ubuntu/ }) as HTMLInputElement).checked).toBe(true);
			expect((screen.getByRole('checkbox', { name: /Fedora/ }) as HTMLInputElement).checked).toBe(false);
			expect((screen.getByRole('checkbox', { name: /Arch/ }) as HTMLInputElement).checked).toBe(true);
			await fireEvent.click(screen.getByRole('button', { name: /^Format/ }));
			expect((screen.getByRole('radio', { name: /\.deb package/ }) as HTMLInputElement).checked).toBe(true);
			await fireEvent.click(screen.getByRole('button', { name: 'Send answers' }));
			expect(view.onQuestion).toHaveBeenCalledTimes(2);
			expect(view.onQuestion).toHaveBeenLastCalledWith(view.onQuestion.mock.calls[0][0]);
		});

		it('drops the draft once the question is answered for good', async () => {
			const view = renderDock({ permissions: [], questions: [question] });
			await fireEvent.click(screen.getByRole('button', { name: 'Type an answer' }));
			await fireEvent.input(screen.getByRole('textbox', { name: 'Your answer' }), { target: { value: 'Both' } });
			await fireEvent.click(screen.getByRole('button', { name: 'Send answer' }));
			markQuestionSent('q1');
			await view.rerender({ permissions: [], questions: [] });
			// The ack removes the question and its sent mark.
			unmarkQuestionSent('q1');
			await view.rerender({ permissions: [], questions: [] });
			// The same id asked again (a server resync) starts clean, once the
			// "Answer sent" flash has run out.
			await new Promise((resolve) => setTimeout(resolve, 1100));
			await view.rerender({ permissions: [], questions: [{ ...question }] });
			expect(screen.queryByRole('textbox', { name: 'Your answer' })).toBeNull();
			expect(screen.getByRole('button', { name: 'Type an answer' })).toBeTruthy();
		});
	});

	it('says to reconnect and disables answers while disconnected', async () => {
		renderDock({ permissions: [], questions: [question], connected: false });
		expect(screen.getByText('Reconnect to answer')).toBeTruthy();
		await armed();
		expect((screen.getByRole('button', { name: /AppImage/ }) as HTMLButtonElement).disabled).toBe(true);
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

	it('names the subagent that asks, in its main chat', () => {
		access([{ id: 'a3', kind: 'action', detail: '$ uptime', subagent: 'Review PR #1837' }]);
		renderDock({ permissions: [] });
		expect(screen.getByText('Review PR #1837').closest('.p-from')?.textContent).toBe('Asked by subagent Review PR #1837');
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

	it('Stop declines it once', async () => {
		const { onPermission } = renderDock({ permissions: [guardrail] });
		await slide(-160);
		expect(onPermission).toHaveBeenCalledExactlyOnceWith({ request_id: 'g1', decision: 'deny', remember: 'none' });
	});
});
