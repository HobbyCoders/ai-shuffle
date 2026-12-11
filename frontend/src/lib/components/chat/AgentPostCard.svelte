<script lang="ts">
	/**
	 * AgentPostCard — a post the owner's agent made into its conversation
	 * without a model turn (issue #2261): the post, a quiet source line (duty,
	 * trigger, duration, cost; missing ones left out) and "Show the work",
	 * which opens the run's own session. A task's progress line adds its status
	 * and updated time (AgentPostProgress); files a run attached show as
	 * download chips under the text (AgentPostFiles).
	 *
	 * The text may carry content copied from mail or web pages, so it renders
	 * as assistant prose does, but through renderUntrustedMarkdown: raw HTML as
	 * text, no images, code as a plain block. Then sanitised as every {@html} is.
	 */
	import type { ChatMessage } from '$lib/stores/types';
	import TurnSpeaker from './TurnSpeaker.svelte';
	import AgentPostProgress from './AgentPostProgress.svelte';
	import AgentPostFiles from './AgentPostFiles.svelte';
	import { agentPostView } from '$lib/utils/agent-post';
	import { renderUntrustedMarkdown } from '$lib/utils/chat-markdown';
	import { sanitizeHtml } from '$lib/utils/sanitize';
	import { openSessionLink, sessionHref } from '$lib/services/session-navigation';
	import { ownerAgent } from '$lib/stores/agent.svelte';
	import AgentActionCard, { proposedActions } from './AgentActionCard.svelte';

	interface Props {
		message: ChatMessage;
	}

	let { message }: Props = $props();

	const post = $derived(agentPostView(message));
	const html = $derived(post.text ? sanitizeHtml(renderUntrustedMarkdown(post.text)) : '');
	const name = $derived(ownerAgent.current?.name || 'Agent');
	// The post's stable id, which a tapped phone alert names (deep-link-focus).
	// The card's message id is its first event's, and carries a revision when
	// that event was already an update (a progress line, a file added early).
	const postId = $derived.by(() => {
		const id = message.systemData?.post_id;
		return typeof id === 'string' ? id : message.id.replace(/^agent-post:/, '');
	});
</script>

<div class="agent-post w-full" role="article" data-agent-post={postId}>
	<TurnSpeaker {name} timestamp={message.timestamp} />
	{#if post.title}
		<div class="post-title">{post.title}</div>
	{/if}
	{#if post.progress}
		<AgentPostProgress progress={post.progress} />
	{/if}
	<div
		class="prose prose-sm max-w-none wrap-break-word post-body"
		style="overflow-wrap: anywhere; word-break: break-word;"
	>{@html html}</div>
	{#if post.files.length}
		<AgentPostFiles files={post.files} />
	{/if}
	{#each proposedActions(message.systemData) as entry (entry.action_id)}
		<AgentActionCard {entry} postText={post.text} />
	{/each}
	{#if post.source.length || post.runSessionId}
		<div class="post-source">
			<div class="parts">
				{#each post.source as part, i (i)}
					<span class="part"><span class="txt">{part}</span></span>
				{/each}
				{#if post.runSessionId}
					<span class="part"><a
						class="show-work"
						href={sessionHref(post.runSessionId)}
						onclick={(e) => openSessionLink(e, post.runSessionId!)}
					>Show the work</a></span>
				{/if}
			</div>
		</div>
	{/if}
</div>

<style>
	.agent-post { min-width: 0; }
	.post-title {
		margin: 2px 0 4px;
		font-size: 14px;
		font-weight: 600;
		color: var(--foreground);
		overflow-wrap: anywhere;
	}
	.post-body :global(pre) {
		margin: 12px 0;
		padding: 12px 16px;
		overflow-x: auto;
		border-radius: var(--radius-control);
		background: var(--code-bg);
		color: var(--foreground);
		font-size: 13px;
		line-height: 1.55;
		white-space: pre;
		word-break: normal;
		overflow-wrap: normal;
	}
	.post-body :global(pre code) { background: none; padding: 0; font-size: inherit; }
	/* "duty · trigger · 2m 14s · $0.04 · Show the work". Every part carries its
	   separator; the row is shifted left by one separator and clipped, so the
	   separator that starts each wrapped line is hidden instead of leading it.
	   The separator is its own column: a part too long for one line (a long
	   duty name) wraps inside the text column, so its later lines start where
	   its first did, inside the box, never under the clipped separator. */
	.post-source {
		overflow: hidden;
		margin-top: 6px;
		padding: 2px 3px;
		font-size: 12px;
		line-height: 18px;
		color: var(--subtle-foreground);
	}
	.parts {
		display: flex;
		flex-wrap: wrap;
		align-items: baseline;
		gap: 2px 0;
		margin-left: -19px;
	}
	.part {
		display: inline-flex;
		align-items: baseline;
		min-width: 0;
		max-width: 100%;
	}
	.part::before {
		content: '·';
		flex: none;
		width: 16px;
		text-align: center;
		color: var(--subtle-foreground);
	}
	.txt, .show-work { min-width: 0; overflow-wrap: anywhere; }
	.show-work {
		color: var(--muted-foreground);
		text-decoration: underline;
		text-decoration-color: color-mix(in oklab, currentColor 40%, transparent);
		text-underline-offset: 2px;
	}
	.show-work:hover { color: var(--foreground); }
	.show-work:focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; border-radius: 2px; }
</style>
