<script lang="ts">
	/** Test double for $lib SessionTitleMenu: the title button and what its sheet can call back. */
	let { title, sessionId = null, variant = 'crumb', projectLabel = null, worker = null, describedBy, onLeave, onReturn }: {
		title: string; sessionId?: string | null; variant?: string; projectLabel?: string | null;
		worker?: { label: string; onOpen: () => void } | null; describedBy?: string;
		onLeave?: () => void; onReturn?: (sessionId: string) => void;
	} = $props();
	const id = $derived(sessionId ?? '');
</script>

<button type="button" aria-label="Chat actions" aria-describedby={describedBy} data-variant={variant} data-session-id={sessionId} data-title={title} data-project={projectLabel}></button>
<button type="button" onclick={() => worker?.onOpen()}>{worker?.label}</button>
<button type="button" onclick={() => { const back = onReturn; const chat = id; onLeave?.(); setTimeout(() => back?.(chat)); }}>Stub settle and undo</button>
