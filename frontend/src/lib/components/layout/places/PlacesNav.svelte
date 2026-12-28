<script lang="ts">
	/**
	 * PlacesNav: what the menu holds, the same on the phone (PlacesSheet) and on
	 * the desktop (DeskMenu) (owner, 2026-12-27). Every page in big type, in one
	 * list, and a field that finds a page by its first letters. One page always
	 * stands out: the one under the mouse or the arrow keys, else the first match,
	 * else the page that is open. Enter goes there. A page can say one short fact
	 * after its name (place-facts), and one this viewer cannot open is left out.
	 */
	import { onMount, tick } from 'svelte';
	import { hasShellBridge, openNativeAppSettings, openPhoneSection } from '$lib/api/native-shell';
	import { terminalAccess } from '$lib/terminal/gating';
	import { terminals } from '$lib/stores/terminals.svelte';
	import { sessionOwnerBoundary } from '$lib/stores/session-owner';
	import { profiles, projects } from '$lib/stores/app-data.svelte';
	import { activeView, type ViewType } from '$lib/stores/layout.svelte';
	import { preloadPanelForView } from '$lib/components/deck/lazy/panels';
	import MenuButton from './MenuButton.svelte';
	import { loadPlaceFacts, placeFact, quietFact } from './place-facts.svelte';

	interface Props {
		open: boolean;
		onClose: () => void;
		/** Go there; `name` is the word that was tapped. */
		onOpen: (feature: ViewType, name: HTMLElement) => void;
		isAdmin?: boolean;
		onCheckUpdates?: (() => void) | null;
		/** The field stands over the bar the menu came out of, with the way out beside it. Else it is on top. */
		foot?: boolean;
	}

	let { open, onClose, onOpen, isAdmin = false, onCheckUpdates = null, foot = true }: Props = $props();

	interface Row { id: string; label: string; view?: ViewType; members?: ViewType[]; go?: () => void }

	// The worker's own answer decides whether there is a terminal to open.
	onMount(() => { if (isAdmin) void terminals.ensureCapability(); });
	const terminalReady = $derived(isAdmin && terminalAccess(terminals.capability).kind === 'ready');
	// Asked afresh each time the menu opens, and for each account.
	$effect(() => {
		void $sessionOwnerBoundary;
		if (open) loadPlaceFacts(isAdmin);
	});

	const place = (view: ViewType, label: string, members?: ViewType[]): Row => ({ id: view, label, view, members });
	const rows = $derived<Row[]>([
		place('project', 'Projects'),
		place('build', 'Agents', ['profile']),
		place('file-browser', 'Files'),
		place('notes', 'Notes'),
		place('prs', 'Pull requests'),
		...(isAdmin ? [place('automations', 'Automations')] : []),
		place('stats', 'Stats'),
		place('docs', 'Docs'),
		...(terminalReady ? [place('terminal', 'Terminal')] : []),
		// Settings holds the app's own pages (account, workers, phone tools). A viewer
		// without Settings still has to reach them.
		...(isAdmin ? [place('settings', 'Settings', ['plugins', 'mcp', 'hooks'])]
			: hasShellBridge() ? [{ id: 'this-phone', label: 'This phone', go: () => { if (!openPhoneSection('account')) openNativeAppSettings(); } }] : []),
		...(onCheckUpdates ? [{ id: 'updates', label: 'Check for updates', go: onCheckUpdates }] : [])
	]);
	const current = $derived($activeView?.type ?? null);
	const isCurrent = (row: Row) => !!current && (row.view === current || !!row.members?.includes(current));

	let query = $state('');
	let aimed = $state<string | null>(null);
	let field = $state<HTMLInputElement>();
	let list = $state<HTMLElement>();
	const wanted = $derived(query.trim().toLowerCase());
	/** By the start of the name, or of a word in it. */
	const shown = $derived(rows.filter(({ label }) => ` ${label.toLowerCase()}`.includes(` ${wanted}`)));
	const at = $derived(shown.find((row) => row.id === aimed) ?? (wanted ? undefined : shown.find(isCurrent)) ?? shown[0]);

	/** What waits for the owner comes first; else a quiet count or time. */
	const count = (id: string) => (id === 'project' ? $projects.length : id === 'build' ? $profiles.length : 0) || null;
	const quiet = (id: string) => quietFact(id) ?? count(id);

	/** The button's two lines cross into the way out once the menu is there. */
	let crossed = $state(false);
	onMount(() => {
		const frame = requestAnimationFrame(() => { crossed = true; });
		return () => cancelAnimationFrame(frame);
	});

	const button = (row: Row) => list?.querySelector<HTMLElement>(`[data-slide-to="${row.id}"]`);
	function go(row: Row) {
		if (row.view) {
			const name = button(row)?.querySelector<HTMLElement>('.nm');
			if (name) onOpen(row.view, name);
			onClose();
			return;
		}
		// These open something over the page: once the menu has given up its Back step.
		onClose();
		row.go?.();
	}
	function aim(row: Row) {
		aimed = row.id;
		if (row.view) preloadPanelForView(row.view);
	}
	function keydown(event: KeyboardEvent) {
		if (!open || event.isComposing || event.defaultPrevented) return;
		const step = event.key === 'ArrowDown' ? 1 : event.key === 'ArrowUp' ? -1 : 0;
		if (step) {
			event.preventDefault();
			if (!at) return;
			const next = shown[(shown.indexOf(at) + step + shown.length) % shown.length];
			aim(next);
			button(next)?.focus();
		} else if (event.key === 'Enter' && event.target === field) {
			event.preventDefault();
			if (at) go(at);
		} else if (event.target !== field && (event.key === 'Backspace' || (event.key.length === 1 && event.key !== ' ')) && !event.ctrlKey && !event.metaKey && !event.altKey) {
			// Letters always find a page: the key itself lands in the field.
			field?.focus({ preventScroll: true });
		}
	}
	function typed() {
		aimed = null;
		void tick().then(() => { if (list) list.scrollTop = 0; });
	}
