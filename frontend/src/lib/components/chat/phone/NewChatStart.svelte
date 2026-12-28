<script lang="ts">
	/**
	 * NewChatStart: what a new chat has under its words. The line
	 * they are written on, which is also the branch (ForkLine); the worker, the
	 * branch and the worktree, with the plain list a tap on the branch opens; and
	 * one quiet note when the plan runs low or Send waits for an agent. The projects are at the top (ProjectNames); model,
	 * effort and the rest are in the panel behind the tool button (ComposerPanel).
	 *
	 * On a desktop, "More" and Cmd/Ctrl+P (AppPage's shortcut) open the project
	 * picker with its search next to "More". Focus returns to the message editor
	 * after a pick or Escape.
	 */
	import { onMount, tick } from 'svelte';
	import { TriangleAlert } from 'lucide-svelte';
	import CreateBranchModal from '$lib/components/git/CreateBranchModal.svelte';
	import ExecutionModeBar from '$lib/components/layout/ExecutionModeBar.svelte';
	import NewChatSetupCallout from '$lib/components/layout/NewChatSetupCallout.svelte';
	import RunsOnPicker from '$lib/components/layout/RunsOnPicker.svelte';
	import WorkspaceSelector from '$lib/components/layout/WorkspaceSelector.svelte';
	import { provideProjectPicker } from '$lib/services/project-picker';
	import { closeOnBack } from '$lib/navigation/close-on-back.svelte';
	import { activeSession } from '$lib/stores/active-session';
	import { profiles } from '$lib/stores/app-data.svelte';
	import { sourceControlAuthenticated as githubAuthenticated } from '$lib/stores/auth.svelte';
	import { git } from '$lib/stores/git.svelte';
	import { layout } from '$lib/stores/layout.svelte';
	import { newChatSetupNeed } from '$lib/stores/project-setup';
	import { UI_MOUNT } from '$lib/utils/ui-signature';
	import BranchSelector from '../BranchSelector.svelte';
	import { composerReturn } from '../composer-editors';
	import { isTextEntry, nothingFocused, returnToMessage } from '../prompt-focus';
	import type { ComposerSheetKind, ComposerUsageState } from '../composer-shell';
	import { composerIsGitRepo, draftIsGitRepo, ownsGitStatus, shouldShowEmptyStateBranchPill } from '../contextPills';
	import { newChatNotes, type NewChatNote } from './context-line';
	import ForkLine from './ForkLine.svelte';
	import { projectPicker } from './new-chat-projects.svelte';
	import { phoneLayout } from './phone-layout.svelte';
	import { pickerHosts } from './picker-hosts.svelte';

	interface Props {
		/** A sheet is open, so the sheet is the region now. */
		sheetOpen: boolean;
		agentNeeded?: string | null;
		usage?: ComposerUsageState | null;
		sheetId?: string;
		onOpenSheet: (kind: ComposerSheetKind) => void;
		/** Open the agent's list, over the panel that holds it. */
		onOpenAgent: () => void;
		listening?: boolean;
		level?: () => number;
		/** The branch list is open: it needs the room under the line. */
		listOpen?: boolean;
	}

	let { sheetOpen, agentNeeded = null, usage = null, sheetId, onOpenSheet, onOpenAgent, listening = false, level, listOpen = $bindable(false) }: Props = $props();

	let root = $state<HTMLElement | null>(null);
	let line = $state<ForkLine | null>(null);
	let picker = $state<ReturnType<typeof WorkspaceSelector> | null>(null);
	let listHost = $state<HTMLElement | null>(null);

	export function ripple(clientX: number, power = 1): void {
		line?.pluck(clientX, power);
	}
	export function lineElement(): HTMLElement | null {
		return root?.querySelector('.fork-line') ?? null;
	}

	const hasProject = $derived(!!($activeSession.project || $activeSession.projectV2Id));
	// The controls' own gates (ExecutionModeBar): a worktree
	// for a git project, the checkout's branch where it can be changed.
	const canFork = $derived(hasProject && draftIsGitRepo($git, $activeSession));
	const forked = $derived(canFork && $activeSession.worktreeIntent === 'worktree');
	const showCheckoutBranch = $derived(shouldShowEmptyStateBranchPill({
		messageCount: 0,
		project: $activeSession.project || null,
		githubAuthenticated: $githubAuthenticated,
		worktreeIntent: $activeSession.worktreeIntent,
		isGitRepo: composerIsGitRepo($git, $activeSession)
	}));
	// Setting the project up on a worker clones it, so it starts on that branch.
	// Else it is the chosen worker's own, never one still shown for the place before.
	const checkoutBranchName = $derived($newChatSetupNeed ? 'the default branch' : hasProject && ownsGitStatus($git, $activeSession) ? $git.status?.current_branch ?? null : null);
	let creatingBranch = $state(false);

	// The list is a Back step of its own.
	let where = $state<HTMLElement | null>(null);
	const openTrigger = () => where?.querySelector<HTMLElement>('.where-branch [aria-expanded="true"], [aria-expanded="true"]:not(.where-worker)') ?? null;
	$effect(() => {
		const host = listHost;
		if (!host || typeof MutationObserver === 'undefined') return;
		const observer = new MutationObserver(() => {
			const closed = listOpen && host.childElementCount === 0;
			listOpen = host.childElementCount > 0;
			// The row that was picked is gone, and the focus with it.
			if (closed && !phoneLayout.active) void tick().then(() => { if (nothingFocused()) returnToMessage(); });
		});
		observer.observe(host, { childList: true });
		return () => observer.disconnect();
	});
	closeOnBack('branchList', { key: () => null, isOpen: () => listOpen, close: () => openTrigger()?.click(), reopen: () => false, afterOthers: true });

	/** On a desktop the caret stays in the words, whatever is pressed under them. */
	function keepFocus(event: MouseEvent) {
		if (phoneLayout.active || !(event.target instanceof Element) || isTextEntry(event.target)) return;
		event.preventDefault();
	}
	/** Enter after a press here sends. By keyboard (no `detail`) the focus stays on the control. */
	function backToWords(event: MouseEvent) {
		if (phoneLayout.active || !event.detail || !(event.target instanceof Element)) return;
		// The worker's list takes the focus itself, and gives it back after a pick.
		if (event.target.closest('button:not(.where-worker)') && !isTextEntry(event.target)) void tick().then(returnToMessage);
	}
	function workerPicked() {
		if (!phoneLayout.active) setTimeout(returnToMessage);
	}
	/** A desktop's picker, on "More"; false when this page cannot take it now. */
	function openFloating(returnFocus: HTMLElement | (() => void) | null): boolean {
		if (phoneLayout.active || $activeSession.sessionId || !root?.isConnected || !picker) return false;
		const anchor = root.closest('.chat-input-wrapper')?.querySelector<HTMLElement>('[data-project-control]') ?? null;
		// Hidden under another page (Settings, Agents), or a dialog owns the keys.
		if (!anchor || (typeof anchor.checkVisibility === 'function' && !anchor.checkVisibility()) || document.querySelector('[aria-modal="true"]')) return false;
		picker.openPicker({ anchor, returnFocus });
		return true;
	}
	onMount(() => {
		const open = () => { if (phoneLayout.active) picker?.openPicker(); else openFloating(composerReturn()); };
		projectPicker.open = open;
		const withdraw = provideProjectPicker(() => openFloating(composerReturn()));
		return () => {
			withdraw();
			if (projectPicker.open === open) projectPicker.open = null;
		};
	});

	const notes = $derived(newChatNotes({ agentNeeded, plan: usage?.plan ?? null }));
	function openNote(note: NewChatNote) {
		if (note.about === 'usage') onOpenSheet('usage');
		// No agent to choose from: the page that makes one.
		else if ($profiles.length === 0) layout.openFeaturePage('profile');
		else onOpenAgent();
	}
