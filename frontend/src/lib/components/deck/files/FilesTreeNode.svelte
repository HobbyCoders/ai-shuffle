<script lang="ts">
	/**
	 * FilesTreeNode — one folder in the Files page tree sidebar.
	 *
	 * Lazy-loads its child directories on expand (the workspace API lists one
	 * directory at a time) and auto-expands along the active path so the tree
	 * always reveals where you are. Recurses by importing itself. Theme tokens.
	 *
	 * Folders can be picked here for the page's bulk actions: with a mouse by the
	 * box its icon turns into, or Ctrl/Cmd and Shift clicks; from the keyboard by
	 * the same keys with Space; on a phone by
	 * holding one, then tapping more.
	 */
	import { untrack } from 'svelte';
	import { withAuth } from '$lib/api/runtime';
	import { ChevronRight, Folder, Loader2 } from 'lucide-svelte';
	import { files, isGoing, type FileItem } from '$lib/stores/files.svelte';
	import FilesTreeNode from './FilesTreeNode.svelte';

	interface Props {
		name: string;
		path: string;
		depth: number;
		currentPath: string;
		showHidden: boolean;
		onNavigate: (path: string) => void;
		/** Bumped by the parent after a rename/delete/create so cached children reload. */
		treeVersion?: number;
		/** Picks this folder, or unpicks it; `range` picks from the last one to here. */
		onPick?: (path: string, range: boolean) => void;
		/** Touch: hold to pick, and a tap picks while `selecting`. */
		touch?: boolean;
		selecting?: boolean;
	}

	let { name, path, depth, currentPath, showHidden, onNavigate, treeVersion = 0, onPick, touch = false, selecting = false }: Props = $props();

	let expanded = $state(false);
	let children = $state<{ name: string; path: string }[] | null>(null);
	let loading = $state(false);

	const isActive = $derived(currentPath === path);
	const picked = $derived($files.selectedFiles.has(path));
	const going = $derived(isGoing($files.deleting, files.base(), path));
	const onPath = $derived(currentPath === path || currentPath.startsWith(path + '/'));

	async function loadChildren(force = false) {
		if ((children !== null && !force) || loading) return;
		loading = true;
		try {
			const params = new URLSearchParams({ path, show_hidden: String(showHidden) });
			const res = await fetch(`${files.base()}/files?${params}`, withAuth({ }));
			if (res.ok) {
				const data = await res.json();
				children = (data.files as FileItem[])
					.filter((f) => f.type === 'directory')
					.map((f) => ({ name: f.name, path: f.path }));
			} else {
				children = [];
			}
		} catch {
			children = [];
		} finally {
			loading = false;
		}
	}

	async function toggle(e: Event) {
		e.stopPropagation();
		expanded = !expanded;
		if (expanded) await loadChildren();
	}

	const HOLD_MS = 450;
	const HOLD_SLOP = 8;
	let hold: ReturnType<typeof setTimeout> | null = null;
	let holdAt = { x: 0, y: 0 };
	// The click that ends a hold must not open or unpick the folder.
	let held = false;

	function endHold() {
		if (hold) clearTimeout(hold);
		hold = null;
	}
	function startHold(e: PointerEvent) {
		held = false;
		endHold();
		if (!touch || selecting || !onPick || e.pointerType === 'mouse') return;
		if ((e.target as Element).closest('.ftn-caret')) return;
		holdAt = { x: e.clientX, y: e.clientY };
		hold = setTimeout(() => {
			hold = null;
			held = true;
			navigator.vibrate?.(10);
			onPick?.(path, false);
		}, HOLD_MS);
	}
	function moveHold(e: PointerEvent) {
		if (hold && Math.hypot(e.clientX - holdAt.x, e.clientY - holdAt.y) > HOLD_SLOP) endHold();
	}
	$effect(() => endHold);

	function rowClick(e: MouseEvent) {
		endHold();
		if (held) { held = false; return; }
		if (onPick && (selecting || e.ctrlKey || e.metaKey || e.shiftKey)) onPick(path, e.shiftKey);
		else activate();
	}

	function rowKey(e: KeyboardEvent) {
		if (e.target !== e.currentTarget || (e.key !== 'Enter' && e.key !== ' ')) return;
		e.preventDefault();
		if (onPick && (selecting || (e.key === ' ' && (e.ctrlKey || e.metaKey || e.shiftKey)))) onPick(path, e.shiftKey);
		else activate();
	}

	function activate() {
		onNavigate(path);
		if (!expanded) {
			expanded = true;
			loadChildren();
		}
	}

	// Auto-expand when the page moves to a folder in here, so the tree reveals it.
	// Only a move does: reading `expanded` too would reopen a folder the moment
	// the reader closes it.
	$effect(() => {
		void currentPath;
		if (!onPath) return;
		untrack(() => {
			if (expanded) return;
			expanded = true;
			void loadChildren();
		});
	});

	// When the workspace changes (rename/delete/create), refetch so nodes never
	// show stale folders. An expanded node refetches in place — the keyed {#each}
	// then preserves child instances, so nested nodes stay expanded and refresh
	// through the same version prop. A collapsed node just drops its cache; it
	// refetches on next expand. Everything runs inside untrack: this effect must
	// depend on treeVersion only — reading `children` in loadChildren's guard
	// while writing it here would re-trigger the effect in a refetch loop.
	$effect(() => {
		if (treeVersion > 0) {
			untrack(() => {
				if (expanded) void loadChildren(true);
				else children = null;
			});
		}
	});