</script>

<svelte:window onkeydowncapture={keydown} />

<div class="places" class:foot>
	<nav bind:this={list} aria-label="Places" data-places>
		{#each shown as row (row.id)}
			{@const waits = placeFact(row.id)}
			{@const fact = waits ?? quiet(row.id)}
			<button type="button" class:on={row === at} class:small={row.id === 'updates'} data-slide-to={row.id} aria-current={isCurrent(row) ? 'page' : undefined}
				onpointerenter={() => aim(row)} onfocus={() => aim(row)} onclick={() => go(row)}><span class="nm">{row.label}</span>{#if fact}{' '}<span class="fact" class:waits>{fact}</span>{/if}</button>
		{/each}
		<p class="none" role="status">{shown.length ? '' : 'No page by that name.'}</p>
	</nav>
	<div class="find">
		{#if foot}<MenuButton open={crossed} label="Close menu" onOpen={onClose} {onClose} />{/if}
		<input bind:this={field} bind:value={query} oninput={typed} type="text" placeholder="Go to a page" aria-label="Go to a page" autocomplete="off" autocapitalize="off" spellcheck="false" enterkeyhint="go" />
	</div>
</div>

<style>
	.places { display: flex; flex: 1; flex-direction: column-reverse; min-width: 0; min-height: 0; }
	.places.foot { flex-direction: column; }
	nav { min-height: 0; padding: 0 0 12px; overflow: hidden auto; overscroll-behavior: contain; scrollbar-width: none; }
	nav::-webkit-scrollbar { display: none; }
	.foot nav { padding: 12px 0 6px; }

	nav button {
		display: flex;
		align-items: center;
		gap: 10px;
		box-sizing: border-box;
		width: 100%;
		min-height: var(--place-height, 40px);
		padding: 0 22px;
		border: 0;
		background: none;
		color: color-mix(in oklab, var(--foreground) 62%, var(--popover));
		font: inherit;
		font-size: 26px;
		font-weight: 620;
		line-height: 1.3;
		letter-spacing: -0.025em;
		text-align: left;
		cursor: pointer;
		-webkit-tap-highlight-color: transparent;
		transition: color 0.16s ease, translate 0.3s var(--spring-move);
	}
	.nm { flex: none; }
	/* On the name's own baseline. */
	.fact { min-width: 0; margin-top: 0.55em; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 13.5px; font-weight: 400; letter-spacing: 0; font-variant-numeric: tabular-nums; color: var(--muted-foreground); animation: fact-in var(--dur-move) ease; }
	.fact.waits { font-weight: 500; color: color-mix(in oklab, var(--warning) 62%, var(--foreground)); }
	@keyframes fact-in { from { opacity: 0; } }
	nav .small { min-height: 34px; margin-top: 4px; font-size: 15px; font-weight: 450; letter-spacing: 0; }

	/* Where Enter, a tap or letting go leads. A finger that slides marks it itself (menu-slide). */
	nav:not(:has(:global([data-under]))) .on, nav button:global([data-under]) { color: var(--foreground); translate: 6px 0; }
	nav button[aria-current='page'] .nm { text-decoration: underline; text-decoration-thickness: 2px; text-underline-offset: 6px; text-decoration-color: var(--primary); }
	nav button:active { opacity: 0.55; }
	nav button:focus-visible { outline: none; }
	/* The colour alone is too little there. */
	@media (forced-colors: active) { nav button:focus-visible { outline: 2px solid; outline-offset: -2px; } }
	.none { margin: 0; padding: 4px 22px 8px; font-size: 16px; color: var(--muted-foreground); }
	.none:empty { display: none; }

	/* In the bar's place: its height, and its button where the bar has it. */
	.find { display: flex; flex: none; align-items: center; height: var(--bar-height, 52px); padding: 0 22px; }
	.foot .find { padding: 0 16px 0 var(--bar-pad, 5px); }
	input { flex: 1; min-width: 0; height: 42px; padding: 0; border: 0; outline: none; background: none; color: inherit; font: inherit; font-size: 16px; }
	.foot input { padding-left: 10px; }
	input::placeholder { color: var(--muted-foreground); opacity: 1; }

	@media (prefers-reduced-motion: reduce) {
		nav button { transition: none; }
		.fact { animation: none; }
	}
</style>
