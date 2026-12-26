<script lang="ts">
	/**
	 * ChatActionsSheet — the phone's actions for one chat of the list. The same
	 * menu as the open chat's (SessionTitleMenu): Settle large (Move to Active on
	 * a settled chat), then Snooze, Rename and Fork; More has the chat ID and
	 * Delete. Snooze and Rename are pages of the sheet; Delete asks first.
	 */
	import { untrack } from 'svelte';
	import type { Session } from '$lib/api/client';
	import ConfirmDialog from '$lib/components/ui/ConfirmDialog.svelte';
	import PhoneMenu from '$lib/components/ui/PhoneMenu.svelte';
	import PhoneSheet from '$lib/components/ui/PhoneSheet.svelte';
	import { copySessionId, deleteSessionById, forkSessionTo, moveChat, pinnedAgentChat, renameSessionTo } from '../session-actions';
	import { cardActions } from '../session-card-data';
	import SnoozePicker from './SnoozePicker.svelte';

	interface Props {
		open: boolean;
		session: Session | null;
		/** Opens the list's own snooze picker instead of this sheet's page. */
		onSnooze?: () => void;
		/** An action was taken: the selection ends with the sheet. */
		onDone: () => void;
		onClose: () => void;
	}

	let { open, session, onSnooze, onDone, onClose }: Props = $props();

	// Ending the selection drops `session`; the sheet names its chat until it has left.
	let chat = $state.raw<Session | null>(null);
	let page = $state<'rename' | 'snooze' | null>(null);
	let renameValue = $state('');
	let confirmDelete = $state(false);
	let moreOpen = $state(false);
	let openedAt = $state(Date.now());
	$effect.pre(() => {
		if (!open) return;
		chat = session ?? untrack(() => chat);
	});
	$effect.pre(() => {
		if (!open) return;
		page = null;
		confirmDelete = moreOpen = false;
		openedAt = Date.now();
	});

	// Android Back answers the question with Cancel (ConfirmDialog) and leaves the sheet up.
	const asking = $derived(open && confirmDelete);

	const title = $derived(chat?.title?.trim() || 'Untitled');
	const moves = $derived(chat && !pinnedAgentChat(chat.id) ? cardActions(chat, openedAt, true) : []);
	const settles = $derived(moves.includes('settle'));
	const returns = $derived(moves.includes('unsnooze') || moves.includes('activate'));

	function act(action: (id: string) => unknown) {
		const id = chat?.id;
		onDone();
		if (id) void action(id);
	}

	function move(active: boolean, until: Date | null = null) {
		const moved = chat;
		if (moved) act(() => moveChat(moved, active, until));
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

{#snippet settle(look: string)}
	<button type="button" class={look} aria-label="Settle chat" onclick={() => move(false)}>Settle</button>
{/snippet}

<PhoneSheet
	{open}
	title={page === 'rename' ? 'Rename' : page === 'snooze' ? 'Snooze chat' : title}
	label={page === 'rename' ? 'Rename chat' : page === 'snooze' ? 'Snooze chat' : 'Chat actions'}
	marker="drawerChatActions"
	initialFocus=".phone-menu-lead"
	onBack={page ? () => (page = null) : undefined}
	{onClose}
>
	{#if page === 'rename'}
		<form class="phone-sheet-form" onsubmit={saveName}>
			<input type="text" aria-label="Chat name" enterkeyhint="done" bind:value={renameValue} use:focusField />
			<button type="submit" class="phone-sheet-action" disabled={!renameValue.trim()}>Save</button>
		</form>
	{:else if page === 'snooze'}
		<SnoozePicker now={openedAt} phone onPick={(at) => move(false, at)} />
	{:else}
		<PhoneMenu label="Chat actions" bind:moreOpen>
			{#snippet lead()}
				{#if returns}
					<button type="button" class="phone-menu-lead" aria-label="Move chat to Active" onclick={() => move(true)}>Move to Active</button>
				{:else if settles}
					{@render settle('phone-menu-lead')}
				{/if}
			{/snippet}
			{#if moves.includes('snooze')}
				<button type="button" class="phone-sheet-row" onclick={onSnooze ?? (() => (page = 'snooze'))}>Snooze</button>
			{/if}
			<button type="button" class="phone-sheet-row" onclick={() => { renameValue = chat?.title ?? ''; page = 'rename'; }}>Rename</button>
			<button type="button" class="phone-sheet-row" onclick={() => act(forkSessionTo)}>Fork</button>
			{#snippet more()}
				{#if returns && settles}{@render settle('phone-sheet-row')}{/if}
				<button type="button" class="phone-sheet-row" onclick={() => act(copySessionId)}>Copy chat ID</button>
				<button type="button" class="phone-sheet-row danger" onclick={() => (confirmDelete = true)}>Delete</button>
			{/snippet}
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