</script>

<div class="ftn">
	<div
		class="ftn-row"
		class:on={isActive}
		class:picked
		class:going
		inert={going}
		data-folder={path}
		aria-pressed={selecting || picked ? picked : undefined}
		aria-current={isActive ? 'page' : undefined}
		title={path}
		style="padding-left: {8 + Math.min(depth, 7) * 15}px"
		role="button"
		tabindex="0"
		onclick={rowClick}
		onpointerdown={startHold}
		onpointermove={moveHold}
		onpointerup={endHold}
		onpointercancel={endHold}
		oncontextmenu={(e) => { if (touch) e.preventDefault(); }}
		onkeydown={rowKey}
	>
		<button class="ftn-caret" class:open={expanded} onclick={toggle} aria-label={expanded ? 'Collapse' : 'Expand'} tabindex="-1">
			<ChevronRight size={13} strokeWidth={2} />
		</button>
		{#if going}
			<Loader2 size={14} class="fs-spin" />
		{:else if onPick && !touch}
			<button class="ftn-pick" role="checkbox" aria-checked={picked} aria-label="Select folder {name}" tabindex="-1" onclick={(e) => { e.stopPropagation(); onPick(path, e.shiftKey); }}>
				<Folder size={14} strokeWidth={1.8} /><span class="ctl-box" class:on={picked} aria-hidden="true"></span>
			</button>
		{:else if selecting}
			<span class="ctl-box" class:on={picked} aria-hidden="true"></span>
		{:else}
			<Folder size={14} strokeWidth={1.8} />
		{/if}
		<span class="ftn-name">{name}</span>
	</div>

	{#if expanded && children}
		{#each children as child (child.path)}
			<FilesTreeNode name={child.name} path={child.path} depth={depth + 1} {currentPath} {showHidden} {onNavigate} {treeVersion} {onPick} {touch} {selecting} />
		{/each}
		{#if children.length === 0 && !loading}
			<div class="ftn-empty" style="padding-left: {8 + Math.min(depth + 1, 7) * 15 + 18}px">No subfolders</div>
		{/if}
	{/if}
</div>

<style>
	.ftn-row { display: flex; align-items: center; gap: 7px; min-height: 34px; padding: 6px 8px; border-radius: var(--st-radius-md); font-size: 13px; color: var(--st-fg); cursor: pointer; user-select: none; }
	.ftn-row:hover { background: var(--st-hover); }
	.ftn-row:focus-visible { outline: 2px solid var(--st-primary); outline-offset: -2px; }
	.ftn-row.on { background: var(--st-accent); }
	.ftn-row :global(svg) { flex: none; color: var(--st-mfg); }
	.ftn-caret { display: grid; place-items: center; width: 20px; height: 20px; flex: none; padding: 0; border: 0; background: transparent; color: var(--st-mfg); cursor: pointer; border-radius: var(--st-radius-sm); transition: transform .2s ease; }
	.ftn-caret:hover { background: var(--st-hover); }
	.ftn-caret.open { transform: rotate(90deg); }
	.ftn-row.going { opacity: .5; }
	.ftn-row.picked { background: var(--st-accent); }
	.ftn-pick { display: grid; place-items: center; width: 16px; height: 24px; flex: none; margin-inline: -1px; padding: 0; border: 0; background: transparent; cursor: pointer; }
	.ftn-pick > :global(*) { grid-area: 1 / 1; transition: opacity .12s ease; }
	.ftn-pick > .ctl-box { opacity: 0; }
	.ftn-row:is(:hover, :focus-visible, .picked) .ftn-pick > .ctl-box { opacity: 1; }
	.ftn-row:is(:hover, :focus-visible, .picked) .ftn-pick > :global(svg) { opacity: 0; }
	.ftn-name { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
	.ftn-empty { padding: 4px 8px; font-size: 12px; color: var(--st-mfg); }
	@media (max-width: 600px), (pointer: coarse) { .ftn-row { min-height: 44px; } .ftn-row { -webkit-touch-callout: none; } .ftn-caret { width: 28px; min-height: 32px; } }
	@media (prefers-reduced-motion: reduce) { .ftn-caret, .ftn-pick > :global(*) { transition: none; } }
</style>
