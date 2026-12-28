<script lang="ts">
	/**
	 * SessionTitleMenu — the bound chat's actions (Rename / Fork / Copy session
	 * ID / Export / Delete; on the always-on agent's conversation, Rename names
	 * the agent and Retire agent takes Delete's place).
	 *
	 * Export (private backup and sharing copy) shows once the chat has messages.
	 * On a desktop the same rows also open from a right-click on a sidebar row
	 * (SessionContextMenu); both draw them with SessionActionsMenu.
	 *
	 * `crumb` (desktop StudioTopBar): the title itself is the trigger and opens
	 * a compact text-row menu under it. Unbound "New Chat" and non-chat pages
	 * pass a null sessionId and render as a plain non-interactive title with
	 * the same visual weight.
	 *
	 * `head` and `edge` (the desktop chat, which has no bar) are the same trigger
	 * and menu as the large title that starts the transcript (ChatHead) and as
	 * the small one on its top edge (ChatEdge).
	 *
	 * `sheet` (the phone's one-bar AppTopBar): one button fills the bar's middle,
	 * the title and its chevron on line one; the bar lays the worker's name over
	 * the button's second line. It opens a PhoneSheet named after the chat with a
	 * PhoneMenu of rows one size, each with an icon: Rename, Fork and the chat ID
	 * (Move to Active first on a settled chat); More has the other workers, the
	 * exports, the worker and Delete. Settle and Snooze are swipes on the chat's
	 * row in the list. Renders nothing for an unbound chat.
	 */
	import { onDestroy, tick, untrack } from 'svelte';
	import { Check, ChevronDown, Copy, GitFork, Inbox, Monitor, MonitorUp, Pencil, Power, Trash2 } from 'lucide-svelte';
	import ConfirmDialog from '$lib/components/ui/ConfirmDialog.svelte';
	import PhoneSheet from '$lib/components/ui/PhoneSheet.svelte';
	import PhoneMenu from '$lib/components/ui/PhoneMenu.svelte';
	import { sessions } from '$lib/stores/app-data.svelte';
	import { workerInstalls, refreshWorkerPresence } from '$lib/stores/worker-presence';
	import { forkTargets, type ForkTarget } from './fork-targets';
	import { activeSession } from '$lib/stores/active-session';
	import ChatExportActions from './ChatExportActions.svelte';
	import SessionActionsMenu from './SessionActionsMenu.svelte';
	import { cardActions } from './session-card-data';
	import {
		copySessionId,
		deleteSessionById,
		forkSessionTo,
		moveChat,
		pinnedAgentChat,
		renameSessionTo,
		retireAgent,
		RETIRE_AGENT_CONFIRM
	} from './session-actions';
	import { notify } from '$lib/stores/notifications';
	import { copyText, COPY_ERROR_MESSAGE } from '$lib/utils/clipboard';
	import { openHeaderDropdown, toggleDropdown, closeDropdown } from '$lib/stores/header-dropdowns';

	interface Props {
		/** Displayed label (session title, or the page name when inert). */
		title: string;
		/** Bound session id. Null/empty → no menu, just the title text. */
		sessionId: string | null;
		/** Desktop breadcrumb menu, or the phone bar's title button + bottom sheet. */
		variant?: 'crumb' | 'head' | 'edge' | 'sheet';
		/** Sheet only: the project named after the chat's title. */
		projectLabel?: string | null;
		/** Sheet only: the worker this phone is connected to, in words, and what its row opens. */
		worker?: { label: string; onOpen: () => void } | null;
		/** Sheet only: id of the text that describes the title button (the worker line). */
		describedBy?: string;
	}

	let {
		title,
		sessionId = null,
		variant = 'crumb',
		projectLabel = null,
		worker = null,
		describedBy
	}: Props = $props();

	const bound = $derived(!!sessionId);
	/** The large and the small title are both there while one takes over from the other. */
	const menuId = $derived(variant === 'edge' ? 'session-title-edge' as const : 'session-title' as const);
	const open = $derived($openHeaderDropdown === menuId);
	const sheet = $derived(variant === 'sheet');
	const headWords = $derived.by(() => {
		// Of an endless last word only the end stays whole, or a line would hold nothing else.
		const at = Math.max(title.trimEnd().lastIndexOf(' ') + 1, title.length - 20);
		return { rest: title.slice(0, at), last: title.slice(at) };
	});
	/** The large title has two lines; one that needs more ends in an ellipsis. */
	let cut = $state(false);
	/** From the text's edge back to where its last visible line ends. */
	let cutBack = $state(0);
	function watchCut(text: HTMLElement) {
		void title;
		const read = () => {
			cut = text.scrollHeight > text.clientHeight + 4;
			if (!cut) return;
			const box = text.getBoundingClientRect(), size = parseFloat(getComputedStyle(text).fontSize);
			const words = document.createRange();
			words.selectNodeContents(text);
			const last = [...words.getClientRects()].filter((r) => r.top < box.bottom - size / 2 && r.bottom > box.bottom - size / 2);
			const end = Math.max(...last.map((r) => r.right)) + size * 0.85; // and its ellipsis
			cutBack = last.length ? Math.max(0, Math.round(box.right - end)) : 0;
		};
		read();
		if (typeof ResizeObserver === 'undefined') return;
		const observer = new ResizeObserver(read);
		observer.observe(text);
		return () => observer.disconnect();
	}
	/** Exports need this chat's transcript loaded, with something in it. */
	const canExport = $derived(
		!!sessionId && $activeSession.sessionId === sessionId && ($activeSession.messages?.length ?? 0) > 0
	);

	let rootRef = $state<HTMLDivElement | null>(null);
	let triggerRef = $state<HTMLButtonElement | null>(null);
	let menuRef = $state<HTMLDivElement | null>(null);
	let sheetBody = $state<HTMLElement | null>(null);
	let renaming = $state(false);
	let renameValue = $state('');
	let pendingDelete = $state(false);
	/** "Retire agent…" is waiting for its confirmation. */
	let pendingRetire = $state(false);
	/** The menu shows the workers to fork to instead of the actions. */
	let pickingWorker = $state(false);
	/** Sheet: the page opened from its list. */
	let sheetPage = $state<'fork' | null>(null);
	let sheetOpenedAt = $state(Date.now());
	let copiedId = $state(false);
	/** The always-on agent's conversation: Rename names the agent, no Delete (see pinnedAgentChat). */
	const pinned = $derived(pinnedAgentChat(sessionId));
	const renameLabel = $derived(pinned ? 'Rename agent' : 'Rename chat');

	// The owner decides, as on the runner badge; instance_id only counts on a
	// row with no owner.
	const sessionRow = $derived(($sessions ?? []).find((s) => s.id === sessionId) ?? null);
	const targets = $derived(
		forkTargets(
			$workerInstalls,
			sessionRow?.owner_device_id || sessionRow?.instance_id || null,
			sessionRow?.is_remote ?? false
		)
	);

	// Each opening reloads presence: a worker that came online since the list
	// was loaded must be offered, and nothing else may be polling it.
	$effect(() => {
		if (!open) {
			pickingWorker = false;
			return;
		}
		sheetPage = null;
		moreOpen = false;
		copiedId = false;
		sheetOpenedAt = Date.now();
		void refreshWorkerPresence().catch(() => {});
	});

	// A settled or snoozed chat can come back. The agent's conversation and a
	// subagent's transcript have no row in the list, so nothing to move.
	const returns = $derived(
		sheet && !!sessionRow && !sessionRow.hidden && !pinned && cardActions(sessionRow, sheetOpenedAt)[0] !== 'settle'
	);
	const SHEET_TITLE = { fork: 'Fork to another worker' } as const;
	const ICON = { size: 20, strokeWidth: 1.8, 'aria-hidden': 'true' } as const;

	/** Stays as it was while one of the sheet's pages is up, so Back lands on the row that opened it. */
	let moreOpen = $state(false);

	function closeMenu() {
		closeDropdown(menuId);
	}

	function toggleMenu() {
		if (!bound || (renaming && !sheet)) return;
		toggleDropdown(menuId);
	}

	/** Sheet: every way of closing drops an unsaved rename. PhoneSheet hands focus back. */
	function closeSheet() {
		cancelRename();
		closeMenu();
	}

	/** Changing page removes the focused row; the new page's first control takes over. */
	async function showPage(page: typeof sheetPage) {
		const from = sheetPage;
		sheetPage = page;
		await tick();
		const opener = page === null && from ? sheetBody?.querySelector<HTMLElement>(`[data-opens="${from}"]`) : null;
		(opener ?? sheetBody?.querySelector<HTMLElement>('button:not(:disabled)'))?.focus({ preventScroll: true });
	}

	/** Back to Active; the chat stays open. */
	function bringBack() {
		const chat = sessionRow;
		closeSheet();
		if (chat) void moveChat(chat.id, true);
	}

	/** The worker sheet opens once this one has given up its Back step. */
	async function openWorker() {
		closeSheet();
		await tick();
		worker?.onOpen();
	}

	// Drops a half-typed rename when something else (another header panel)
	// closes the sheet.
	$effect(() => {
		if (sheet && !open && renaming) cancelRename();
	});

	// Whenever the chat is not a known ordinary one (the assistant home, or its
	// identity was lost on an owner change): drop the menu and any half-done action.
	$effect(() => {
		if (bound) return;
		if (open) closeMenu();
		if (renaming) cancelRename();
		if (pendingDelete) pendingDelete = false;
		if (pendingRetire) pendingRetire = false;
	});

	// Register outside-click / Escape on the next frame so the opening click
	// (on the title, inside this root) cannot immediately close the menu again.
	// The phone's sheet closes itself (PhoneSheet).
	$effect(() => {
		if (!open || sheet) return;
		let raf = requestAnimationFrame(() => {
			window.addEventListener('click', onDocClick);
		});
		window.addEventListener('keydown', onKeydown);
		return () => {
			cancelAnimationFrame(raf);
			window.removeEventListener('click', onDocClick);
			window.removeEventListener('keydown', onKeydown);
		};
	});

	/** Desktop: Tabbing off either end of the menu closes it and returns to
	 *  the title, as if the menu sat right after it. */
	function tabOutOfMenu() {
		closeMenu();
		triggerRef?.focus({ preventScroll: true });
	}

	function onDocClick(e: MouseEvent) {
		// The menu floats in <body>, outside this root.
		const target = e.target as Node;
		// A row the click itself removed (Back swaps the worker list out).
		if (!target.isConnected) return;
		if (rootRef && !rootRef.contains(target) && !menuRef?.contains(target)) closeMenu();
	}

	function onKeydown(e: KeyboardEvent) {
		if (e.key === 'Escape' && open) {
			e.preventDefault();
			e.stopPropagation();
			closeMenuKeepingFocus();
		}
	}

	/** Desktop: a focused row is about to unmount, so hand focus back to the title. */
	function closeMenuKeepingFocus() {
		const focusInside = !!menuRef && menuRef.contains(document.activeElement);
		closeMenu();
		if (focusInside) triggerRef?.focus({ preventScroll: true });
	}

	function focusSelect(node: HTMLInputElement) {
		node.focus();
		node.select();
	}

	function storedTitle(): string {
		if (sessionId && activeSession.current.sessionId === sessionId) {
			return activeSession.current.title || '';
		}
		return title;
	}

	function startRename() {
		// The sheet keeps itself open and edits the title it shows.
		if (!sheet) closeMenu();
		renaming = true;
		renameValue = storedTitle();
	}

	function cancelRename() {
		renaming = false;
		renameValue = '';
	}

	/** Sheet: Back leaves the field and lands on the row that opened it. */
	async function leaveRename() {
		cancelRename();
		await tick();
		sheetBody?.querySelector<HTMLElement>('[data-opens="rename"]')?.focus({ preventScroll: true });
	}

	async function commitRename() {
		if (!renaming || !sessionId || !bound) return;
		const next = renameValue;
		const current = storedTitle();
		cancelRename();
		if (sheet) closeSheet();
		await renameSessionTo(sessionId, next, current);
	}

	function handleRenameKeydown(event: KeyboardEvent) {
		event.stopPropagation();
		if (sheet && event.key === 'Escape') {
			// Escape leaves the edit, not the sheet.
			event.preventDefault();
			void leaveRename();
			return;
		}
		if (event.key === 'Enter') {
			event.preventDefault();
			commitRename();
		} else if (event.key === 'Escape') {
			event.preventDefault();
			cancelRename();
		}
	}

	async function handleFork(target?: ForkTarget) {
		if (!sessionId || !bound) return;
		if (sheet) closeSheet();
		else closeMenu();
		await forkSessionTo(sessionId, target);
	}

	function handleCopyId() {
		if (!sessionId || !bound) return;
		// Copy before closing: the write must run inside the click.
		void copySessionId(sessionId);
		closeMenuKeepingFocus();
	}

	/** Sheet: the row itself says it copied; the bell's list is closed here. */
	async function copyChatId() {
		if (!sessionId) return;
		try {
			await copyText(sessionId);
			copiedId = true;
		} catch {
			notify.banner(COPY_ERROR_MESSAGE, { severity: 'error', persist: false, duration_ms: 8000 });
		}
	}

	// Sheet: Android Back answers Delete and Retire with Cancel (ConfirmDialog).
	// The question also goes when another chat opens under it: it named the chat
	// it was asked about.
	let askedAbout: string | null = null;
	const asking = $derived(sheet && (pendingDelete || pendingRetire));
	function cancelAsking() {
		pendingDelete = pendingRetire = false;
	}
	$effect.pre(() => {
		if (asking && sessionId !== askedAbout) untrack(cancelAsking);
	});

	/** The sheet gives up its Back step before the question takes one. */
	async function leaveForQuestion() {
		if (!sheet) {
			closeMenu();
			return;
		}
		askedAbout = sessionId;
		closeSheet();
		await tick();
	}

	async function startDelete() {
		await leaveForQuestion();
		pendingDelete = true;
	}

	async function confirmDelete() {
		if (!sessionId || !bound) return;
		const id = sessionId;
		pendingDelete = false;
		await deleteSessionById(id);
	}

	function cancelDelete() {
		pendingDelete = false;
	}

	async function startRetire() {
		await leaveForQuestion();
		pendingRetire = true;
	}

	async function confirmRetire() {
		pendingRetire = false;
		await retireAgent(sessionId);
	}

	onDestroy(() => closeDropdown(menuId));
