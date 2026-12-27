<script lang="ts">
	/** A phone sheet whose menu has a More, as every caller builds one. */
	import PhoneMenu from '../PhoneMenu.svelte';
	import PhoneSheet from '../PhoneSheet.svelte';

	let { onClose }: { onClose: () => void } = $props();
</script>

<PhoneSheet open title="Menu" marker="moreSheet" {onClose}>
	<PhoneMenu>
		<button type="button">First</button>
		{#snippet more()}<button type="button">Hidden</button>{/snippet}
	</PhoneMenu>
</PhoneSheet>
