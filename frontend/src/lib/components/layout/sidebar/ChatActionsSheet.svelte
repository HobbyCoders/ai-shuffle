<script lang="ts">
	/**
	 * ChatActionsSheet — the phone's overflow for the one chat selected in the
	 * list: the actions the selection bar has no room for. Rename is a page of
	 * the sheet, so its field sits above the keyboard; Delete asks first.
	 */
	import { untrack } from 'svelte';
	import { AlarmClock, Copy, GitFork, Pencil, Trash2 } from 'lucide-svelte';
	import type { Session } from '$lib/api/client';
	import ConfirmDialog from '$lib/components/ui/ConfirmDialog.svelte';
	import PhoneSheet from '$lib/components/ui/PhoneSheet.svelte';
	import { closeOnBack } from '$lib/navigation/close-on-back.svelte';
	import { copySessionId, deleteSessionById, forkSessionTo, renameSessionTo } from '../session-actions';

	interface Props {
		open: boolean;
		session: Session | null;
		/** Set when the bar itself offers no Snooze (a settled chat). */
		onSnooze?: () => void;
		/** An action was taken: the selection ends with the sheet. */
		onDone: () => void;
		onClose: () => void;
	}

	let { open, session, onSnooze, onDone, onClose }: Props = $props();

	// Ending the selection drops `session`; the sheet names its chat until it has left.
	let chat = $state.raw<Session | null>(null);
	let renaming = $state(false);
	let renameValue = $state('');
	let confirmDelete = $state(false);
	$effect.pre(() => {
		if (!open) return;
		chat = session ?? untrack(() => chat);
	});
	$effect.pre(() => {
		if (open) renaming = confirmDelete = false;
	});

	// Android Back answers the question with Cancel and leaves the sheet up.
	const asking = $derived(open && confirmDelete);
	closeOnBack('drawerChatDelete', { key: () => null, isOpen: () => asking, close: () => (confirmDelete = false), reopen: () => false });

	const title = $derived(chat?.title?.trim() || 'Untitled');

	function act(action: (id: string) => unknown) {
		const id = chat?.id;
		onDone();
		if (id) void action(id);
	}

	function saveName(event: SubmitEvent) {
		event.preventDefault();
		const current = chat?.title ?? '';
		act((id) => renameSessionTo(id, renameValue, current));
	}

	function focusField(node: HTMLInputElement) {
		node.focus({ preventScroll: true });
		node.select();
	}
</script>

<PhoneSheet
	{open}
	title={renaming ? 'Rename chat' : 'Chat actions'}
	subtitle={title}
	marker="drawerChatActions"
	onBack={renaming ? () => (renaming = false) : undefined}
	{onClose}
>
	{#if renaming}
		<form class="rename" onsubmit={saveName}>
			<input type="text" aria-label="Chat name" enterkeyhint="done" bind:value={renameValue} use:focusField />
			<button type="submit" disabled={!renameValue.trim()}>Save</button>
		</form>
	{:else}
		<div class="phone-sheet-group">
			{#if onSnooze}
				<button type="button" class="phone-sheet-row" onclick={onSnooze}><AlarmClock size={20} strokeWidth={1.75} aria-hidden="true" />Snooze</button>
			{/if}
			<button type="button" class="phone-sheet-row" onclick={() => { renameValue = chat?.title ?? ''; renaming = true; }}><Pencil size={20} strokeWidth={1.75} aria-hidden="true" />Rename</button>
			<button type="button" class="phone-sheet-row" onclick={() => act(forkSessionTo)}><GitFork size={20} strokeWidth={1.75} aria-hidden="true" />Fork</button>
			<button type="button" class="phone-sheet-row" onclick={() => act(copySessionId)}><Copy size={20} strokeWidth={1.75} aria-hidden="true" />Copy chat ID</button>
		</div>
		<div class="phone-sheet-group">
			<button type="button" class="phone-sheet-row danger" onclick={() => (confirmDelete = true)}><Trash2 size={20} strokeWidth={1.75} aria-hidden="true" />Delete</button>
		</div>
	{/if}
</PhoneSheet>

<ConfirmDialog
	open={asking}
	title="Delete chat"
	message={`Delete "${title}"?`}
	confirmLabel="Delete"
	danger
	onConfirm={() => act(deleteSessionById)}
	onCancel={() => (confirmDelete = false)}
/>

<style>
	.rename { display: flex; flex-direction: column; gap: 10px; padding-top: 4px; }
	input {
		box-sizing: border-box;
		width: 100%;
		height: 48px;
		padding: 0 14px;
		border: 1px solid var(--field-border);
		border-radius: var(--radius-control);
		background: var(--field-bg);
		color: var(--foreground);
		font: inherit;
		font-size: 16px;
	}
	input:focus-visible { outline: 2px solid var(--ring); outline-offset: -1px; }
	.rename button {
		height: 44px;
		border: 0;
		border-radius: var(--radius-control);
		background: var(--action);
		color: var(--action-foreground);
		font: inherit;
		font-size: 15px;
		font-weight: 600;
		cursor: pointer;
	}
	.rename button:disabled { opacity: 0.5; cursor: default; }
	.rename button:focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; }
</style>
