<script lang="ts">
	/** Test double for $lib Sidebar as the phone's home: the shell's own snippets, and a way to open a chat. */
	import type { Snippet } from 'svelte';

	let {
		onNewSession,
		onOpenSession,
		homeBar,
		homeNote,
		homeFoot
	}: {
		onNewSession: () => void;
		onOpenSession: (sessionId: string) => void;
		homeBar?: Snippet<[{ ask: () => void; askLabel: string }]>;
		homeNote?: Snippet;
		homeFoot?: Snippet;
	} = $props();
</script>

<div data-testid="sidebar">
	<h1 tabindex="-1" data-home-title>All quiet</h1>
	{@render homeNote?.()}
	<button type="button" data-session-card="s-1" onclick={() => onOpenSession('s-1')}><span class="title">Fix login</span></button>
	{@render homeFoot?.()}
	{@render homeBar?.({ ask: onNewSession, askLabel: 'Ask anything' })}
</div>
