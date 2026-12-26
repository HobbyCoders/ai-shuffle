<script lang="ts">
	/** Test double for $lib MainPanel: the shell's bar over a page to touch and a composer to type in. */
	import type { Snippet } from 'svelte';

	let { header }: { header: Snippet<[Record<string, unknown>]> } = $props();
</script>

<main class="main-panel">
	{@render header({ isSessionView: true, embedded: false, subagentChat: false })}
	<p data-testid="transcript">Transcript</p>
	<div data-message-editor><div contenteditable="true" role="textbox" aria-label="Message" tabindex="0"></div></div>
</main>
