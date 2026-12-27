<script lang="ts">
	import '$lib/components/ui/surfaces.css';
	/**
	 * OwnerAccessGate — what a browser sees before it is the owner, or before
	 * the owner has a password.
	 *
	 * - "create": no owner password yet, and this browser may create one (the
	 *   first-run step, or the blocking step after an upgrade). On a first run
	 *   it is drawn as the setup wizard's first two steps (welcome, then the
	 *   password), because until the password exists this browser cannot reach
	 *   anything else; /setup continues from the license step.
	 * - "login": a password exists and this browser is not signed in.
	 * - "account": the worker's remote access address, where the owner signs in
	 *   with the HobbyCoders account and approves the browser (AccountSignIn).
	 * - "password-first": that address, on a worker without an owner password.
	 * - otherwise a notice that this address cannot sign in.
	 */
	import { untrack } from 'svelte';
	import { KeyRound, Loader2, ShieldCheck } from 'lucide-svelte';
	import { getErrorMessage } from '$lib/api/client';
	import { createOwnerPassword, ownerLogin, type OwnerStatus } from '$lib/api/owner';
	import AccountSignIn from '$lib/components/AccountSignIn.svelte';
	import SetupProgress from '$lib/components/SetupProgress.svelte';
	import WelcomeStep from '$lib/components/setup/WelcomeStep.svelte';
	import SetupViewport from '$lib/components/setup/SetupViewport.svelte';
	import { markWelcomeSeen, setupSteps, welcomeSeen } from '$lib/components/setup/setup-steps';

	interface Props {
		status: OwnerStatus | null;
		authenticated: boolean;
		/** Called after a successful sign-in or password creation. */
		onDone: () => Promise<void> | void;
		/** Try again (re-check the connection). */
		onRetry: () => void;
		/** Setup has not been completed yet: show the wizard's welcome first. */
		firstRun?: boolean;
	}
	let { status, authenticated, onDone, onRetry, firstRun = false }: Props = $props();

	const mode = $derived<'create' | 'login' | 'account' | 'password-first' | 'notice'>(
		status && !status.password_set && (authenticated || status.setup_allowed)
			? 'create'
			: status && status.login_available && !authenticated
				? 'login'
				: status?.account_sign_in && !authenticated
					? 'account'
					: status?.account_sign_in_needs_password && !authenticated
						? 'password-first'
						: 'notice'
	);
	const minLength = $derived(status?.min_length ?? 12);

	// First run: the wizard's welcome, then the password step.
	// Decided once, when the gate opens; later status refreshes do not reset it.
	let showWelcome = $state(untrack(() => firstRun) && !welcomeSeen());
	const wizardSteps = setupSteps({ ownerStep: true });
	const completedSteps = $derived(new Set(showWelcome ? [] : ['welcome']));
	function continueFromWelcome() {
		markWelcomeSeen();
		showWelcome = false;
	}

	let password = $state('');
	let confirm = $state('');
	let busy = $state(false);
	let error = $state('');

	async function submit(event: SubmitEvent) {
		event.preventDefault();
		if (busy) return;
		error = '';
		if (mode === 'create') {
			if (password.length < minLength) { error = `Use at least ${minLength} characters.`; return; }
			if (password !== confirm) { error = 'The two passwords are different.'; return; }
		}
		busy = true;
		try {
			if (mode === 'create') await createOwnerPassword(password);
			else await ownerLogin(password);
			password = ''; confirm = '';
			await onDone();
		} catch (e: unknown) {
			error = getErrorMessage(e, mode === 'create' ? 'The password could not be saved.' : 'Sign-in failed.');
		} finally {
			busy = false;
		}
	}
</script>

