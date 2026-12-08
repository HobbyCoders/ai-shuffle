<script lang="ts">
	// The phone UI's root (mobile/ renders RootLayout with mobileApp) around a
	// protected page that reports the auth state it mounted under.
	import RootLayout from '$lib/components/layout/RootLayout.svelte';
	import AuthMountProbe from './AuthMountProbe.svelte';

	let { mounts }: { mounts: (authenticated: boolean | undefined) => void } = $props();
</script>

<RootLayout mobileApp>
	<AuthMountProbe {mounts} />
</RootLayout>
