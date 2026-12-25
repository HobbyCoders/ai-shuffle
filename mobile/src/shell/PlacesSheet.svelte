<script lang="ts">
	/** Every place in the app besides the chats. */
	import PhoneSheet from '$lib/components/ui/PhoneSheet.svelte';
	import type { ViewType } from '$lib/stores/layout.svelte';
	import { terminals } from '$lib/stores/terminals.svelte';
	import { terminalAccess } from '$lib/terminal/gating';

	interface Props {
		open: boolean;
		onClose: () => void;
		onOpenFeature: (feature: ViewType) => void;
		isAdmin?: boolean;
	}
	let { open, onClose, onOpenFeature, isAdmin = false }: Props = $props();

	const places = $derived<{ id: ViewType; label: string }[]>([
		{ id: 'project', label: 'Projects' },
		{ id: 'build', label: 'Agents' },
		{ id: 'file-browser', label: 'Files' },
		{ id: 'notes', label: 'Notes' },
		...(isAdmin ? [{ id: 'automations' as const, label: 'Automations' }] : []),
		{ id: 'prs', label: 'Pull requests' },
		{ id: 'stats', label: 'Stats' },
		{ id: 'docs', label: 'Docs' },
		...(isAdmin && terminalAccess(terminals.capability).kind === 'ready' ? [{ id: 'terminal' as const, label: 'Terminal' }] : []),
		...(isAdmin ? [{ id: 'settings' as const, label: 'Settings' }] : [])
	]);
	function go(place: ViewType) {
		onClose();
		onOpenFeature(place);
	}
</script>

<PhoneSheet {open} title="Go to" marker="placesSheet" initialFocus=".phone-sheet-row" {onClose}>
	<div class="phone-sheet-group">
		{#each places as place (place.id)}
			<button type="button" class="phone-sheet-row" onclick={() => go(place.id)}>{place.label}</button>
		{/each}
	</div>
</PhoneSheet>