{#snippet orConnectWithCode()}
	<p class="mt-5 text-center text-xs text-muted-foreground">
		Or <a href="/pair" class="underline">connect with a code</a>. That browser can start chats, but not open your other chats, the Vault or owner settings.
	</p>
{/snippet}

<SetupViewport step={mode === 'create' && firstRun && showWelcome ? 'welcome' : 'owner'}>
	{#if mode === 'create' && firstRun}
		<!-- The setup wizard's first two steps, before this browser can sign in. -->
		<div class="text-center mb-6 sm:mb-8">
			<h1 class="text-xl sm:text-2xl font-semibold text-foreground mb-2">{showWelcome ? 'Welcome to AI Shuffle' : 'Set an owner password'}</h1>
			<p class="text-muted-foreground text-sm sm:text-base">
				{showWelcome ? 'A few steps to set up this worker. It takes about five minutes.' : 'The password every browser on your network signs in with.'}
			</p>
		</div>
		<SetupProgress steps={wizardSteps} current={showWelcome ? 'welcome' : 'owner'} completed={completedSteps} />
		{#if showWelcome}
			<WelcomeStep onContinue={continueFromWelcome} />
		{:else}
			<form onsubmit={submit} class="space-y-4" aria-label="Set an owner password">
				<p class="text-muted-foreground text-sm">
					Every browser on your network signs in with it once and then stays signed in on that device for 30 days.
					Choose a long password you use nowhere else and keep it in a password manager: anyone who has it controls your agents.
				</p>
				<div>
					<label for="owner-new-password" class="block text-xs text-muted-foreground mb-1">New password (at least {minLength} characters)</label>
					<input id="owner-new-password" type="password" class="ui-input" autocomplete="new-password" bind:value={password} required minlength={minLength} />
				</div>
				<div>
					<label for="owner-confirm-password" class="block text-xs text-muted-foreground mb-1">Repeat it</label>
					<input id="owner-confirm-password" type="password" class="ui-input" autocomplete="new-password" bind:value={confirm} required />
				</div>
				{#if error}<p role="alert" class="text-destructive text-sm">{error}</p>{/if}
				<div class="flex gap-3">
					<button type="button" class="ui-button flex-1 py-3" onclick={() => (showWelcome = true)} disabled={busy}>Back</button>
					<button type="submit" class="ui-button primary flex-1 py-3" disabled={busy}>
						{#if busy}<Loader2 size={16} class="inline-block animate-spin mr-2" />{/if}Save password
					</button>
				</div>
				<p class="text-xs text-muted-foreground text-center">Phones signed in to your HobbyCoders account and paired browsers keep their own access.</p>
			</form>
		{/if}
	{:else}
		{#if mode === 'create'}
			<form onsubmit={submit} class="space-y-4" aria-labelledby="owner-create-heading">
				<div class="text-center">
					<ShieldCheck size={28} strokeWidth={1.5} class="mx-auto mb-3 text-muted-foreground" />
					<h1 id="owner-create-heading" class="text-xl font-semibold text-foreground mb-2">Set an owner password</h1>
					<p class="text-muted-foreground text-sm">
						Every browser on your network signs in with it once and then stays signed in on that device.
						Choose a long password you use nowhere else and keep it in a password manager: anyone who has it controls your agents.
					</p>
				</div>
				<div>
					<label for="owner-new-password" class="block text-xs text-muted-foreground mb-1">New password (at least {minLength} characters)</label>
					<input id="owner-new-password" type="password" class="ui-input" autocomplete="new-password" bind:value={password} required minlength={minLength} />
				</div>
				<div>
					<label for="owner-confirm-password" class="block text-xs text-muted-foreground mb-1">Repeat it</label>
					<input id="owner-confirm-password" type="password" class="ui-input" autocomplete="new-password" bind:value={confirm} required />
				</div>
				{#if error}<p role="alert" class="text-destructive text-sm">{error}</p>{/if}
				<button type="submit" class="ui-button primary w-full py-3" disabled={busy}>
					{#if busy}<Loader2 size={16} class="inline-block animate-spin mr-2" />{/if}Save password
				</button>
				<p class="text-xs text-muted-foreground text-center">Phones signed in to your HobbyCoders account and paired browsers keep their own access.</p>
			</form>
		{:else if mode === 'login'}
			<form onsubmit={submit} class="space-y-4" aria-labelledby="owner-login-heading">
				<div class="text-center">
					<KeyRound size={28} strokeWidth={1.5} class="mx-auto mb-3 text-muted-foreground" />
					<h1 id="owner-login-heading" class="text-xl font-semibold text-foreground mb-2">Sign in to AI Shuffle</h1>
					<p class="text-muted-foreground text-sm">Enter the owner password of this install.</p>
				</div>
				<div>
					<label for="owner-password" class="block text-xs text-muted-foreground mb-1">Owner password</label>
					<input id="owner-password" type="password" class="ui-input" autocomplete="current-password" bind:value={password} required />
				</div>
				{#if error}<p role="alert" class="text-destructive text-sm">{error}</p>{/if}
				<button type="submit" class="ui-button primary w-full py-3" disabled={busy || !password}>
					{#if busy}<Loader2 size={16} class="inline-block animate-spin mr-2" />{/if}Sign in
				</button>
				<p class="text-xs text-muted-foreground text-center">Forgot it? The Troubleshooting guide explains how to reset it from the server.</p>
			</form>
		{:else if mode === 'account'}
			<AccountSignIn {onDone} />
			{@render orConnectWithCode()}
		{:else if mode === 'password-first'}
			<div class="text-center">
				<ShieldCheck size={28} strokeWidth={1.5} class="mx-auto mb-3 text-muted-foreground" />
				<h1 class="text-xl font-semibold text-foreground mb-2">Set an owner password first</h1>
				<p role="status" class="text-muted-foreground mb-4 text-sm">
					This worker has no owner password yet, so account sign-in is not available here.
					Open AI Shuffle on your home network, set the password, then come back to this page.
				</p>
				<button type="button" class="ui-button primary w-full py-3" onclick={onRetry}>Try again</button>
			</div>
			{@render orConnectWithCode()}
		{:else}
			<div class="text-center">
				<p role="status" class="text-foreground mb-2">This browser cannot sign in to AI Shuffle at this address.</p>
				<p class="text-muted-foreground mb-3 text-sm">To sign in with the owner password, open it from your local network or your Tailscale network, using the server's address, localhost, or a hostname allowed by SHUFFLE_LOCAL_HOSTNAMES.</p>
				<p class="text-muted-foreground mb-4 text-sm">From anywhere else, open the worker's remote access address and sign in with its HobbyCoders account, use the Android app signed in to that account, or connect this browser with a code: Settings → Devices → Add device → Phone or browser. With a code you can start chats here, but not open your other chats, the Vault or owner settings.</p>
				<div class="flex flex-wrap justify-center gap-3">
					<a href="/pair" class="ui-button">Connect with a code</a>
					<button type="button" class="ui-button primary" onclick={onRetry}>Try again</button>
				</div>
			</div>
		{/if}
	{/if}
</SetupViewport>
