<script lang="ts">
	/**
	 * PlacesSheet: the phone's menu, a sheet around the places (PlacesNav, shared
	 * with the desktop). It opens out of the bar at the thumb, whose place the way
	 * out and the field that finds a page take. The connected worker's name is the
	 * title, and the way to switch.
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

<PhoneSheet {open} title="Places" heading={worker.name ? heading : null} fromBar closeButton={false} marker="placesSheet" initialFocus="[data-places] .on" {onClose}>
	<PlacesNav {open} {onClose} {onOpen} {isAdmin} />
</PhoneSheet>

<style>
	/* Centred on the sheet, under its handle: the header has 14px more on the left. */
	.worker { display: flex; justify-content: center; padding-right: 14px; }
	/* The list scrolls and the field stays; both are set like the bar they came out of. */
	:global(.phone-sheet:has(> .phone-sheet-body [data-places]) > .phone-sheet-body) { --place-height: 44px; --bar-height: 58px; --bar-pad: 9px; display: flex; margin-top: 0; padding: 0; overflow: hidden; }
</style>
