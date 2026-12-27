<script lang="ts">
	/**
	 * SessionContextMenu — a sidebar row's right-click menu: the same actions as
	 * the header's session-title menu (SessionActionsMenu draws both), for any
	 * chat in the list, open or not.
	 *
	 * It opens at the cursor (or under the row, from the keyboard's menu key),
	 * and closes on a press or scroll outside it, Escape, a resize, or another
	 * header dropdown opening. Rename swaps the rows for a title field in the
	 * same spot; Delete asks first. Focus goes back to the row on close.
	 */
	import { onDestroy, onMount, tick } from 'svelte';
	import type { Session } from '$lib/api/client';
	import ConfirmDialog from '$lib/components/ui/ConfirmDialog.svelte';
	import { floatingMenu } from '$lib/components/ui/floating-menu';
	import { activeSession } from '$lib/stores/active-session';
	import { workerInstalls, refreshWorkerPresence } from '$lib/stores/worker-presence';
	import { openHeaderDropdown, openDropdown, closeDropdown } from '$lib/stores/header-dropdowns';
	import { forkTargets, type ForkTarget } from './fork-targets';
	import SessionActionsMenu from './SessionActionsMenu.svelte';
	import { copySessionId, deleteSessionById, forkSessionTo, pinnedAgentChat, renameSessionTo } from './session-actions';

	interface Props {
		session: Session;
		/** Where the menu opens, in viewport pixels. */
		x: number;
		y: number;
		onClose: () => void;
	}

	let { session, x, y, onClose }: Props = $props();

	let anchorRef = $state<HTMLSpanElement | null>(null);
	let menuRef = $state<HTMLDivElement | null>(null);
	let renameRef = $state<HTMLFormElement | null>(null);
	let pickingWorker = $state(false);
	let renaming = $state(false);
	let renameValue = $state('');
	let pendingDelete = $state(false);

	const title = $derived(session.title?.trim() || 'Untitled');
	const pinned = $derived(pinnedAgentChat(session.id));
	const targets = $derived(
		forkTargets($workerInstalls, session.owner_device_id || session.instance_id || null, session.is_remote ?? false)
	);
	const canExport = $derived(
		(session.turn_count ?? 0) > 0 ||
			($activeSession.sessionId === session.id && ($activeSession.messages?.length ?? 0) > 0)
	);

	// One menu at a time: opening this closes the header's, and theirs close this.
	let registered = false;
	onMount(() => {
		openDropdown('session-row-menu');
		registered = true;
		// A worker that came online since the list was loaded must be offered.
		void refreshWorkerPresence().catch(() => {});
	});
	$effect(() => {
		if (registered && $openHeaderDropdown !== 'session-row-menu' && !pendingDelete) dismiss();
	});
	onDestroy(() => {
		closeDropdown('session-row-menu');
		// Torn down mid-rename by the sidebar itself (Ctrl+B collapses it, or
		// another page takes the panel): keep the typed title, as a click away does.
		if (renaming) saveRename();
	});

	function rowButton(): HTMLElement | null {
		const frame = [...document.querySelectorAll<HTMLElement>('[data-session-card]')]
			.find((el) => el.dataset.sessionCard === session.id);
		return frame?.querySelector<HTMLElement>('.scard') ?? null;
	}

	/** Close, handing focus back to the row when it was inside the menu. The
	 *  row is found first: once `onClose` clears the sidebar's menu state,
	 *  `session` no longer names this chat. */
	function close(returnFocus = true) {
		const inside = !!document.activeElement && (!!menuRef?.contains(document.activeElement) || !!renameRef?.contains(document.activeElement));
		const row = returnFocus && inside ? rowButton() : null;
		onClose();
		row?.focus({ preventScroll: true });
	}

	function inMenu(target: EventTarget | null): boolean {
		return target instanceof Node && (!!menuRef?.contains(target) || !!renameRef?.contains(target));
	}

	/** Leave without a choice (a press or scroll elsewhere, a resize, another
	 *  menu): a title being typed is kept, as the header's rename keeps it on
	 *  blur. Focus stays where the user went. Only Escape drops the edit. */
	function dismiss() {
		if (renaming) commitRename(false);
		else close(false);
	}

	$effect(() => {
		if (pendingDelete) return;
		const onPointerDown = (e: PointerEvent) => {
			if (!inMenu(e.target)) dismiss();
		};
		const onScroll = (e: Event) => {
			if (!inMenu(e.target)) dismiss();
		};
		const onKeydown = (e: KeyboardEvent) => {
			if (e.key !== 'Escape' || renaming) return;
			e.preventDefault();
			e.stopPropagation();
			close();
		};
		const onResize = () => dismiss();
		window.addEventListener('pointerdown', onPointerDown, true);
		window.addEventListener('scroll', onScroll, { capture: true, passive: true });
		window.addEventListener('keydown', onKeydown, true);
		window.addEventListener('resize', onResize);
		return () => {
			window.removeEventListener('pointerdown', onPointerDown, true);
			window.removeEventListener('scroll', onScroll, { capture: true } as EventListenerOptions);
			window.removeEventListener('keydown', onKeydown, true);
			window.removeEventListener('resize', onResize);
		};
	});

	/** The chat being renamed and its title when the rename began, kept here:
	 *  the menu can be torn down after the sidebar has dropped `session`. */
	let renameTarget: { id: string; current: string } | null = null;

	function startRename() {
		renameTarget = { id: session.id, current: session.title ?? '' };
		renameValue = renameTarget.current;
		renaming = true;
	}

	/** Save the typed title once, whatever ends the rename. */
	function saveRename() {
		const target = renameTarget;
		renameTarget = null;
		renaming = false;
		if (target) void renameSessionTo(target.id, renameValue, target.current);
	}

	function commitRename(returnFocus = true) {
		if (!renaming) return;
		saveRename();
		close(returnFocus);
	}

	function handleRenameKeydown(event: KeyboardEvent) {
		event.stopPropagation();
		if (event.key === 'Enter') {
			event.preventDefault();
			commitRename();
		} else if (event.key === 'Escape') {
			event.preventDefault();
			renameTarget = null;
			renaming = false;
			close();
		}
	}

	function focusSelect(node: HTMLInputElement) {
		// The form's floatingMenu moves it into <body> after this child action
		// runs, and a browser blurs a focused field it moves: that blur would
		// save and close the rename the moment it opened. Focus after the move.
		queueMicrotask(() => {
			if (!node.isConnected) return;
			node.focus();
			node.select();
		});
	}

	function handleFork(target?: ForkTarget) {
		const id = session.id;
		close();
		void forkSessionTo(id, target);
	}

	function handleCopyId() {
		// Copy before closing: the write must run inside the click.
		void copySessionId(session.id);
		close();
	}

	function startDelete() {
		pendingDelete = true;
	}

	function confirmDelete() {
		const id = session.id;
		pendingDelete = false;
		onClose();
		void deleteSessionById(id);
	}

	function cancelDelete() {
		// The Delete item that had focus is gone: hand focus to the chat's row,
		// after the dialog's focus trap has put it back where it opened (<body>).
		const row = rowButton();
		pendingDelete = false;
		onClose();
		void tick().then(() => row?.focus({ preventScroll: true }));
	}
