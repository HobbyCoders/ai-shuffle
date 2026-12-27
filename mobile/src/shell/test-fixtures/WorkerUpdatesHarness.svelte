<script lang="ts">
	/** The real update button and the real Workers sheet, wired as MobileAppLayout and the Sidebar wire them. */
	import DesktopUpdateButton from '$lib/components/layout/sidebar/DesktopUpdateButton.svelte';
	import WorkerSwitcher from '../WorkerSwitcher.svelte';

	let { isAdmin = true }: { isAdmin?: boolean } = $props();
	let open = $state(false);
	let name = $state<string | null>(null);
</script>

<div data-testid="home">
	<DesktopUpdateButton onOpen={() => (open = true)} />
	{#if name}<button type="button" onclick={() => (open = true)}>{name}, switch</button>{/if}
</div>
<WorkerSwitcher {isAdmin} bind:open bind:name />
