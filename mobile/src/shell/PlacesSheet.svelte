<script lang="ts">
	/**
	 * PlacesSheet: the menu. Every place is one tap: the four used most are
	 * large, the rest are quiet beside them. A place says one short fact when
	 * there is something to know (place-facts), and one this viewer cannot open is
	 * left out. The connected worker's name is the title, and the way to switch.
	 */
	import { onMount, tick } from 'svelte';
	import PhoneSheet from '$lib/components/ui/PhoneSheet.svelte';
	import { hasShellBridge, openNativeAppSettings, openPhoneSection } from '$lib/api/native-shell';
	import { terminalAccess } from '$lib/terminal/gating';
	import { terminals } from '$lib/stores/terminals.svelte';
	import { sessionOwnerBoundary } from '$lib/stores/session-owner';
	import { activeView, type ViewType } from '$lib/stores/layout.svelte';
	import { preloadPanelForView } from '$lib/components/deck/lazy/panels';
	import WorkerName from './WorkerName.svelte';
	import { loadPlaceFacts, placeFact } from './place-facts.svelte';

	interface Props {
		open: boolean;
		onClose: () => void;
		/** Go there; `name` is the word that was tapped. */
		onOpen: (feature: ViewType, name: HTMLElement) => void;
		worker: { name: string | null; trouble: string | null; label: string; onOpen: () => void };
		isAdmin?: boolean;
	}

	let { open, onClose, onOpen, worker, isAdmin = false }: Props = $props();

	interface Place { id: ViewType; label: string; members?: ViewType[] }
	const SETTINGS_MEMBERS: ViewType[] = ['plugins', 'mcp', 'hooks'];

	// The worker's own answer decides whether there is a terminal to open.
	onMount(() => { if (isAdmin) void terminals.ensureCapability(); });
	const terminalReady = $derived(isAdmin && terminalAccess(terminals.capability).kind === 'ready');
	// Asked afresh each time the menu opens, and for each account.
	$effect(() => {
		void $sessionOwnerBoundary;
		if (open) loadPlaceFacts(isAdmin);
	});

	const main = $derived<Place[]>([
		{ id: 'project', label: 'Projects' },
		{ id: 'build', label: 'Agents', members: ['profile'] },
		{ id: 'file-browser', label: 'Files' },
		isAdmin ? { id: 'settings', label: 'Settings', members: SETTINGS_MEMBERS } : { id: 'notes', label: 'Notes' }
	]);
	const rest = $derived<Place[]>([
		...(isAdmin ? [{ id: 'notes' as const, label: 'Notes' }] : []),
		{ id: 'prs', label: 'Pull requests' },
		...(isAdmin ? [{ id: 'automations' as const, label: 'Automations' }] : []),
		{ id: 'stats', label: 'Stats' },
		{ id: 'docs', label: 'Docs' },
		...(terminalReady ? [{ id: 'terminal' as const, label: 'Terminal' }] : [])
	]);
	// Settings holds the app's own pages (account, workers, phone tools). A viewer
	// without Settings still has to reach them.
	const phonePage = $derived(!isAdmin && hasShellBridge());
	function openPhonePage() {
		onClose();
		if (!openPhoneSection('account')) openNativeAppSettings();
	}

	const current = $derived($activeView?.type ?? null);

	function go(place: Place, event: MouseEvent) {
		const name = (event.currentTarget as HTMLElement).querySelector<HTMLElement>('.nm')!;
		onOpen(place.id, name);
		onClose();
	}
	/** The Workers sheet opens once this one has given up its Back step. */
	async function switchWorker() {
		onClose();
		await tick();
		worker.onOpen();
	}
</script>

{#snippet link(place: Place, i: number)}
	{@const fact = placeFact(place.id)}
	<button type="button" style:--i={i} data-slide-to={place.id} aria-current={current === place.id || (current && place.members?.includes(current)) ? 'page' : undefined}
		onpointerdown={() => preloadPanelForView(place.id)} onclick={(event) => go(place, event)}><span class="nm">{place.label}</span>{#if fact}{' '}<span class="fact">{fact}</span>{/if}</button>
{/snippet}
{#snippet heading()}<div class="worker"><WorkerName worker={{ ...worker, onOpen: switchWorker }} slideTo /></div>{/snippet}

<PhoneSheet {open} title="Places" heading={worker.name ? heading : null} fromBar marker="placesSheet" initialFocus="[data-places] button" {onClose}>
	<nav class="places" aria-label="Places" data-places>
		<div class="main">{#each main as place, i (place.id)}{@render link(place, i)}{/each}</div>
		<div class="rest">
			{#each rest as place, i (place.id)}{@render link(place, main.length + i)}{/each}
			{#if phonePage}<button type="button" style:--i={main.length + rest.length} data-slide-to="this-phone" onclick={openPhonePage}>This phone</button>{/if}
		</div>
	</nav>
</PhoneSheet>

<style>
	button {
		display: flex;
		flex: none;
		flex-wrap: wrap;
		align-items: baseline;
		align-content: center;
		gap: 0 6px;
		width: 100%;
		min-height: 44px;
		border: 0;
		padding: 0;
		background: none;
		color: var(--foreground);
		font: inherit;
		text-align: left;
		cursor: pointer;
		-webkit-tap-highlight-color: transparent;
		transition: opacity var(--dur-quick) ease, translate var(--dur-quick) var(--spring-quick, ease);
		animation: place-in var(--dur-move) var(--spring-move) calc(30ms + var(--i) * 14ms) backwards;
	}
	@keyframes place-in { from { opacity: 0; translate: 0 14px; } }
	/* Centred on the sheet, under its handle: the left gives up what Close takes on the right. */
	.worker { display: flex; justify-content: center; padding-left: 30px; }
	/* Two columns with rows of one height, spread over the taller one: the first
	   and the last places share a baseline however many there are. The small text
	   sits lower by the difference of the two sizes. Large text puts one column
	   under the other. */
	.places { display: flex; flex-wrap: wrap; gap: 8px 16px; padding-bottom: 8px; font-size: 17px; }
	.places > div { display: flex; flex-direction: column; justify-content: space-between; }
	.main { flex: 1 1 6.4em; gap: 10px; }
	.rest { position: relative; top: 0.235em; flex: 100 1 7em; gap: 4px; min-width: min-content; max-width: 10.2em; }
	.rest:has(> :nth-child(6)) { gap: 0; }
	.main button { font-size: 28px; font-weight: 600; line-height: 1.28; letter-spacing: -0.022em; }
	.rest button { line-height: 1.4; color: var(--muted-foreground); }
	.nm { white-space: nowrap; }
	.fact { font-size: 14px; line-height: 1.3; white-space: nowrap; color: color-mix(in oklab, var(--warning) 62%, var(--foreground)); animation: fact-in var(--dur-move) ease; }
	@keyframes fact-in { from { opacity: 0; } }

	button[aria-current='page'] .nm { text-decoration: underline; text-decoration-thickness: 2px; text-underline-offset: 7px; text-decoration-color: var(--primary); }
	button:active { opacity: 0.45; transition: none; }
	button:focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; border-radius: 10px; }
	:global([data-menu-slide]) button:focus-visible { outline: none; }
	/* A finger sliding over the menu: the place under it stands out, the rest step back. */
	.places:has(:global([data-under])) button:not(:global([data-under])) { opacity: 0.35; }
	button:global([data-under]) { translate: 8px 0; }
	@media (prefers-reduced-motion: reduce) {
		button, .fact { animation: none; transition: none; }
		button:global([data-under]) { translate: none; }
	}
</style>
