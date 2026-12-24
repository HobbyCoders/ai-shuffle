<script lang="ts">
	/**
	 * SessionTitleMenu — the bound chat's actions (Rename / Fork / Copy session
	 * ID / Export / Delete; on the always-on agent's conversation, Retire agent
	 * instead of Rename and Delete).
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
	 * `sheet` (the phone's one-bar AppTopBar): one button fills the bar's middle,
	 * the title and its chevron on line one; the bar lays the worker's name over
	 * the button's second line. It opens a PhoneSheet with the whole title (the
	 * bar can only fit one ellipsized line) above the chat's actions: Settle and
	 * Snooze as on its sidebar row, Rename (in place, inside the sheet), Fork,
	 * the worker, and a page with the chat ID and the exports. Renders nothing
	 * for an unbound chat.
	 */
	import { onDestroy, tick, untrack } from 'svelte';
	import { AlarmClock, Check, ChevronDown, ChevronRight, Copy, FileDown, GitFork, Pencil, Power, Server, Trash2, Undo2 } from 'lucide-svelte';
	import ConfirmDialog from '$lib/components/ui/ConfirmDialog.svelte';
	import PhoneSheet from '$lib/components/ui/PhoneSheet.svelte';
	import { sessions } from '$lib/stores/app-data.svelte';
	import { closeOnBack } from '$lib/navigation/close-on-back.svelte';
	import { workerInstalls, refreshWorkerPresence } from '$lib/stores/worker-presence';
	import { forkTargets, type ForkTarget } from './fork-targets';
	import { activeSession } from '$lib/stores/active-session';
	import ChatExportActions from './ChatExportActions.svelte';
	import SessionActionsMenu from './SessionActionsMenu.svelte';
	import SnoozePicker from './sidebar/SnoozePicker.svelte';
	import { cardActions, snoozeLabel, snoozeUntilMs, type CardAction } from './session-card-data';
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
		variant?: 'crumb' | 'sheet';
		/** Sheet only: the project named under "Chat actions". */
		projectLabel?: string | null;
		/** Sheet only: the worker this phone is connected to, in words, and what its row opens. */
		worker?: { label: string; onOpen: () => void } | null;
		/** Sheet only: id of the text that describes the title button (the worker line). */
		describedBy?: string;
		/** Sheet only: the open chat was settled or snoozed, so the shell moves on. */
		onLeave?: () => void;
		/** Sheet only: that was undone or refused. */
		onReturn?: (sessionId: string) => void;
	}

	let {
		title,
		sessionId = null,
		variant = 'crumb',
		projectLabel = null,
		worker = null,
		describedBy,
		onLeave,
		onReturn
	}: Props = $props();

	const bound = $derived(!!sessionId);
	const open = $derived($openHeaderDropdown === 'session-title');
	const sheet = $derived(variant === 'sheet');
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
	let sheetPage = $state<'fork' | 'snooze' | 'export' | null>(null);
	let sheetOpenedAt = $state(Date.now());
	let copiedId = $state(false);
	/** The always-on agent's conversation: no Rename, no Delete (see pinnedAgentChat). */
	const pinned = $derived(pinnedAgentChat(sessionId));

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
		copiedId = false;
		sheetOpenedAt = Date.now();
		void refreshWorkerPresence().catch(() => {});
	});

	// Settle, Snooze and Move to Active: what this chat's sidebar row offers. The
	// agent's conversation and a subagent's transcript have no such row.
	const moves = $derived<CardAction[]>(
		sheet && sessionRow && !sessionRow.hidden && !pinned ? cardActions(sessionRow, sheetOpenedAt, true) : []
	);
	const snoozedUntil = $derived.by(() => {
		const until = sessionRow ? snoozeUntilMs(sessionRow) : null;
		return until !== null && until > sheetOpenedAt ? snoozeLabel(until, sheetOpenedAt) : null;
	});
	const SHEET_TITLE = { fork: 'Fork to another worker', snooze: 'Snooze chat', export: 'Export and details' } as const;

	function closeMenu() {
		closeDropdown('session-title');
	}

	function toggleMenu() {
		if (!bound || (renaming && !sheet)) return;
		toggleDropdown('session-title');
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

	/** Settle, snooze or bring back; leaving Active moves on to a new chat, with an Undo. */
	async function runMove(action: CardAction, until: Date | null = null) {
		const chat = sessionRow;
		if (!chat) return;
		if (action === 'snooze' && !until) {
			void showPage('snooze');
			return;
		}
		closeSheet();
		const comeBack = onReturn;
		const leaving = action === 'settle' || action === 'snooze';
		const back = () => { if (leaving) comeBack?.(chat.id); };
		// The write can take a second on a slow link, so the screen does not wait
		// for it: a refusal says why and comes back.
		const saving = moveChat(chat, !leaving, until, back);
		await tick();
		if (leaving) onLeave?.();
		if (!(await saving)) back();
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
			cancelRename();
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

	// Sheet: Android Back answers Delete and Retire with Cancel, a step of their
	// own. The question also goes when another chat opens under it: it named the
	// chat it was asked about.
	let askedAbout: string | null = null;
	const asking = $derived(sheet && (pendingDelete || pendingRetire));
	function cancelAsking() {
		pendingDelete = pendingRetire = false;
	}
	if (untrack(() => sheet)) {
		closeOnBack('chatActionsConfirm', { key: () => null, isOpen: () => asking, close: cancelAsking, reopen: () => false });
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
		await retireAgent();
	}

	onDestroy(() => closeDropdown('session-title'));
</script>

{#snippet moveRow(action: CardAction)}
	{#if action === 'settle'}
		<button type="button" class="phone-sheet-row" aria-label="Settle chat" disabled={renaming} onclick={() => runMove(action)}><Check size={18} strokeWidth={1.8} aria-hidden="true" />Settle</button>
	{:else if action === 'snooze'}
		<button type="button" class="phone-sheet-row" data-opens="snooze" aria-label={snoozedUntil ? `Snooze chat, snoozed ${snoozedUntil}` : 'Snooze chat'} disabled={renaming} onclick={() => runMove(action)}>
			<AlarmClock size={18} strokeWidth={1.8} aria-hidden="true" /><span class="grow">Snooze</span>
			{#if snoozedUntil}<span class="value">{snoozedUntil}</span>{/if}
			<ChevronRight size={16} strokeWidth={1.8} aria-hidden="true" />
		</button>
	{:else}
		<button type="button" class="phone-sheet-row" aria-label="Move chat to Active" disabled={renaming} onclick={() => runMove(action)}><Undo2 size={18} strokeWidth={1.8} aria-hidden="true" />Move to Active</button>
	{/if}
{/snippet}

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
			title={sheetPage ? SHEET_TITLE[sheetPage] : 'Chat actions'}
			subtitle={sheetPage ? title : (projectLabel ?? undefined)}
			marker="chatActionsSheet"
			initialFocus=".phone-sheet-row"
			onBack={sheetPage ? () => void showPage(null) : undefined}
			onClose={closeSheet}
		>
			<div bind:this={sheetBody}>
				{#if sheetPage === 'fork'}
					<div class="phone-sheet-group" role="group" aria-label="Fork to another worker">
						{#each targets as target (target.id)}
							<button type="button" class="phone-sheet-row" disabled={!target.online} onclick={() => handleFork(target)}>
								<span class="worker-dot" class:online={target.online} aria-hidden="true"></span><span class="grow worker-name">{target.label}</span>{#if !target.online}<span class="value">offline</span>{/if}
							</button>
						{/each}
					</div>
				{:else if sheetPage === 'snooze'}
					<SnoozePicker now={sheetOpenedAt} phone onPick={(at) => runMove('snooze', at)} />
				{:else if sheetPage === 'export'}
					<div class="phone-sheet-group" role="group" aria-label="Export and details">
						<button type="button" class="phone-sheet-row" onclick={copyChatId}>
							{#if copiedId}<Check size={18} strokeWidth={1.8} aria-hidden="true" />{:else}<Copy size={18} strokeWidth={1.8} aria-hidden="true" />{/if}
							<span aria-live="polite">{copiedId ? 'Chat ID copied' : 'Copy chat ID'}</span>
						</button>
						{#if canExport && sessionId}
							<ChatExportActions {sessionId} sheet onStart={closeSheet} />
						{/if}
					</div>
				{:else}
					{#if renaming}
						<form class="stm-rename" onsubmit={(e) => { e.preventDefault(); void commitRename(); }}>
							<input
								class="stm-input"
								type="text"
								bind:value={renameValue}
								use:focusSelect
								onkeydown={handleRenameKeydown}
								aria-label="Rename chat"
							/>
							<div class="stm-rename-actions">
								<button type="button" class="stm-btn" onclick={cancelRename}>Cancel</button>
								<button type="submit" class="stm-btn primary" disabled={!renameValue.trim()}>Save</button>
							</div>
						</form>
					{:else}
						<p class="stm-title">{title}</p>
					{/if}
					<div class="phone-sheet-group" role="group" aria-label="Chat actions">
						{#each moves as action (action)}{@render moveRow(action)}{/each}
						{#if !pinned}
							<button type="button" class="phone-sheet-row" aria-label="Rename chat" disabled={renaming} onclick={startRename}><Pencil size={18} strokeWidth={1.8} aria-hidden="true" />Rename</button>
						{/if}
						<button type="button" class="phone-sheet-row" aria-label="Fork chat" disabled={renaming} onclick={() => handleFork()}><GitFork size={18} strokeWidth={1.8} aria-hidden="true" />Fork</button>
						{#if targets.length}
							<button type="button" class="phone-sheet-row" data-opens="fork" disabled={renaming} onclick={() => showPage('fork')}><GitFork size={18} strokeWidth={1.8} aria-hidden="true" /><span class="grow">Fork to another worker…</span><ChevronRight size={16} strokeWidth={1.8} aria-hidden="true" /></button>
						{/if}
					</div>
					<div class="phone-sheet-group" role="group" aria-label="About this chat">
						{#if worker}
							<button type="button" class="phone-sheet-row" disabled={renaming} onclick={openWorker}><Server size={18} strokeWidth={1.8} aria-hidden="true" /><span class="grow worker-name">{worker.label}</span><ChevronRight size={16} strokeWidth={1.8} aria-hidden="true" /></button>
						{/if}
						<button type="button" class="phone-sheet-row" data-opens="export" disabled={renaming} onclick={() => showPage('export')}><FileDown size={18} strokeWidth={1.8} aria-hidden="true" /><span class="grow">Export and details</span><ChevronRight size={16} strokeWidth={1.8} aria-hidden="true" /></button>
					</div>
					<div class="phone-sheet-group">
						{#if pinned}
							<button type="button" class="phone-sheet-row danger" disabled={renaming} onclick={startRetire}><Power size={18} strokeWidth={1.8} aria-hidden="true" />Retire agent…</button>
						{:else}
							<button type="button" class="phone-sheet-row danger" disabled={renaming} onclick={startDelete}><Trash2 size={18} strokeWidth={1.8} aria-hidden="true" />Delete</button>
						{/if}
					</div>
				{/if}
			</div>
		</PhoneSheet>
	{/if}
{:else}
<div
	bind:this={rootRef}
	class="title-menu"
	class:crumb={variant === 'crumb'}
>
	<div class="title-anchor">
		{#if renaming && bound}
			<input
				class="rename-input"
				type="text"
				bind:value={renameValue}
				use:focusSelect
				onkeydown={handleRenameKeydown}
				onblur={commitRename}
				aria-label="Rename chat"
			/>
		{:else if bound}
			<button
				bind:this={triggerRef}
				type="button"
				class="title-trigger"
				class:open
				onclick={toggleMenu}
				title={title}
				aria-haspopup="menu"
				aria-expanded={open}
				aria-current="page"
			>
				<span class="title-text">{title}</span>
				<ChevronDown class="title-caret" size={13} strokeWidth={2} aria-hidden="true" />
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

	/* The sheet's "Fork to another worker" rows (the desktop menu's are
	   SessionActionsMenu's): a presence dot, and why a row is greyed. */
	.worker-dot {
		flex: none;
		width: 7px;
		height: 7px;
		margin: 0 5px;
		border-radius: 50%;
		background: var(--muted-foreground);
		opacity: 0.5;
	}
	.worker-dot.online {
		background: var(--success, oklch(0.7 0.15 150));
		opacity: 1;
	}
	.worker-name { overflow-wrap: anywhere; }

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

	/* The whole title the bar had to cut. */
	.stm-title { margin: 6px 8px 14px; font-size: 15px; font-weight: 550; line-height: 1.45; letter-spacing: -0.01em; overflow-wrap: anywhere; }
	.stm-rename { margin: 8px 0 14px; }
	.stm-input {
		box-sizing: border-box;
		width: 100%;
		height: 48px;
		padding: 0 12px;
		border: 1px solid var(--ring);
		border-radius: var(--radius);
		background: var(--background);
		color: var(--foreground);
		font: inherit;
		font-size: 16px;
		outline: none;
	}
	.stm-rename-actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 8px; }
	.stm-btn { min-width: 72px; min-height: 44px; padding: 0 14px; border: 1px solid var(--border-strong); border-radius: var(--radius); background: var(--card); color: var(--foreground); font: inherit; font-size: 13.5px; cursor: pointer; }
	.stm-btn:hover:not(:disabled) { background: var(--hover-overlay); }
	.stm-btn.primary { border-color: transparent; background: var(--primary); color: var(--primary-foreground); font-weight: 600; }
	.stm-btn.primary:hover:not(:disabled) { background: color-mix(in oklab, var(--primary) 88%, var(--foreground)); }
	.stm-btn:disabled { opacity: 0.5; cursor: not-allowed; }
	.stm-btn:focus-visible { outline: 2px solid var(--ring); outline-offset: -2px; }

	@media (prefers-reduced-motion: reduce) {
		button.title-trigger,
		.chev-trigger,
		.chev-line :global(svg) { transition: none; }
	}
</style>
