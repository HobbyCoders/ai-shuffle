<script lang="ts">
	/**
	 * SessionActionsMenu — the desktop list of one chat's actions: Rename, Fork,
	 * Fork to another worker, Copy session ID, the exports, Delete.
	 *
	 * Two menus show it: the header's session title (SessionTitleMenu) and a
	 * sidebar row's right-click menu (SessionContextMenu). Each host owns its
	 * open state, its outside-click and Escape handling, and what Rename and
	 * Delete do; this component draws the rows and floats them at `anchor`.
	 *
	 * Focus moves to the first row on open (the menu floats at the end of
	 * <body>, outside the page's tab order), and Tabbing off either end calls
	 * `onTabOut`, as if the menu sat right after whatever opened it. Swapping to
	 * or from the worker list removes the focused row, so focus moves to the
	 * first row of the new list.
	 */
	import { ChevronLeft, Copy, GitFork, Pencil, Power, Trash2 } from 'lucide-svelte';
	import { floatingMenu } from '$lib/components/ui/floating-menu';
	import ChatExportActions from './ChatExportActions.svelte';
	import type { ForkTarget } from './fork-targets';
	import { pinnedAgentChat } from './session-actions';

	interface Props {
		sessionId: string;
		/** Element the menu hangs from (the title, or a point under the cursor). */
		anchor: HTMLElement | null;
		/** Workers a fork can move to; none hides the item. */
		targets: ForkTarget[];
		/** The chat has messages, so the export rows apply. */
		canExport: boolean;
		/** The menu shows the workers to fork to instead of the actions. */
		pickingWorker?: boolean;
		/** The floated menu element, for the host's outside-click check. */
		menuEl?: HTMLDivElement | null;
		onRename: () => void;
		onFork: (target?: ForkTarget) => void;
		onCopyId: () => void;
		onDelete: () => void;
		/** "Retire agent…" on the agent's conversation; omitted, the row is not offered. */
		onRetire?: () => void;
		/** An export started: the host closes the menu, keeping focus. */
		onExportStart: () => void;
		/** Tab left the first or last row. */
		onTabOut: () => void;
	}

	let {
		sessionId,
		anchor,
		targets,
		canExport,
		pickingWorker = $bindable(false),
		menuEl = $bindable(null),
		onRename,
		onFork,
		onCopyId,
		onDelete,
		onRetire,
		onExportStart,
		onTabOut
	}: Props = $props();

	// The always-on agent's conversation: Rename names the agent, and there is
	// no Delete (the pinned row would open a dead chat).
	const pinned = $derived(pinnedAgentChat(sessionId));

	$effect(() => {
		if (!menuEl) return;
		void pickingWorker;
		const menu = menuEl;
		const items = () => [...menu.querySelectorAll<HTMLElement>('[role="menuitem"]:not(:disabled)')];
		items()[0]?.focus({ preventScroll: true });
		const onTab = (e: KeyboardEvent) => {
			if (e.key !== 'Tab') return;
			const list = items();
			const edge = e.shiftKey ? list[0] : list[list.length - 1];
			if (document.activeElement !== edge) return;
			e.preventDefault();
			onTabOut();
		};
		menu.addEventListener('keydown', onTab);
		return () => menu.removeEventListener('keydown', onTab);
	});
</script>

<!-- One floated menu: picking a worker swaps its rows in place. -->
<div
	bind:this={menuEl}
	class="menu"
	class:picking={pickingWorker}
	role="menu"
	aria-label={pickingWorker ? 'Fork to another worker' : 'Chat actions'}
	use:floatingMenu={{ anchor, align: 'start', gap: 4 }}