</script>

<!-- svelte-ignore a11y_no_noninteractive_element_interactions -->
<section class="new-chat-start" bind:this={root} onmousedown={keepFocus} aria-label={sheetOpen ? undefined : 'New chat'} data-ui-mount={UI_MOUNT.newSessionHero}>
	<h1 class="sr-only">New chat</h1>
	<ForkLine bind:this={line} {forked} {listening} {level} onFork={canFork ? (next) => activeSession.setWorktreeIntent(next ? 'worktree' : 'local') : undefined} />
	<!-- svelte-ignore a11y_no_noninteractive_element_interactions, a11y_click_events_have_key_events -->
	<div class="where" role="group" aria-label="Where it runs" bind:this={where} onclick={backToWords}>
		<RunsOnPicker line menuHost={pickerHosts.runner} onPicked={workerPicked} />
		{#if canFork}
			<ExecutionModeBar variant="line" branchMenuHost={listHost}>
				{#snippet checkoutBranch()}
					{#if showCheckoutBranch && !$newChatSetupNeed}
						<BranchSelector variant="line" menuHost={listHost} onClickNewBranch={() => (creatingBranch = true)} />
					{:else if checkoutBranchName}
						<span class="where-tok still" title={checkoutBranchName}><span>On {checkoutBranchName}</span></span>
					{/if}
				{/snippet}
			</ExecutionModeBar>
		{/if}
	</div>
	<!-- svelte-ignore a11y_no_static_element_interactions, a11y_click_events_have_key_events -->
	<div class="list" bind:this={listHost} onclick={backToWords}></div>
	{#if !listOpen}
		<!-- Scrolls where the page is too low for it: a phone on its side, large text. -->
		<div class="under">
			{#if notes.length}
				<div class="notes">
					{#each notes as note (note.about)}
						<button type="button" class="note {note.tone ?? ''}" data-note={note.about} data-agent-requirement={note.about === 'agent' ? '' : undefined}
							aria-haspopup="dialog" aria-controls={note.about === 'usage' ? sheetId : undefined} onclick={() => openNote(note)}>
							{#if note.tone}<TriangleAlert size={16} strokeWidth={2} aria-hidden="true" />{/if}{note.text}
						</button>
					{/each}
				</div>
			{/if}
			{#if hasProject}
				<!-- The picked worker lacks the project: say so, and that Send sets it up first. -->
				<NewChatSetupCallout />
			{/if}
		</div>
	{/if}
	<!-- The names at the top open this one from "More": every project, and adding one. -->
	{#key hasProject}
		<WorkspaceSelector bind:this={picker} variant="sentence" headless sheetMode={phoneLayout.active} menuHost={phoneLayout.active ? pickerHosts.project : null}
			onClearProject={phoneLayout.active ? undefined : () => activeSession.clearProject({ user: true })}
			selectedProject={$activeSession.project} selectedProjectV2Id={$activeSession.projectV2Id}
			onSelectProject={(projectId, projectV2Id) => activeSession.setProject(projectId, projectV2Id ?? null, { user: true })} />
	{/key}
</section>

{#if showCheckoutBranch}
	<CreateBranchModal open={creatingBranch} onClose={() => (creatingBranch = false)} onCreated={() => git.refreshStatus()} />
{/if}

<style>
	.new-chat-start { display: flex; flex-direction: column; min-width: 0; min-height: 0; }
	/* The line runs off the screen's right edge; the words under it keep to the margin. */
	.new-chat-start > :global(.fork-line) { flex: none; width: calc(100% + var(--new-chat-edge, 24px)); }
	.where { display: flex; flex: none; flex-wrap: wrap; align-items: center; gap: 0 18px; min-height: 44px; margin-top: -6px; }
	.where :global(.where-tok) {
		display: inline-flex;
		align-items: center;
		gap: 6px;
		min-width: 0;
		max-width: 100%;
		min-height: 44px;
		padding: 0;
		border: 0;
		background: transparent;
		color: var(--foreground);
		font: inherit;
		font-size: 1rem;
		text-align: left;
		cursor: pointer;
		-webkit-tap-highlight-color: transparent;
	}
	.where :global(.where-tok > span) { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
	/* One row: it breaks only where large text leaves no room for these widths.
	   Each name then grows to its own length, or ends in an ellipsis. */
	.where :global(.where-branch) { display: flex; }
	.where :global(:is(.where-branch, .where-tok.still)) { flex: 1 1 4.5rem; min-width: 0; max-width: max-content; }
	.where :global(.where-tok:active:not(:disabled)) { opacity: 0.55; }
	.where :global(.where-tok:focus-visible) { outline: 2px solid var(--ring); outline-offset: 2px; border-radius: 8px; }
	.where :global(.where-tok > svg) { flex: none; color: var(--muted-foreground); transition: transform var(--dur-quick) ease; }
	.where :global(.where-tok[aria-expanded='true'] > svg) { transform: rotate(180deg); }
	.where :global(.where-tok.still), .where :global(.where-tok:disabled) { cursor: default; }
	.where :global(.where-fork) { flex: none; gap: 10px; }
	.where :global(.where-fork > .ctl-switch) { --w: 38px; --h: 22px; }
	.where :global(.runs-on-wrap) { flex: 1 1 4rem; min-width: 0; max-width: max-content; }
	/* A phone: held upright from 360px, a ten-letter worker, the worktree and "From main"
	   stand side by side, uncut, out to the edge the circle under them keeps. */
	@media (max-width: 440px), (orientation: landscape) and (max-height: 520px) {
		.where { column-gap: 10px; margin-right: -6px; }
		.where :global(.where-tok) { gap: 2px; font-size: 0.9375rem; }
		.where :global(.where-tok > svg) { width: 14px; height: 14px; }
		.where :global(.where-fork) { gap: 6px; }
		.where :global(.where-fork > .ctl-switch) { --w: 32px; --h: 18px; }
	}
	/* On its side the panel takes half of the page (phone-composer.css). */
	@media (orientation: landscape) and (max-height: 520px) {
		.where :global(:is(.runs-on-wrap, .where-branch, .where-tok.still)) { flex-basis: 3.25rem; }
	}

	/* ── The plain list a tap on the branch opens ── */
	.list { flex: 0 1 auto; min-height: 0; overflow: hidden auto; overscroll-behavior: contain; scrollbar-width: none; }
	.list:empty { display: none; }
	.list::-webkit-scrollbar { display: none; }
	.list :global(.branch-dropdown) { position: static; width: auto; min-width: 0; max-width: none; max-height: none; margin: 0; padding: 0 0 8px; overflow: visible; border: 0; border-radius: 0; background: none; box-shadow: none; animation: list-in var(--dur-move) var(--spring-move); }
	@keyframes list-in { from { opacity: 0; transform: translateY(-10px); } }
	.list :global(:is(.branch-item, .dropdown-item)) { display: flex; align-items: center; gap: 14px; width: 100%; min-height: 48px; margin: 0; padding: 6px 0; border-radius: 0; background: none; color: var(--muted-foreground); font-size: 1rem; }
	.list :global(:is(.branch-item, .dropdown-item):is(.active)) { color: var(--foreground); }
	.list :global(:is(.branch-item, .dropdown-item):active:not(:disabled)) { opacity: 0.55; }
	.list :global(:is(.branch-item, .dropdown-item):focus-visible) { outline: 2px solid var(--ring); outline-offset: -2px; border-radius: 8px; }
	/* A short line before each name, lit on the one that is picked. */
	.list :global(:is(.branch-item, .dropdown-item)::before) { content: ''; flex: none; width: 30px; height: 2px; border-radius: 1px; background: currentColor; opacity: 0.5; }
	.list :global(:is(.branch-item, .dropdown-item).active::before) { opacity: 1; }
	.list :global(:is(.branch-item, .dropdown-item) > svg) { display: none; }
	/* In full: the row above may have cut it. */
	.list :global(:is(.branch-item-name, .dropdown-item-name)) { overflow-wrap: anywhere; white-space: normal; }
	.list :global(:is(.branch-section-label, .dropdown-section-label)) { padding: 8px 0 2px; font-size: 0.8125rem; font-weight: 400; letter-spacing: normal; text-transform: none; color: var(--muted-foreground); }
	.list :global(:is(.branch-divider, .dropdown-divider)) { display: none; }
	.list :global(:is(.branch-loading, .branch-empty, .dropdown-empty)) { padding: 12px 0; font-size: 1rem; text-align: left; justify-content: flex-start; }
	.list :global(:is(.branch-location-badge, .auto-hint)) { padding: 0; background: none; color: var(--muted-foreground); font-size: 0.8125rem; font-weight: 400; }
	.list :global(.dropdown-search) { padding: 0; border: 0; }
	.list :global(.branch-search-input) { min-height: 44px; font-size: 16px; }

	.under { flex: 0 1 auto; min-height: 0; overflow: hidden auto; overscroll-behavior: contain; }
	.under :global(.ncs-btn) { min-height: 44px; }
	.notes { display: flex; flex-wrap: wrap; column-gap: 20px; }
	.note { display: inline-flex; align-items: center; gap: 6px; min-height: 44px; padding: 0; border: 0; background: transparent; color: var(--muted-foreground); font: inherit; font-size: 0.9375rem; text-align: start; cursor: pointer; -webkit-tap-highlight-color: transparent; }
	.note:focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; border-radius: 8px; }
	.note :global(svg) { flex: none; }
	.note.warning { color: color-mix(in oklab, var(--warning) 68%, var(--foreground)); }
	.note.danger { color: var(--destructive); }

	@media (prefers-reduced-motion: reduce) {
		.where :global(.where-tok > svg) { transition: none; }
		.list :global(.branch-dropdown) { animation: none; }
	}
</style>
