<script lang="ts">
	/**
	 * Files a run attached to an agent post (#2261), one chip each: name and
	 * size, downloading the bytes from the artifact store (any worker serves
	 * them, fetching from the one that holds them). Never a preview: the file
	 * came from a run that read untrusted mail or pages, so its content is not
	 * rendered here, and its name is shown as text only.
	 */
	import { Download } from 'lucide-svelte';
	import type { AgentPostFile } from '$lib/utils/agent-post';
	import { formatBytes } from '$lib/utils/format-bytes';

	interface Props {
		files: AgentPostFile[];
	}

	let { files }: Props = $props();
</script>

<ul class="post-files" aria-label="Files">
	{#each files as file (file.hash)}
		<li>
			<a
				class="chip"
				href={file.href}
				download={file.name}
				target="_blank"
				rel="noopener noreferrer"
				title={file.name}
				data-agent-file={file.hash}
			>
				<Download size={13} strokeWidth={1.9} aria-hidden="true" />
				<span class="name">{file.name}</span>
				{#if file.size !== null}
					<span class="size">{formatBytes(file.size)}</span>
				{/if}
			</a>
		</li>
	{/each}
</ul>

<style>
	.post-files {
		display: flex;
		flex-wrap: wrap;
		gap: 6px;
		margin: 8px 0 0;
		padding: 0;
		list-style: none;
		min-width: 0;
	}
	.post-files li { min-width: 0; max-width: 100%; }
	.chip {
		display: inline-flex;
		align-items: center;
		gap: 6px;
		max-width: 100%;
		min-height: 30px;
		padding: 0 10px 0 8px;
		border-radius: var(--radius-control);
		border: 1px solid var(--border);
		color: var(--foreground);
		font-size: 12px;
		text-decoration: none;
		transition: background-color 160ms ease-out, border-color 160ms ease-out;
	}
	.chip:hover { background: var(--muted); border-color: var(--muted-foreground); }
	.chip:focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; }
	.chip :global(svg) { flex: none; color: var(--muted-foreground); }
	.name {
		min-width: 0;
		overflow: hidden;
		text-overflow: ellipsis;
		white-space: nowrap;
	}
	.size { flex: none; color: var(--subtle-foreground); font-variant-numeric: tabular-nums; }
</style>