>
	{#if pickingWorker}
		<button type="button" class="dropdown-item menu-back" role="menuitem" onclick={() => (pickingWorker = false)}>
			<ChevronLeft size={16} strokeWidth={1.5} aria-hidden="true" />Fork to another worker
		</button>
		<div class="dropdown-divider" role="separator"></div>
		{#each targets as target (target.id)}
			<button type="button" class="dropdown-item worker-item" role="menuitem" disabled={!target.online} onclick={() => onFork(target)}>
				<span class="worker-dot" class:online={target.online} aria-hidden="true"></span><span class="worker-name">{target.label}</span>{#if !target.online}<span class="worker-note">offline</span>{/if}
			</button>
		{/each}
	{:else}
		{#if !pinned}
			<button type="button" class="dropdown-item" role="menuitem" onclick={onRename}>
				<Pencil size={16} strokeWidth={1.5} aria-hidden="true" />Rename chat
			</button>
		{/if}
		<button type="button" class="dropdown-item" role="menuitem" onclick={() => onFork()}>
			<GitFork size={16} strokeWidth={1.5} aria-hidden="true" />Fork chat
		</button>
		{#if targets.length}
			<!-- Keeps the menu open: the click swaps it to the worker list. -->
			<button type="button" class="dropdown-item" role="menuitem" onclick={(e) => { e.stopPropagation(); pickingWorker = true; }}>
				<GitFork size={16} strokeWidth={1.5} aria-hidden="true" />Fork to another worker…
			</button>
		{/if}
		<button type="button" class="dropdown-item" role="menuitem" title={sessionId} onclick={onCopyId}>
			<Copy size={16} strokeWidth={1.5} aria-hidden="true" />Copy session ID
		</button>
		{#if canExport}
			<div class="dropdown-divider" role="separator"></div>
			<ChatExportActions {sessionId} menu onStart={onExportStart} />
		{/if}
		{#if !pinned}
			<div class="dropdown-divider" role="separator"></div>
			<button type="button" class="dropdown-item danger" role="menuitem" onclick={onDelete}>
				<Trash2 size={16} strokeWidth={1.5} aria-hidden="true" />Delete
			</button>
		{:else}
			<div class="dropdown-divider" role="separator"></div>
			<button type="button" class="dropdown-item" role="menuitem" onclick={onRename}>
				<Pencil size={16} strokeWidth={1.5} aria-hidden="true" />Rename…
			</button>
			{#if onRetire}
				<button type="button" class="dropdown-item danger" role="menuitem" onclick={onRetire}>
					<Power size={16} strokeWidth={1.5} aria-hidden="true" />Retire agent…
				</button>
			{/if}
		{/if}
	{/if}
</div>

<style>
	/* Position, z-index and the viewport clamp come from floatingMenu
	   (it lifts the menu into <body> so the main panel cannot clip it). */
	.menu {
		/* Room for the export rows' notes to wrap once at most. */
		width: 280px;
		max-width: calc(100vw - 16px);
		overflow-y: auto;
		background: var(--card);
		border: 1px solid var(--menu-border);
		border-radius: var(--menu-radius);
		box-shadow: var(--menu-shadow);
		padding: 4px;
		z-index: 100;
		animation: dropdown-in 120ms cubic-bezier(0.16, 1, 0.3, 1);
	}

	@keyframes dropdown-in {
		from { opacity: 0; transform: translateY(-4px); }
		to { opacity: 1; transform: translateY(0); }
	}

	.dropdown-item {
		display: flex;
		align-items: center;
		gap: 9px;
		width: 100%;
		min-height: var(--menu-row);
		padding: 7px 10px;
		background: transparent;
		border: none;
		border-radius: var(--menu-row-radius);
		color: var(--foreground);
		font-family: inherit;
		font-size: 13px;
		/* Keep a row on one line: the menu sizes to its widest row, not to a
		   short chat title it hangs from. */
		white-space: nowrap;
		cursor: pointer;
		text-align: left;
		transition: background-color 120ms ease, color 120ms ease;
	}
	.dropdown-item:hover {
		background: var(--hover-overlay);
	}
	.dropdown-item:focus-visible {
		outline: 2px solid var(--ring);
		outline-offset: -2px;
	}
	.dropdown-item :global(svg) {
		flex: none;
		color: var(--muted-foreground);
	}
	.dropdown-item.danger,
	.dropdown-item.danger :global(svg) {
		color: var(--destructive);
	}
	.dropdown-item.danger:hover {
		background: color-mix(in oklch, var(--destructive) 12%, transparent);
	}
	.dropdown-item:disabled {
		color: var(--muted-foreground);
		cursor: default;
	}
	.dropdown-item:disabled:hover { background: transparent; }
	.menu-back {
		gap: 4px;
		color: var(--muted-foreground);
	}

	/* "Fork to another worker" rows: a presence dot, and why a row is greyed. */
	.worker-dot {
		flex: none;
		width: 7px;
		height: 7px;
		margin-right: 8px;
		border-radius: 50%;
		background: var(--muted-foreground);
		opacity: 0.5;
	}
	.worker-dot.online {
		background: var(--success, oklch(0.7 0.15 150));
		opacity: 1;
	}
	/* The worker list sizes to its names (two long ones may differ only at the
	   end); past the cap a name wraps and the offline note stays in view. */
	.menu.picking {
		width: max-content;
		min-width: 280px;
		max-width: min(440px, calc(100vw - 16px));
	}
	.worker-item {
		white-space: normal;
	}
	.worker-name {
		min-width: 0;
		overflow-wrap: anywhere;
	}
	.worker-note {
		flex: none;
		margin-left: auto;
		padding-left: 12px;
		font-size: 12px;
		color: var(--muted-foreground);
	}

	.dropdown-divider {
		height: 1px;
		background: var(--border);
		margin: 4px 0;
	}

	@media (max-width: 639px) {
		.dropdown-item { min-height: 36px; }
	}

	@media (prefers-reduced-motion: reduce) {
		.dropdown-item { transition: none; }
		.menu { animation: none; }
	}
</style>
