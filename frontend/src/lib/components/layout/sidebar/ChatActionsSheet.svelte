<script lang="ts">
	/**
	 * ChatActionsSheet — the phone's actions for one chat of the list: the same
	 * rows as the open chat's sheet (SessionTitleMenu), all one size with an icon.
	 * Settle and Snooze are the row's own swipes, so they are not here. Rename is
	 * a page of the sheet; Delete asks first.
	 */
	import { untrack } from 'svelte';
	import { Copy, GitFork, Inbox, Pencil, Trash2 } from 'lucide-svelte';
	import type { Session } from '$lib/api/client';
	import ConfirmDialog from '$lib/components/ui/ConfirmDialog.svelte';
	import PhoneMenu from '$lib/components/ui/PhoneMenu.svelte';
	import PhoneSheet from '$lib/components/ui/PhoneSheet.svelte';
	import { copySessionId, deleteSessionById, forkSessionTo, moveChat, pinnedAgentChat, renameSessionTo } from '../session-actions';
	import { cardActions } from '../session-card-data';

	interface Props {
		open: boolean;
		session: Session | null;
		/** An action was taken: the selection ends with the sheet. */
		onDone: () => void;
		onClose: () => void;
	}

	let { open, session, onDone, onClose }: Props = $props();

	// Ending the selection drops `session`; the sheet names its chat until it has left.
	let chat = $state.raw<Session | null>(null);
	let renaming = $state(false);
	let renameValue = $state('');
	let confirmDelete = $state(false);
	let openedAt = $state(Date.now());
	$effect.pre(() => {
		if (!open) return;
		chat = session ?? untrack(() => chat);
	});
	$effect.pre(() => {
		if (!open) return;
		renaming = confirmDelete = false;
		openedAt = Date.now();
	});

	// Android Back answers the question with Cancel (ConfirmDialog) and leaves the sheet up.
	const asking = $derived(open && confirmDelete);

	const title = $derived(chat?.title?.trim() || 'Untitled');
	/** Settled or snoozed: it can come back. */
	const returns = $derived(!!chat && !pinnedAgentChat(chat.id) && cardActions(chat, openedAt)[0] !== 'settle');

	function act(action: (id: string) => unknown) {
		const id = chat?.id;
		onDone();
		if (id) void action(id);
	}

	function bringBack() {
		const moved = chat;
		if (moved) act(() => moveChat(moved, true));
	}

	function saveName(event: SubmitEvent) {
		event.preventDefault();
		const current = chat?.title ?? '';
		act((id) => renameSessionTo(id, renameValue, current));
	}

	const ICON = { size: 20, strokeWidth: 1.8, 'aria-hidden': 'true' } as const;

	function focusField(node: HTMLInputElement) {
		node.focus({ preventScroll: true });
		node.select();
	}
</script>

<PhoneSheet
	{open}
	title={renaming ? 'Rename' : title}
	label={renaming ? 'Rename chat' : 'Chat actions'}
	marker="drawerChatActions"
	initialFocus=".phone-sheet-row"
	onBack={renaming ? () => (renaming = false) : undefined}
	{onClose}
>
	{#if renaming}
		<form class="phone-sheet-form" onsubmit={saveName}>
			<input type="text" aria-label="Chat name" enterkeyhint="done" bind:value={renameValue} use:focusField />
			<button type="submit" class="phone-sheet-action" disabled={!renameValue.trim()}>Save</button>
		</form>
	{:else}
		<PhoneMenu label="Chat actions">
			{#if returns}
				<button type="button" class="phone-sheet-row" aria-label="Move chat to Active" onclick={bringBack}><Inbox {...ICON} />Move to Active</button>
			{/if}
			<button type="button" class="phone-sheet-row" onclick={() => { renameValue = chat?.title ?? ''; renaming = true; }}><Pencil {...ICON} />Rename</button>
			<button type="button" class="phone-sheet-row" onclick={() => act(forkSessionTo)}><GitFork {...ICON} />Fork</button>
			<button type="button" class="phone-sheet-row" onclick={() => act(copySessionId)}><Copy {...ICON} />Copy chat ID</button>
			<button type="button" class="phone-sheet-row danger" onclick={() => (confirmDelete = true)}><Trash2 {...ICON} />Delete</button>
		</PhoneMenu>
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