</script>

<span bind:this={anchorRef} class="point" style:left="{x}px" style:top="{y}px" aria-hidden="true"></span>

{#if renaming}
	<form
		bind:this={renameRef}
		class="rename"
		use:floatingMenu={{ anchor: anchorRef, align: 'start', gap: 0 }}
		onsubmit={(e) => { e.preventDefault(); commitRename(); }}
	>
		<input
			class="rename-input"
			type="text"
			bind:value={renameValue}
			use:focusSelect
			onkeydown={handleRenameKeydown}
			onblur={() => commitRename(false)}
			aria-label={pinned ? 'Rename agent' : 'Rename chat'}
		/>
	</form>
{:else if !pendingDelete}
	<SessionActionsMenu
		sessionId={session.id}
		anchor={anchorRef}
		{targets}
		{canExport}
		bind:pickingWorker
		bind:menuEl={menuRef}
		onRename={startRename}
		onFork={handleFork}
		onCopyId={handleCopyId}
		onDelete={startDelete}
		onExportStart={() => close()}
		onTabOut={() => close()}
	/>
{/if}

<ConfirmDialog
	open={pendingDelete}
	title="Delete session"
	message={`Delete "${title}"?`}
	confirmLabel="Delete"
	danger
	onConfirm={confirmDelete}
	onCancel={cancelDelete}
/>

<style>
	/* A zero-size point under the cursor for the menu to hang from. */
	.point {
		position: fixed;
		width: 0;
		height: 0;
		pointer-events: none;
	}
	.rename {
		width: 280px;
		max-width: calc(100vw - 16px);
		padding: 4px;
		background: var(--card);
		border: 1px solid var(--menu-border);
		border-radius: var(--menu-radius);
		box-shadow: var(--menu-shadow);
	}
	.rename-input {
		display: block;
		box-sizing: border-box;
		width: 100%;
		height: 30px;
		padding: 2px 8px;
		border: 1px solid var(--ring);
		border-radius: var(--menu-row-radius, 6px);
		background: var(--background);
		color: var(--foreground);
		font: inherit;
		font-size: 13px;
		outline: none;
	}
</style>
