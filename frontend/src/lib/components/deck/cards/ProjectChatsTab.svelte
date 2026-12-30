<script lang="ts">
	/** What is going on in the project: its active chats, those that wait for the user first. */
	import { ListItem, EmptyDetail } from '$lib/components/layout/view';
	import type { StandingChat } from '$lib/components/layout/chat-standing.svelte';
	import { formatAgo } from '$lib/components/layout/session-card-data';
	import { visitSession } from '$lib/services/session-navigation';

	let { chats, now }: { chats: StandingChat[]; now: number } = $props();
</script>

{#if chats.length}
	<div class="page-rows" data-settings-list>
		{#each chats as chat (chat.session.id)}
			<ListItem id={chat.session.id} name={chat.session.title?.trim() || 'Untitled'} mark={chat.mark} summary={chat.line || undefined}
				meta={chat.at ? formatAgo(now - chat.at) : undefined} selected={false} onselect={() => visitSession(chat.session.id)} />
		{/each}
	</div>
{:else}
	<EmptyDetail title="No active chats" message="Chats you start in this project show here until you settle them." />
{/if}
