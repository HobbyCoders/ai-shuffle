<script lang="ts">
	import ViewPage from './ViewPage.svelte';
	let { active = true, contentFirst = false, readOnly = true }: { active?: boolean; contentFirst?: boolean; readOnly?: boolean } = $props();
</script>
<ViewPage {active} {contentFirst} {readOnly} />
