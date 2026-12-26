<script lang="ts">
	import '$lib/components/ui/surfaces.css';
	/**
	 * UniversalModal - A modal dialog with:
	 * - Header with icon and title
	 * - Fullscreen on mobile (like sessions panel)
	 * - Footer with cancel/save actions
	 */
	import type { Snippet } from 'svelte';
	import { focusTrap } from '$lib/components/ui/focus-trap';
	import { closeOnPhoneBack } from '$lib/navigation/close-on-back.svelte';

	interface Props {
		open: boolean;
		title: string;
		icon?: string; // SVG path for the header icon
		onClose: () => void;
		onSave?: () => void;
		saveLabel?: string;
		cancelLabel?: string;
		saveDisabled?: boolean;
		saving?: boolean;
		showFooter?: boolean;
		size?: 'sm' | 'md' | 'lg' | 'xl' | 'full';
		children?: Snippet;
	}

	let {
		open,
		title,
		icon,
		onClose,
		onSave,
		saveLabel = 'Save',
		cancelLabel = 'Cancel',
		saveDisabled = false,
		saving = false,
		showFooter = true,
		size = 'lg',
		children
	}: Props = $props();

	closeOnPhoneBack('dialog', () => open, () => onClose());

	// Handle escape key
	function handleKeydown(e: KeyboardEvent) {
		if (e.key === 'Escape' && open) {
			e.preventDefault();
			onClose();
		}
	}

</script>

<svelte:window onkeydown={handleKeydown} />
{#if open}
 <div class="ui-overlay ui-surface" role="dialog" aria-modal="true" aria-labelledby="modal-title" tabindex="-1" use:focusTrap>
  <button class="ui-scrim" onclick={onClose} tabindex="-1" aria-label="Close modal"></button>
  <div class="ui-dialog" style:--ui-dialog-width={size === 'sm' ? '448px' : size === 'md' ? '520px' : size === 'lg' ? '672px' : size === 'xl' ? '896px' : '1152px'}>
   <header class="ui-dialog-header">
    <div class="modal-heading">
     {#if icon}<svg class="heading-icon" aria-hidden="true" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="1.75" d={icon} /></svg>{/if}
     <h2 id="modal-title" class="ui-dialog-title">{title}</h2>
    </div>
    <button onclick={onClose} class="ui-button ghost icon" aria-label="Close"><svg width="16" height="16" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="1.75" d="M6 18L18 6M6 6l12 12" /></svg></button>
   </header>
   <div class="ui-dialog-body">{@render children?.()}</div>
   {#if showFooter}
    <footer class="ui-dialog-footer">
     <button onclick={onClose} class="ui-button">{cancelLabel}</button>
     {#if onSave}<button onclick={onSave} disabled={saveDisabled || saving} aria-busy={saving} class="ui-button primary">
      {#if saving}<svg class="animate-spin" width="16" height="16" fill="none" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9" stroke="currentColor" stroke-width="2" stroke-dasharray="40 20" /></svg>{/if}{saveLabel}
     </button>{/if}
    </footer>
   {/if}
  </div>
 </div>
{/if}
<style>
 .modal-heading { display: flex; align-items: center; gap: 8px; min-width: 0; }
 .heading-icon { width: 18px; height: 18px; flex: none; color: var(--muted-foreground); }
</style>
