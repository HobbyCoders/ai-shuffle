<script lang="ts">
	/**
	 * AgentRow — the owner's agent, pinned above the lanes (issue #2261).
	 *
	 * Not a chat row: it has no swipe, no long press, no menu and no hover
	 * actions, because the agent's conversation cannot be moved, settled,
	 * snoozed, archived or deleted. On the desktop it is a card of its own that
	 * never scrolls away, with the call beside it. A click opens the conversation, which
	 * lives on the agent's home worker and opens here as a mirrored chat does
	 * on any other worker. On the phone's home it is a panel above the lanes, so
	 * it does not read as one more chat to settle or snooze.
	 */
	import type { AgentRowState } from './agent-row';
	import { onMount } from 'svelte';
	import { AudioLines } from 'lucide-svelte';
	import { isVoiceEnabled } from '$lib/api/voice';
	import { isCallSurfaceActive, startCallForSession, voiceCallState } from '$lib/services/voiceCall';
	import { reportCallStartFailure } from '$lib/services/voiceCallOutcome';
	import StateLine, { type LineState } from '$lib/components/ui/StateLine.svelte';

	interface Props {
		name: string;
		state: AgentRowState;
		/** The conversation is the chat on screen. */
		active?: boolean;
		phone?: boolean;
		/** At rest: how long ago it last did anything. */
		lastActive?: string | null;
		/** Desktop: the conversation a call from here belongs to. */
		callId?: string | null;
		onOpen: () => void;
	}

	let { name, state: status, active = false, phone = false, lastActive = null, callId = null, onOpen }: Props = $props();

	const line = $derived<LineState>(status.kind === 'working' ? 'working' : status.kind === 'needs' ? 'needs' : 'done');
	const waitingLabel = $derived(
		status.waiting === null ? '' : `, ${status.waiting} waiting for you`
	);
	// The status line says what waits, also while the agent's worker is offline.
	const said = $derived(
		status.waiting === null ? (lastActive ? `Last active ${lastActive}` : status.label)
			: status.kind === 'needs' ? `${status.waiting} waiting for you`
				: `${status.label}, ${status.waiting} waiting for you`
	);

	let voice = $state(false);
	let calling = $state(false);
	onMount(() => { if (!phone) void isVoiceEnabled().then((on) => { voice = on; }, () => {}); });
	const canCall = $derived(!phone && voice && !!callId && status.kind !== 'offline' && !isCallSurfaceActive($voiceCallState, callId));
	/** The call runs in its conversation, so that opens first. */
	async function call() {
		if (!callId || calling) return;
		calling = true;
		onOpen();
		try {
			await startCallForSession(callId, { attach: true });
		} catch (error) {
			reportCallStartFailure(error, callId);
		} finally {
			calling = false;
		}
	}
</script>

{#snippet row()}
<button
	type="button"
	class="agent-row"
	class:active
	class:phone
	aria-current={active ? 'page' : undefined}
	aria-label={`${name}, ${status.label}${waitingLabel}`}
	title={name}
	data-agent-row
	data-ui-agent-status={status.kind}
	data-ui-agent-waiting={status.waiting ?? 0}
	onclick={onOpen}
>
	<span class="face"><StateLine state={line} width={phone ? 24 : 26} height={14} /></span>
	<span class="body">
		<span class="nm">{name}</span>
		<span class="st {status.kind}">{said}</span>
	</span>
	{#if phone}<span class="talk" aria-hidden="true">Talk</span>{/if}
</button>
{/snippet}

{#if phone}{@render row()}{:else}
	<div class="agent-card" class:active data-agent-card>
		{@render row()}
		{#if canCall}
			<button type="button" class="call" aria-label={`Talk to ${name}`} title={`Talk to ${name}`} disabled={calling} aria-busy={calling || undefined} onclick={call}>
				<AudioLines size={18} strokeWidth={1.8} aria-hidden="true" />
			</button>
		{/if}
	</div>
{/if}

<style>
	.agent-card { display: flex; align-items: center; min-height: 62px; border-radius: var(--float-radius); background: var(--background); box-shadow: var(--float-edge), 0 1px 3px color-mix(in oklch, black 5%, transparent); }
	.agent-card.active { background: color-mix(in oklab, var(--row-selected) 60%, var(--background)); }
	.agent-row { display: grid; flex: 1; grid-template-columns: 26px minmax(0, 1fr); align-items: center; column-gap: 12px; min-width: 0; min-height: 62px; padding: 8px 12px; border: 0; border-radius: var(--float-radius); background: none; color: var(--foreground); font: inherit; text-align: left; cursor: pointer; }
	.agent-card .agent-row:hover { background: var(--row-hover); }
	.agent-row:focus-visible, .call:focus-visible { outline: 2px solid var(--ring); outline-offset: -2px; }
	.call { display: grid; flex: none; place-items: center; width: 38px; height: 38px; margin: 0 12px 0 4px; padding: 0; border: 0; border-radius: 50%; background: var(--muted); color: var(--foreground); cursor: pointer; }
	.call:hover { background: color-mix(in oklab, var(--foreground) 10%, var(--muted)); }
	.call:disabled { opacity: 0.6; cursor: progress; }
	.body { display: block; min-width: 0; }
	.nm, .st { display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
	.nm { font-size: 15.5px; font-weight: 600; line-height: 21px; letter-spacing: -0.01em; }
	.st { font-size: 14px; line-height: 21px; color: var(--muted-foreground); }
	.agent-card .face { width: 26px; height: 14px; background: none; }
	.agent-card .st.needs { color: var(--foreground); }

	/* The panel: the thumb bar's surface, where a chat has none. Its left edge sits
	   out from the chats' so their names still line up under the agent's. */
	.agent-row.phone { flex: none; grid-template-columns: 36px minmax(0, 1fr) auto; column-gap: 12px; width: calc(100% - 20px); margin: 0 10px 14px; padding: 12px 16px 12px 10px; border: 0; border-radius: 24px; background: var(--muted); color: var(--foreground); }
	.agent-row.phone:active { background: color-mix(in oklab, var(--foreground) 7%, var(--muted)); }
	.face { display: grid; place-items: center; width: 36px; height: 36px; border-radius: 50%; background: var(--background); }
	.talk { font-size: 15px; color: var(--muted-foreground); }
	.agent-row.phone .nm { font-size: 17px; font-weight: 550; line-height: 1.41; letter-spacing: -0.012em; }
	.agent-row.phone .st { font-size: 15px; line-height: 1.46; }
	.agent-row.phone .st.needs { color: color-mix(in oklab, var(--warning) 62%, var(--foreground)); }
</style>
