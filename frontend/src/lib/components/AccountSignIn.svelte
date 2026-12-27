<script lang="ts">
	import '$lib/components/ui/surfaces.css';
	/**
	 * Sign in at the remote access address with the worker's HobbyCoders
	 * account, then wait until someone who is already the owner allows this
	 * browser. Until then it can do nothing here but wait.
	 */
	import { onMount } from 'svelte';
	import { ExternalLink, Globe, Loader2 } from 'lucide-svelte';
	import { browserSignIn as signIn } from '$lib/stores/browser-sign-in.svelte';

	interface Props {
		/** Called once this browser is signed in. */
		onDone: () => Promise<void> | void;
	}
	let { onDone }: Props = $props();

	let codeOpen = $state(false);
	let code = $state('');
	let codeError = $state('');

	onMount(() => void signIn.resume());
	$effect(() => {
		if (signIn.state !== 'signed_in') return;
		signIn.reset();
		void onDone();
	});

	const until = $derived(
		signIn.expiresAt
			? new Date(signIn.expiresAt).toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' })
			: ''
	);

	function submitCode(event: SubmitEvent) {
		event.preventDefault();
		codeError = signIn.complete(code) ? '' : 'Paste the whole code from the account page.';
		if (!codeError) code = '';
	}
</script>

<section class="text-center" aria-labelledby="account-sign-in-heading">
	<Globe size={28} strokeWidth={1.5} class="mx-auto mb-3 text-muted-foreground" />
	{#if signIn.state === 'waiting'}
		<h1 id="account-sign-in-heading" class="text-xl font-semibold text-foreground mb-2">Waiting for approval</h1>
		<p class="text-muted-foreground mb-4 text-sm" role="status">
			On a device that is already signed in to this worker, open Settings → Devices, choose
			<strong class="text-foreground">{signIn.browserName}</strong> and allow it if it shows this code:
		</p>
		<p class="mb-4 font-mono text-3xl font-semibold tracking-widest text-foreground" data-testid="match-code">{signIn.matchCode}</p>
		<p class="text-muted-foreground mb-4 text-xs">This page continues by itself. The request ends at {until}.</p>
		<button type="button" class="ui-button w-full" onclick={() => void signIn.cancel()}>Cancel</button>
	{:else if signIn.state === 'signing_in'}
		<h1 id="account-sign-in-heading" class="text-xl font-semibold text-foreground mb-2">Sign in on the account page</h1>
		<p class="text-muted-foreground mb-4 text-sm" role="status">
			{#if signIn.confirming}
				<Loader2 size={16} class="mr-1 inline-block animate-spin" />Checking your sign-in…
			{:else}
				Use the HobbyCoders account that owns this worker, then come back to this tab.
			{/if}
		</p>
		{#if !signIn.confirming}
			{#if signIn.authorizationUrl}
				<!-- The account page reports back to this tab, so it keeps its opener. -->
				<a href={signIn.authorizationUrl} target="_blank" rel="opener" class="ui-button primary mb-3 w-full">
					<ExternalLink size={16} />Open the account page
				</a>
			{/if}
			{#if codeOpen}
				<form onsubmit={submitCode} class="mb-3 space-y-2 text-left">
					<label for="account-completion" class="block text-xs text-muted-foreground">One-time code from the account page</label>
					<input id="account-completion" class="ui-input font-mono" bind:value={code} autocomplete="off" autocapitalize="off" spellcheck={false} />
					{#if codeError}<p role="alert" class="text-destructive text-sm">{codeError}</p>{/if}
					<button type="submit" class="ui-button w-full">Continue</button>
				</form>
			{:else}
				<button type="button" class="ui-button mb-3 w-full" onclick={() => (codeOpen = true)}>Paste a code instead</button>
			{/if}
		{/if}
		<button type="button" class="ui-button ghost w-full" onclick={() => void signIn.cancel()}>Cancel</button>
	{:else}
		<h1 id="account-sign-in-heading" class="text-xl font-semibold text-foreground mb-2">Sign in to AI Shuffle</h1>
		<p class="text-muted-foreground mb-4 text-sm">
			Use the HobbyCoders account this worker is linked to. A new browser also needs your approval from a device that is
			already signed in.
		</p>
		{#if signIn.state === 'denied'}
			<p role="alert" class="text-destructive mb-3 text-sm">This browser was not allowed to sign in.</p>
		{:else if signIn.state === 'expired'}
			<p role="alert" class="text-destructive mb-3 text-sm">That sign-in ended before it was finished. Start again.</p>
		{/if}
		<button type="button" class="ui-button primary w-full py-3" disabled={signIn.busy} onclick={() => void signIn.start()}>
			{#if signIn.busy}<Loader2 size={16} class="inline-block animate-spin" />{/if}Sign in with HobbyCoders
		</button>
	{/if}
	{#if signIn.error}<p role="alert" class="text-destructive mt-3 text-sm">{signIn.error}</p>{/if}
</section>
