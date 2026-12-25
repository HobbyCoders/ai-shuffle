<script lang="ts">
	/**
	 * PlacesSheet: where else to go in the app. The four places used most are
	 * large; More has the rest. A place this viewer cannot open is left out.
	 */
	import { onMount } from 'svelte';
	import PhoneMenu from '$lib/components/ui/PhoneMenu.svelte';
	import PhoneSheet from '$lib/components/ui/PhoneSheet.svelte';
	import { terminalAccess } from '$lib/terminal/gating';
	import { terminals } from '$lib/stores/terminals.svelte';
	import { activeView, type ViewType } from '$lib/stores/layout.svelte';
	import { preloadPanelForView } from '$lib/components/deck/lazy/panels';

	interface Props {
		open: boolean;
		onClose: () => void;
		onOpenFeature: (feature: ViewType) => void;
		isAdmin?: boolean;
	}

	let { open, onClose, onOpenFeature, isAdmin = false }: Props = $props();

	interface Place { id: ViewType; label: string; members?: ViewType[] }
	const SETTINGS_MEMBERS: ViewType[] = ['plugins', 'mcp', 'hooks'];

	// The worker's own answer decides whether there is a terminal to open.
	onMount(() => { if (isAdmin) void terminals.ensureCapability(); });
	const terminalReady = $derived(isAdmin && terminalAccess(terminals.capability).kind === 'ready');

	const main = $derived<Place[]>([
		{ id: 'project', label: 'Projects' },
		{ id: 'build', label: 'Agents', members: ['profile'] },
		{ id: 'file-browser', label: 'Files' },
		...(isAdmin ? [{ id: 'settings' as const, label: 'Settings', members: SETTINGS_MEMBERS }] : [])
	]);
	const rest = $derived<Place[]>([
		{ id: 'notes', label: 'Notes' },
		{ id: 'prs', label: 'Pull requests' },
		...(isAdmin ? [{ id: 'automations' as const, label: 'Automations' }] : []),
		{ id: 'stats', label: 'Stats' },
		{ id: 'docs', label: 'Docs' },
		...(terminalReady ? [{ id: 'terminal' as const, label: 'Terminal' }] : [])
	]);

	const current = $derived($activeView?.type ?? null);
	let moreOpen = $state(false);
	$effect(() => { if (!open) moreOpen = false; });

	function go(place: Place) {
		onClose();
		onOpenFeature(place.id);
	}
</script>

{#snippet link(place: Place, look: string)}
	<button type="button" class={look} aria-current={current === place.id || (current && place.members?.includes(current)) ? 'page' : undefined}
		onpointerdown={() => preloadPanelForView(place.id)} onclick={() => go(place)}>{place.label}</button>
{/snippet}

<PhoneSheet {open} title="Go to" marker="placesSheet" initialFocus=".phone-menu-lead" {onClose}>
	<PhoneMenu label="Places" bind:moreOpen>
		{#snippet lead()}{#each main as place (place.id)}{@render link(place, 'phone-menu-lead')}{/each}{/snippet}
		{#snippet more()}{#each rest as place (place.id)}{@render link(place, 'phone-sheet-row')}{/each}{/snippet}
	</PhoneMenu>
</PhoneSheet>
