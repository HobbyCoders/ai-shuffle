<script lang="ts">
	/**
	 * NewChatStart: what sits under the words of a new chat on the phone. The
	 * line they are written on, the recent projects as plain words, and one quiet
	 * note when the chat will not run in the usual place or Send waits for an
	 * agent. The question above it is the empty composer's own text (ChatInput).
	 */
	import { TriangleAlert } from 'lucide-svelte';
	import NewChatSetupCallout from '$lib/components/layout/NewChatSetupCallout.svelte';
	import { buildWorkspacePickerItems, projectRecency, rankPickerItems, selectedPickerId, type WorkspacePickerItem } from '$lib/components/layout/workspace-catalog';
	import WritingLine from '$lib/components/ui/WritingLine.svelte';
	import { selfWorkerName, workerDisplayName } from '$lib/components/ui/worker-name';
	import { activeSession } from '$lib/stores/active-session';
	import { clusterProjects, profiles, projectCatalogReady, projects, sessions } from '$lib/stores/app-data.svelte';
	import { layout } from '$lib/stores/layout.svelte';
	import { workerInstalls } from '$lib/stores/worker-presence';
	import { UI_MOUNT } from '$lib/utils/ui-signature';
	import type { ComposerSetupRow } from '../composer-shell';
	import { newChatNotes } from './context-line';

	interface Props {
		question: string;
		/** A sheet is open, so the sheet is the region now. */
		sheetOpen: boolean;
		agentNeeded?: string | null;
		panelId?: string;
		/** Open Setup on the selector for the tapped note. */
		onOpen: (row: ComposerSetupRow) => void;
	}

	let { question, sheetOpen, agentNeeded = null, panelId, onOpen }: Props = $props();

	const MAX_PROJECTS = 8;
	let root = $state<HTMLElement | null>(null);
	let writing = $state<WritingLine | null>(null);

	/** Send a ripple along the line from a point on the screen. */
	export function ripple(clientX: number, power = 1): void {
		if (root) writing?.pluck(clientX - root.getBoundingClientRect().left, power);
	}
	export function lineElement(): HTMLElement | null {
		return root?.querySelector('.writing-line') ?? null;
	}

	// The composer's own picker list. A project that is only on another worker
	// stays in Setup, where the worker is named.
	const items = $derived(buildWorkspacePickerItems($projects, $clusterProjects));
	const picked = $derived(selectedPickerId($activeSession.project, $activeSession.projectV2Id, items));
	const recent = $derived.by(() => {
		if (!$projectCatalogReady) return [];
		const ranked = rankPickerItems(items, '', projectRecency(items, $sessions)).filter((item) => !item.remoteOnly);
		const shown = ranked.slice(0, MAX_PROJECTS);
		const chosen = items.find((item) => item.id === picked);
		return chosen && !shown.includes(chosen) ? [chosen, ...shown.slice(0, MAX_PROJECTS - 1)] : shown;
	});
	function pick(item: WorkspacePickerItem, event: MouseEvent) {
		const word = event.currentTarget as HTMLElement;
		const box = word.getBoundingClientRect();
		ripple(box.left + box.width / 2, 1.4);
		word.scrollIntoView?.({ block: 'nearest', inline: 'nearest', behavior: 'smooth' });
		if (item.id !== picked) activeSession.setProject(item.project, item.projectV2Id, { user: true });
	}

	const intentName = $derived($activeSession.deviceIntent?.name ? workerDisplayName($activeSession.deviceIntent.name) : null);
	const notes = $derived(newChatNotes({
		agentNeeded,
		pickedWorkerName: intentName !== selfWorkerName($workerInstalls) ? intentName : null,
		pickedBranch: $activeSession.selectedWorktreeBranch
	}));
	function openNote(row: ComposerSetupRow) {
		// No agent to choose from: the page that makes one.
		if (row === 'agent' && $profiles.length === 0) layout.openFeaturePage('profile');
		else onOpen(row);
	}
</script>

<section class="new-chat-start" bind:this={root} aria-label={sheetOpen ? undefined : 'New chat'} data-ui-mount={UI_MOUNT.newSessionHero}>
	<h1 class="sr-only">{question}</h1>
	<WritingLine bind:this={writing} />
	{#if recent.length}
		<div class="projects" role="group" aria-label="Project" data-no-drawer-swipe>
			{#each recent as item (item.id)}
				<button type="button" class="project" data-name={item.name} aria-pressed={item.id === picked} onclick={(event) => pick(item, event)}>{item.name}</button>
			{/each}
		</div>
	{/if}
	{#if notes.length}
		<div class="notes">
			{#each notes as note (note.row)}
				<button type="button" class="note" class:needed={note.needed} data-row={note.row} data-agent-requirement={note.needed ? '' : undefined}
					aria-haspopup="dialog" aria-controls={panelId} onclick={() => openNote(note.row)}>
					{#if note.needed}<TriangleAlert size={16} strokeWidth={2} aria-hidden="true" />{/if}{note.text}
				</button>
			{/each}
		</div>
	{/if}
	{#if $activeSession.project || $activeSession.projectV2Id}
		<!-- The picked worker lacks the project: say so, and that Send sets it up first. -->
		<NewChatSetupCallout />
	{/if}
</section>

<style>
	.new-chat-start { min-width: 0; }
	/* Plain words, edge to edge: they scroll out under the screen's own edge. */
	.projects {
		display: flex;
		gap: 4px;
		margin: 0 calc(var(--new-chat-edge, 24px) * -1);
		padding: 0 calc(var(--new-chat-edge, 24px) - 12px);
		overflow-x: auto;
		scrollbar-width: none;
	}
	.projects::-webkit-scrollbar { display: none; }
	button {
		border: 0;
		background: transparent;
		color: var(--muted-foreground);
		font: inherit;
		cursor: pointer;
		-webkit-tap-highlight-color: transparent;
	}
	button:focus-visible { outline: 2px solid var(--ring); outline-offset: -4px; border-radius: var(--radius-control); }
	.project {
		display: inline-flex;
		flex-direction: column;
		justify-content: center;
		flex: none;
		min-width: 44px;
		height: 44px;
		padding: 0 12px;
		font-size: 1rem;
		white-space: nowrap;
	}
	.project[aria-pressed='true'] { color: var(--foreground); font-weight: 600; }
	/* Holds the bold width, so a pick never shifts the words beside it. */
	.project::after { content: attr(data-name); height: 0; overflow: hidden; visibility: hidden; font-weight: 600; }
	.notes { display: flex; flex-wrap: wrap; margin-left: -12px; }
	.note { display: inline-flex; align-items: center; gap: 6px; min-height: 44px; padding: 0 12px; font-size: 0.9375rem; text-align: start; }
	.note.needed { color: var(--foreground); }
	.note.needed :global(svg) { flex: none; color: var(--warning); }
</style>
