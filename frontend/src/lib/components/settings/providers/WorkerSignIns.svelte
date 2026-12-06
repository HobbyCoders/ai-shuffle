<script lang="ts">
	/**
	 * This sign-in on the account's other workers. Claude Code's subscription
	 * sign-in and Antigravity's Google sign-in live on each machine, so one can
	 * be signed out on a worker while this one is fine. The list shows each
	 * other worker's state and signs it in from here: the sign-in runs on that
	 * worker (its own `claude auth login`, or its own Antigravity sign-in) and
	 * only the link and the pasted code travel.
	 */
	import { onDestroy, onMount } from 'svelte';
	import { RefreshCw, SquareTerminal } from 'lucide-svelte';
	import { getErrorMessage } from '$lib/api/client';
	import {
		getWorkerSignIns,
		outcomeMessage,
		signInStepOrThrow,
		type WorkerSignIns
	} from '$lib/api/worker-sign-ins';
	import { claudePlanLabel } from '$lib/api/claude-cli';
	import RowGroup from '../rows/RowGroup.svelte';
	import SettingRow from '../rows/SettingRow.svelte';
	import ValueText from '../rows/ValueText.svelte';
	import ClaudeCliTerminal from './setup/ClaudeCliTerminal.svelte';
	import AntigravitySignIn from './setup/AntigravitySignIn.svelte';
	import { ClaudeCliLogin } from './claude-cli-login.svelte';

	interface Props {
		kind: 'claude' | 'antigravity';
		/** The Antigravity sign-in row (kind antigravity). */
		providerId?: string;
		/** Business sign-in needs a browser on the worker: status only. */
		statusOnly?: boolean;
		readOnly?: boolean;
	}

	let { kind, providerId, statusOnly = false, readOnly = false }: Props = $props();

	let workers = $state<WorkerSignIns[] | null>(null);
	let loading = $state(false);
	let error = $state('');
	/** The worker being signed in from here. */
	let active = $state<{ id: string; name: string } | null>(null);
	let cli = $state<ClaudeCliLogin | null>(null);
	let destroyed = false;

	const others = $derived((workers ?? []).filter((w) => !w.is_self));

	async function load(fresh = false) {
		loading = true;
		try {
			const answer = await getWorkerSignIns(fresh);
			if (destroyed) return;
			workers = answer.workers;
			error = '';
		} catch (e) {
			if (!destroyed) error = getErrorMessage(e, 'Could not ask the other workers');
		} finally {
			loading = false;
		}
	}

	type Row = { tone: 'ok' | 'warn' | 'err' | undefined; value: string; hint?: string; canSignIn: boolean; continuing?: boolean };

	function describe(w: WorkerSignIns): Row {
		const problem = outcomeMessage(w, w.device_name);
		if (problem || !w.status) {
			return { tone: undefined, value: w.outcome === 'offline' ? 'Offline' : 'Unknown', hint: problem ?? undefined, canSignIn: false };
		}
		if (kind === 'claude') {
			const c = w.status.claude;
			if (!c) return { tone: undefined, value: 'Unknown', canSignIn: false };
			if (!c.installed) return { tone: 'warn', value: 'Claude Code not installed', canSignIn: false };
			if (c.signed_in) {
				const plan = claudePlanLabel(c.plan);
				return { tone: 'ok', value: 'Signed in', hint: [c.email, plan].filter(Boolean).join(' · ') || undefined, canSignIn: false };
			}
			if (c.signed_in === null) return { tone: undefined, value: 'Unknown', hint: 'The CLI did not answer', canSignIn: c.terminal };
			return {
				tone: 'warn',
				value: 'Not signed in',
				hint: c.terminal ? undefined : 'Run claude auth login on that worker',
				canSignIn: c.terminal,
				continuing: c.login_running
			};
		}
		if (!w.status.antigravity_installed) return { tone: 'warn', value: 'Antigravity not installed', canSignIn: false };
		const row = w.status.antigravity.find((r) => r.provider_id === providerId);
		if (!row) return { tone: undefined, value: 'Not synced yet', hint: 'This sign-in has not reached that worker', canSignIn: false };
		if (row.signed_in) return { tone: 'ok', value: 'Signed in', canSignIn: false };
		// A sign-in left waiting there is replaced by a new start.
		return { tone: 'warn', value: 'Not signed in', canSignIn: !statusOnly };
	}

	function claudeLogin(target: { id: string; name: string }): ClaudeCliLogin {
		const step = (body: Parameters<typeof signInStepOrThrow>[2]) =>
			signInStepOrThrow(target.id, target.name, body).then((r) => {
				if (!r.terminal) throw new Error(`No terminal answer from ${target.name}.`);
				return r.terminal;
			});
		return new ClaudeCliLogin({
			start: () => step({ operation: 'claude-login', step: 'start' }),
			read: (offset) => step({ operation: 'claude-login', step: 'read', offset }),
			send: (text, offset) => step({ operation: 'claude-login', step: 'send', text, offset }),
			cancel: () => step({ operation: 'claude-login', step: 'cancel' }),
			finished: () => load(true)
		});
	}

	function signIn(w: WorkerSignIns) {
		close();
		active = { id: w.device_id, name: w.device_name };
		if (kind === 'claude') {
			cli = claudeLogin(active);
			void cli.startLogin();
		}
	}

	function close() {
		cli?.dispose();
		cli = null;
		active = null;
	}

	async function checkAgent(w: WorkerSignIns) {
		if (!providerId) return;
		try {
			await signInStepOrThrow(w.device_id, w.device_name, { operation: 'agy-check', provider_id: providerId });
		} catch (e) {
			error = getErrorMessage(e, `Could not ask ${w.device_name}`);
		}
		await load(true);
	}

	onMount(() => void load());
	onDestroy(() => {
		destroyed = true;
		cli?.dispose();
	});
</script>

{#if others.length || error}
	<RowGroup title="Other workers" id="providers-worker-sign-ins">
		{#snippet actions()}
			<button type="button" class="st-btn icon ghost sm" disabled={loading} onclick={() => load(true)} aria-label="Check the other workers again"
				><RefreshCw /></button
			>
		{/snippet}
		{#each others as w (w.device_id)}
			{@const row = describe(w)}
			<SettingRow label={w.device_name} hint={row.hint}>
				<ValueText status={row.tone} value={row.value} />
				{#if row.canSignIn && !readOnly && active?.id !== w.device_id}
					<button type="button" class="st-btn" onclick={() => signIn(w)}
						><SquareTerminal />{row.continuing ? 'Continue sign-in' : 'Sign in'}</button
					>
				{:else if kind === 'antigravity' && w.outcome === 'ok' && !readOnly && active?.id !== w.device_id}
					<button type="button" class="st-btn ghost" onclick={() => checkAgent(w)}>Check</button>
				{/if}
			</SettingRow>
		{/each}
		{#if error}<p class="pv-msg err" role="alert">{error}</p>{/if}
	</RowGroup>
{/if}

{#if active && kind === 'claude' && cli}
	<RowGroup title={`Sign in on ${active.name}`} bare>
		<ClaudeCliTerminal {cli} worker={active.name} onClose={close} />
	</RowGroup>
{:else if active && kind === 'antigravity' && providerId}
	{@const target = active}
	<p class="pv-note">Signing in Antigravity on {target.name}. Google's page opens here; the sign-in stays on {target.name}.</p>
	{#key target.id}
		<AntigravitySignIn
			rowId={providerId}
			worker={target}
			onSignedIn={() => {
				close();
				void load(true);
			}}
			onCancel={close}
			onEnded={() => void load(true)}
		/>
	{/key}
{/if}
