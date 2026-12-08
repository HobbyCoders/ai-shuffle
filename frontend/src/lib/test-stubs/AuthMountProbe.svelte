<script lang="ts">
	import { onMount } from 'svelte';
	import { auth } from '$lib/stores/auth.svelte';

	let { mounts }: { mounts: (authenticated: boolean | undefined) => void } = $props();
	onMount(() => mounts(auth.current.status?.authenticated));
</script>

<p>Protected page</p>
