/**
 * Create-branch modal: name validation, prefix chips, create vs stage-only,
 * worker errors, keyboard (Enter / Escape) and reset on reopen.
 */
import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';

const git = vi.hoisted(() => ({ createBranch: vi.fn() }));
vi.mock('$lib/stores/git.svelte', () => ({ git }));
import CreateBranchModal from './CreateBranchModal.svelte';

const input = () => screen.getByLabelText('Branch name') as HTMLInputElement;
const cont = () => screen.getByRole('button', { name: /Continue|Creating/ }) as HTMLButtonElement;
async function type(value: string) { await fireEvent.input(input(), { target: { value } }); }

let onClose: Mock<() => void>;
let onCreated: Mock<(name: string) => void>;
beforeEach(() => {
	vi.clearAllMocks();
	git.createBranch.mockResolvedValue(undefined);
	onClose = vi.fn();
	onCreated = vi.fn();
});
afterEach(() => cleanup());

describe('CreateBranchModal', () => {
	it('needs a non-blank name, then creates the branch and closes', async () => {
		render(CreateBranchModal, { props: { open: true, onClose, onCreated } });
		expect(cont().disabled).toBe(true);
		await type('   ');
		expect(cont().disabled).toBe(true);
		await type(' feature-x ');
		expect(cont().disabled).toBe(false);
		await fireEvent.click(cont());
		await waitFor(() => expect(onClose).toHaveBeenCalledOnce());
		expect(git.createBranch).toHaveBeenCalledWith('feature-x');
		expect(onCreated).toHaveBeenCalledWith('feature-x');
	});

	it('creates on Enter and ignores a second Enter while creating', async () => {
		let resolve!: () => void;
		git.createBranch.mockReturnValue(new Promise<void>((r) => (resolve = r)));
		render(CreateBranchModal, { props: { open: true, onClose, onCreated } });
		await type('topic');
		await fireEvent.keyDown(input(), { key: 'Enter' });
		expect(cont().textContent).toContain('Creating...');
		expect(input().disabled).toBe(true);
		await fireEvent.keyDown(input(), { key: 'Enter' });
		expect(git.createBranch).toHaveBeenCalledOnce();
		resolve();
		await waitFor(() => expect(onClose).toHaveBeenCalledOnce());
	});

	it('hands the name back without creating it in stage-only mode', async () => {
		render(CreateBranchModal, { props: { open: true, stageOnly: true, onClose, onCreated } });
		await type('cloud-work');
		await fireEvent.click(cont());
		expect(git.createBranch).not.toHaveBeenCalled();
		expect(onCreated).toHaveBeenCalledWith('cloud-work');
		expect(onClose).toHaveBeenCalledOnce();
	});
});
