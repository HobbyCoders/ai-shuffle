<script lang="ts">
	/**
	 * PlacesSheet: the phone's menu, a sheet around the places (PlacesNav, shared
	 * with the desktop). The connected worker's name is the title, and the way to
	 * switch.
	 */
	import { tick, type ComponentProps } from 'svelte';
	import PhoneSheet from '$lib/components/ui/PhoneSheet.svelte';
	import PlacesNav from '$lib/components/layout/places/PlacesNav.svelte';
	import WorkerName from '$lib/components/layout/places/WorkerName.svelte';

	interface Props extends ComponentProps<typeof PlacesNav> {
		worker: ComponentProps<typeof WorkerName>['worker'];
	}

	let { open, onClose, onOpen, worker, isAdmin = false }: Props = $props();

	/** The Workers sheet opens once this one has given up its Back step. */
	async function switchWorker() {
		onClose();
		await tick();
		worker.onOpen();
	}
</script>

{#snippet heading()}<div class="worker"><WorkerName worker={{ ...worker, onOpen: switchWorker }} slideTo /></div>{/snippet}

<PhoneSheet {open} title="Places" heading={worker.name ? heading : null} fromBar marker="placesSheet" initialFocus="[data-places] button" {onClose}>
	<PlacesNav {open} {onClose} {onOpen} {isAdmin} />
</PhoneSheet>

<style>
	/* Centred on the sheet, under its handle: the left gives up what Close takes on the right. */
	.worker { display: flex; justify-content: center; padding-left: 30px; }
</style>
