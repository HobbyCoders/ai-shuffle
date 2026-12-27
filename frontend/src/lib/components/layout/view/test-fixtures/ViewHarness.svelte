<script lang="ts">
	import ViewPage from './ViewPage.svelte';
	let { active = true, contentFirst = false, beside = false, readOnly = true }: { active?: boolean; contentFirst?: boolean; beside?: boolean; readOnly?: boolean } = $props();
</script>
<ViewPage {active} {contentFirst} {beside} {readOnly} />
