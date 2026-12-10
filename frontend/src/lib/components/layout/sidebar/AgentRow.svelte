<script lang="ts">
	/**
	 * AgentRow — the owner's agent, pinned above the lanes (issue #2261).
	 *
	 * Not a chat row: it has no swipe, no long press, no menu and no hover
	 * actions, because the agent's conversation cannot be moved, settled,
	 * snoozed, archived or deleted. A click opens the conversation, which
	 * lives on the agent's home worker and opens here as a mirrored chat does
	 * on any other worker.
	 */
	import type { AgentRowState } from './agent-row';

	interface Props {
		name: string;
		state: AgentRowState;
		/** The conversation is the chat on screen. */
		active?: boolean;
		onOpen: () => void;
	}

	let { name, state, active = false, onOpen }: Props = $props();

	const initial = $derived((name.trim().charAt(0) || 'A').toUpperCase());
	const waitingLabel = $derived(
		state.waiting === null ? '' : `, ${state.waiting} waiting for you`
	);
</script>

<button
	type="button"
	class="agent-row"
	class:active
	aria-current={active ? 'page' : undefined}
	aria-label={`${name}, ${state.label}${waitingLabel}`}
	title={name}
	data-agent-row
	data-ui-agent-status={state.kind}
	data-ui-agent-waiting={state.waiting ?? 0}
	onclick={onOpen}
>
	<span class="mark" aria-hidden="true">{initial}</span>
	<span class="body">
		<span class="nm">{name}</span>
		<span class="st"><span class="dot {state.kind}" aria-hidden="true"></span>{state.label}</span>
	</span>
	{#if state.waiting !== null}
		<span class="count" aria-hidden="true" title="Waiting for you">{state.waiting}</span>
	{/if}
</button>

<style>
	.agent-row {
		display: grid;
		grid-template-columns: 28px minmax(0, 1fr) auto;
		align-items: center;
		column-gap: 9px;
		width: 100%;
		margin-top: 8px;
		padding: 6px 8px;
		border: 1px solid var(--border);
		border-radius: var(--radius-control);
		background: var(--sidebar);
		color: var(--sidebar-foreground);
		text-align: left;
		cursor: pointer;
		transition: background-color 120ms ease;
	}
	.agent-row:hover { background: var(--row-hover); }
	.agent-row.active,
	.agent-row.active:hover { background: var(--row-selected); }
	.agent-row:focus-visible { outline: 2px solid var(--ring); outline-offset: -2px; }

	.mark {
		display: grid;
		place-items: center;
		width: 28px;
		height: 28px;
		border-radius: 50%;
		background: color-mix(in oklab, var(--primary) 16%, var(--sidebar));
		color: var(--primary);
		font-size: 13px;
		font-weight: 600;
	}

	.body { display: block; min-width: 0; }
	.nm {
		display: block;
		overflow: hidden;
		text-overflow: ellipsis;
		white-space: nowrap;
		font-size: 13.5px;
		font-weight: 500;
		line-height: 19px;
	}
	.st {
		display: flex;
		align-items: center;
		gap: 6px;
		font-size: 12px;
		line-height: 16px;
		color: var(--muted-foreground);
	}

	.dot {
		flex: none;
		width: 7px;
		height: 7px;
		border-radius: 50%;
		background: var(--subtle-foreground);
		forced-color-adjust: none;
	}
	.dot.working { background: var(--primary); }
	.dot.quiet { background: transparent; box-shadow: inset 0 0 0 1.5px var(--subtle-foreground); }
	.dot.needs { border-radius: 1.5px; background: var(--warning); transform: rotate(45deg); }
	.dot.offline { background: transparent; box-shadow: inset 0 0 0 1.5px var(--destructive); }

	.count {
		min-width: 20px;
		height: 20px;
		padding: 0 6px;
		border-radius: 10px;
		background: var(--primary);
		color: var(--primary-foreground);
		font-size: 11.5px;
		font-weight: 600;
		line-height: 20px;
		text-align: center;
	}
</style>