</script>

{#snippet headCaret(back = 0)}<ChevronDown class="title-caret" size={20} strokeWidth={2} aria-hidden="true" style={back ? `translate: -${back}px 0` : undefined} />{/snippet}

{#if sheet}
	{#if bound}
		<button
			type="button"
			class="chev-trigger"
			class:open
			onclick={toggleMenu}
			title={title}
			aria-label={`Chat actions: ${title}`}
			aria-describedby={describedBy}
			aria-haspopup="dialog"
			aria-expanded={open}
		>
			<span class="chev-line">
				<span class="chev-title">{title}</span>
				<ChevronDown size={18} strokeWidth={1.8} aria-hidden="true" />
			</span>
		</button>
		<PhoneSheet
			{open}
			title={renaming ? 'Rename' : sheetPage ? SHEET_TITLE[sheetPage] : title}
			label={renaming ? renameLabel : sheetPage ? SHEET_TITLE[sheetPage] : 'Chat actions'}
			subtitle={renaming || sheetPage ? undefined : (projectLabel ?? undefined)}
			marker="chatActionsSheet"
			initialFocus=".phone-sheet-row"
			onBack={renaming ? leaveRename : sheetPage ? () => void showPage(null) : undefined}
			onClose={closeSheet}
		>
			<div bind:this={sheetBody}>
				{#if renaming}
					<form class="phone-sheet-form" onsubmit={(e) => { e.preventDefault(); void commitRename(); }}>
						<input type="text" enterkeyhint="done" bind:value={renameValue} use:focusSelect onkeydown={handleRenameKeydown} aria-label={renameLabel} />
						<button type="submit" class="phone-sheet-action" disabled={!renameValue.trim()}>Save</button>
					</form>
				{:else if sheetPage === 'fork'}
					<PhoneMenu label="Fork to another worker">
						{#each targets as target (target.id)}
							<button type="button" class="phone-sheet-row" disabled={!target.online} onclick={() => handleFork(target)}>
								<span class="grow">{target.label}</span>{#if !target.online}<span class="value">offline</span>{/if}
							</button>
						{/each}
					</PhoneMenu>
				{:else}
					<PhoneMenu label="Chat actions" icons bind:moreOpen>
						{#if returns}
							<button type="button" class="phone-sheet-row" aria-label="Move chat to Active" onclick={bringBack}><Inbox {...ICON} />Move to Active</button>
						{/if}
						<button type="button" class="phone-sheet-row" data-opens="rename" aria-label={renameLabel} onclick={startRename}><Pencil {...ICON} />Rename</button>
						<button type="button" class="phone-sheet-row" aria-label="Fork chat" onclick={() => handleFork()}><GitFork {...ICON} />Fork</button>
						<button type="button" class="phone-sheet-row" onclick={copyChatId}>{#if copiedId}<Check {...ICON} />{:else}<Copy {...ICON} />{/if}<span aria-live="polite">{copiedId ? 'Chat ID copied' : 'Copy chat ID'}</span></button>
						{#snippet more()}
							{#if targets.length}
								<button type="button" class="phone-sheet-row" data-opens="fork" onclick={() => showPage('fork')}><MonitorUp {...ICON} />Fork to another worker</button>
							{/if}
							{#if canExport && sessionId}
								<ChatExportActions {sessionId} sheet onStart={closeSheet} />
							{/if}
							{#if worker}
								<button type="button" class="phone-sheet-row" onclick={openWorker}><Monitor {...ICON} /><span class="grow">{worker.label}</span></button>
							{/if}
							{#if pinned}
								<button type="button" class="phone-sheet-row danger" onclick={startRetire}><Power {...ICON} />Retire agent</button>
							{:else}
								<button type="button" class="phone-sheet-row danger" onclick={startDelete}><Trash2 {...ICON} />Delete</button>
							{/if}
						{/snippet}
					</PhoneMenu>
				{/if}
			</div>
		</PhoneSheet>
	{/if}
{:else}
<div
	bind:this={rootRef}
	class="title-menu"
	class:crumb={variant === 'crumb'}
	class:head={variant === 'head'}
	class:edge={variant === 'edge'}
	class:long={variant === 'head' && title.length > 64}
>
	<div class="title-anchor" role={variant === 'head' ? 'heading' : undefined} aria-level={variant === 'head' ? 1 : undefined}>
		{#if renaming && bound}
			<input
				class="rename-input"
				type="text"
				bind:value={renameValue}
				use:focusSelect
				onkeydown={handleRenameKeydown}
				onblur={commitRename}
				aria-label={renameLabel}
			/>
		{:else if bound}
			<button
				bind:this={triggerRef}
				type="button"
				class="title-trigger"
				class:open
				class:cut
				onclick={toggleMenu}
				title={title}
				aria-haspopup="menu"
				aria-expanded={open}
				aria-current="page"
			>
				{#if variant === 'head'}
					<!-- The caret stays with the last word, wherever the line breaks. -->
					<span class="title-text" {@attach watchCut}>{headWords.rest}<span class="nb">{headWords.last}{#if !cut}{@render headCaret()}{/if}</span></span>
					{#if cut}{@render headCaret(cutBack)}{/if}
				{:else}
					<span class="title-text">{title}</span>
					<ChevronDown class="title-caret" size={variant === 'edge' ? 15 : 13} strokeWidth={2} aria-hidden="true" />
				{/if}
			</button>
		{:else}
			<span class="title-trigger" aria-current="page">{title}</span>
		{/if}

		{#if open && bound && !renaming && sessionId}
			<SessionActionsMenu
				{sessionId}
				anchor={triggerRef}
				{targets}
				{canExport}
				bind:pickingWorker
				bind:menuEl={menuRef}
				onRename={startRename}
				onFork={handleFork}
				onCopyId={handleCopyId}
				onDelete={startDelete}
				onRetire={startRetire}
				onExportStart={closeMenuKeepingFocus}
				onTabOut={tabOutOfMenu}
			/>
		{/if}
	</div>
</div>
{/if}

<ConfirmDialog
	open={pendingDelete}
	title={sheet ? 'Delete chat' : 'Delete session'}
	message={`Delete "${title}"?`}
	confirmLabel="Delete"
	danger
	onConfirm={confirmDelete}
	onCancel={cancelDelete}
/>

<ConfirmDialog
	open={pendingRetire}
	title={RETIRE_AGENT_CONFIRM.title}
	message={RETIRE_AGENT_CONFIRM.message}
	confirmLabel={RETIRE_AGENT_CONFIRM.confirmLabel}
	danger
	onConfirm={confirmRetire}
	onCancel={() => (pendingRetire = false)}
/>

<style>
	.title-menu {
		min-width: 0;
		max-width: 100%;
	}
	.title-menu.crumb {
		flex: 0 1 auto;
	}
	.title-anchor {
		position: relative;
		min-width: 0;
		max-width: 100%;
	}

	.title-trigger {
		display: block;
		max-width: 100%;
		min-width: 0;
		border: none;
		background: transparent;
		padding: 0;
		margin: 0;
		font-family: inherit;
		color: var(--foreground);
		white-space: nowrap;
		overflow: hidden;
		text-overflow: ellipsis;
		text-align: inherit;
	}
	.crumb .title-trigger {
		font-size: 13.5px;
		font-weight: 500;
		letter-spacing: -0.008em;
	}

	button.title-trigger {
		display: inline-flex;
		align-items: center;
		gap: 4px;
		cursor: pointer;
		border-radius: 8px;
		color: var(--muted-foreground);
		transition: color 0.13s ease;
	}
	button.title-trigger .title-text {
		min-width: 0;
		overflow: hidden;
		text-overflow: ellipsis;
		white-space: nowrap;
	}
	button.title-trigger :global(.title-caret) {
		flex: none;
		opacity: 0.85;
	}
	.crumb button.title-trigger {
		/* The negative inline margins preserve breadcrumb spacing, so include
		   their 12px overhang in the button width instead of clipping every title. */
		max-width: calc(100% + 12px);
		padding: 3px 6px;
		margin: -3px -6px;
	}
	/* The desktop chat's own titles: large at the start of the transcript, small
	   on its top edge. */
	.title-menu.head { --head-size: 30px; --head-line: 38px; }
	.title-menu.head.long { --head-size: 24px; --head-line: 32px; }
	.head .title-trigger { display: block; width: fit-content; font-size: var(--head-size); line-height: var(--head-line); font-weight: 640; letter-spacing: -0.032em; text-align: left; white-space: normal; color: var(--foreground); }
	.head button.title-trigger .title-text { display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; line-clamp: 2; white-space: normal; overflow-wrap: anywhere; }
	/* A title cut short has the caret after its cut, not in the part that is gone. */
	.head button.title-trigger.cut { display: flex; align-items: flex-end; }
	.head .cut :global(.title-caret) { margin: 0 0 calc((var(--head-line) - 20px) / 2 - 1px) 2px; color: var(--muted-foreground); }
	.head .nb { white-space: nowrap; }
	.head .nb :global(.title-caret) { display: inline-block; margin-left: 6px; vertical-align: -2px; color: var(--muted-foreground); }
	.edge .title-trigger { font-size: 14.5px; font-weight: 600; letter-spacing: -0.01em; color: var(--foreground); }
	.title-menu.edge { flex: 0 1 auto; }
	.edge button.title-trigger { gap: 5px; height: 32px; padding: 0 8px; margin: 0 -8px; max-width: calc(100% + 16px); }
	.edge button.title-trigger:hover, .edge button.title-trigger.open { background: var(--accent); }
	.edge button.title-trigger :global(.title-caret) { color: var(--muted-foreground); }
	.head .rename-input { height: calc(var(--head-line) + 8px); width: calc(100% + 18px); margin: -4px -9px; padding: 0 8px; font-size: var(--head-size); font-weight: 640; letter-spacing: -0.032em; border-radius: 12px; }
	.edge .rename-input { width: min(420px, 60vw); height: 32px; margin: 0 -8px; padding: 0 8px; font-size: 14.5px; font-weight: 600; }

	button.title-trigger:hover,
	button.title-trigger.open {
		color: var(--foreground);
	}
	button.title-trigger:focus-visible {
		outline: 2px solid var(--ring);
		outline-offset: 2px;
	}

	.rename-input {
		display: block;
		width: 100%;
		min-width: 8ch;
		height: 26px;
		padding: 2px 6px;
		border: 1px solid var(--ring);
		border-radius: 6px;
		background: var(--background);
		color: var(--foreground);
		font: inherit;
		font-size: 13px;
		outline: none;
	}

	/* ── Phone one-bar: the title button and its sheet ───────────────────── */
	/* Fills the bar's middle, so the title, the chevron and the worker line
	   under them are one target. The bar sets the title's font. */
	.chev-trigger {
		display: flex;
		align-items: flex-start;
		width: 100%;
		height: 100%;
		min-height: 44px;
		padding: 8px 2px 0 4px;
		border: 0;
		border-radius: 8px;
		background: transparent;
		color: var(--foreground);
		font: inherit;
		letter-spacing: inherit;
		text-align: left;
		cursor: pointer;
		transition: background-color 150ms ease;
		-webkit-tap-highlight-color: transparent;
	}
	.chev-line { display: flex; align-items: center; gap: 5px; min-width: 0; height: 21px; }
	/* The chevron sits right after the text however long that is. */
	.chev-title { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
	.chev-line :global(svg) { flex: none; color: var(--muted-foreground); transition: transform 200ms cubic-bezier(0.22, 1, 0.36, 1); }
	.chev-trigger:active { background: var(--active-overlay, var(--hover-overlay)); }
	.chev-trigger.open :global(svg) { transform: rotate(180deg); }
	.chev-trigger:focus-visible { outline: 2px solid var(--ring); outline-offset: -2px; }

	@media (prefers-reduced-motion: reduce) {
		button.title-trigger,
		.chev-trigger,
		.chev-line :global(svg) { transition: none; }
	}
</style>
