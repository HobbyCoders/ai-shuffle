<script lang="ts">
	/** Test double for $lib SessionTitleMenu: the title button and what its sheet can call back. */
	let { title, sessionId = null, variant = 'crumb', projectLabel = null, worker = null, describedBy, onLeave }: {
		title: string; sessionId?: string | null; variant?: string; projectLabel?: string | null;
		worker?: { label: string; onOpen: () => void } | null; describedBy?: string;
		onLeave?: () => void;
	} = $props();
</script>

<button type="button" aria-label="Chat actions" aria-describedby={describedBy} data-variant={variant} data-session-id={sessionId} data-title={title} data-project={projectLabel}></button>
<button type="button" onclick={() => worker?.onOpen()}>{worker?.label}</button>
<button type="button" onclick={() => onLeave?.()}>Stub settle</button>
