<script lang="ts" module>
	/** What the agent offers to take on first; a starter fills the composer, never sends. */
	export const AGENT_STARTERS = [
		'Send me a brief every morning at 7',
		'Watch CI and tell me when main breaks',
		'Triage my support inbox and draft replies'
	] as const;

	export function agentGreeting(name: string): string {
		return `I am ${name}. Tell me what to keep up with and I will get on with it. I ask before I send, post or delete anything.`;
	}
</script>

<script lang="ts">
	/**
	 * AgentGreeting — the empty state of the owner's agent conversation
	 * (issue #2261). It is the chat's empty state, not a stored message and
	 * not a model turn: the first message in the conversation replaces it.
	 */
	import { requestComposerInsert } from '$lib/stores/composer-insert';

	interface Props {
		name: string;
		sessionId: string;
	}

	let { name, sessionId }: Props = $props();

	const initial = $derived(([...name.trim()][0] || 'A').toUpperCase());
</script>

<div class="agent-greeting" data-agent-greeting>
	<div class="who">
		<span class="mark" aria-hidden="true">{initial}</span>
		<span class="nm">{name}</span>
	</div>
	<p class="say">{agentGreeting(name)}</p>
	<div class="starters" role="group" aria-label="Ways to start">
		{#each AGENT_STARTERS as text (text)}
			<button type="button" class="starter" onclick={() => requestComposerInsert(sessionId, text)}>{text}</button>
		{/each}
	</div>
</div>

<style>
	.agent-greeting {
		display: flex;
		flex-direction: column;
		gap: 10px;
		width: 100%;
		padding: 2rem 0.25rem 1.25rem;
	}
	.who { display: flex; align-items: center; gap: 9px; }
	.mark {
		flex: none;
		display: grid;
		place-items: center;
		width: 28px;
		height: 28px;
		border-radius: 50%;
		background: color-mix(in oklab, var(--primary) 16%, var(--background));
		color: var(--primary);
		font-size: 13px;
		font-weight: 600;
	}
	.nm { min-width: 0; overflow-wrap: anywhere; font-size: 0.875rem; font-weight: 600; color: var(--foreground); }
	.say {
		margin: 0;
		max-width: 60ch;
		overflow-wrap: anywhere;
		font-size: 0.9375rem;
		line-height: 1.6;
		color: var(--foreground);
	}
	.starters { display: flex; flex-wrap: wrap; gap: 8px; }
	.starter {
		padding: 6px 12px;
		border: 1px solid var(--border);
		border-radius: 999px;
		background: transparent;
		color: var(--foreground);
		font-size: 0.8125rem;
		line-height: 1.4;
		text-align: left;
		cursor: pointer;
		transition: background-color 120ms ease;
	}
	.starter:hover { background: var(--hover-overlay); }
	.starter:active { background: var(--selection-bg); }
	.starter:focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; }
	@media (max-width: 600px), (pointer: coarse) {
		.starter { min-height: 40px; }
	}
</style>
