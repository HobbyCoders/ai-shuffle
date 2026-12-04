<script lang="ts">
	import '$lib/components/ui/surfaces.css';
	import Checkbox from './Checkbox.svelte';
	/**
	 * ConfirmDialog — a lightweight confirm/cancel dialog.
	 *
	 * Replaces ad-hoc inline confirmations and native `confirm()` (which blocks
	 * the page and is poor UX). Enter confirms, Escape / backdrop cancels.
	 *
	 * Usage:
	 *   <ConfirmDialog
	 *     open={!!pending}
	 *     title="Delete file"
	 *     message={`Delete "${pending?.name}"?`}
	 *     confirmLabel="Delete"
	 *     danger
	 *     onConfirm={doDelete}
	 *     onCancel={() => (pending = null)} />
	 */
	import type { Snippet } from 'svelte';
	import { focusTrap } from './focus-trap';

	interface Props {
		open: boolean;
		title?: string;
		message: string;
		confirmLabel?: string;
		cancelLabel?: string;
		/** Style the confirm action as destructive. */
		danger?: boolean;
		/** The confirmed action is in flight: both actions, Enter, Escape and the
		 *  backdrop do nothing, and the confirm action reads `busyLabel`. The
		 *  buttons stay focusable (aria-disabled) so focus stays in the dialog. */
		busy?: boolean;
		busyLabel?: string;
		/** A failure to show above the actions (announced as an alert). */
		error?: string | null;
		/** Extra body content under the message, such as a preview. */
		children?: Snippet;
		/** Optional opt-in checkbox rendered between the message and the actions.
		 *  When set, a checkbox with this label appears; its state is exposed via
		 *  the bindable `checkboxChecked` prop so the caller can branch on confirm.
		 *  Omitted (undefined) → no checkbox, exactly as before. */
		checkboxLabel?: string;
		/** Two-way bound checked state for the optional opt-in checkbox. */
		checkboxChecked?: boolean;
		onConfirm: () => void;
		onCancel: () => void;
	}

	let {
		open,
		title = 'Confirm',
		message,
		confirmLabel = 'Confirm',
		cancelLabel = 'Cancel',
		danger = false,
		busy = false,
		busyLabel = undefined,
		error = null,
		children = undefined,
		checkboxLabel = undefined,
		checkboxChecked = $bindable(false),
		onConfirm,
		onCancel
	}: Props = $props();

	// Several dialogs can be in the page at once: each labels itself.
	const uid = $props.id();
	const titleId = `confirm-title-${uid}`;

	function confirm() {
		if (!busy) onConfirm();
	}

	function cancel() {
		if (!busy) onCancel();
	}

	/**
	 * Portal the overlay to document.body so its `position: fixed` box resolves
	 * against the viewport — NOT against an ancestor. A `backdrop-filter` (or
	 * `transform`/`filter`/`perspective`) on any ancestor makes that ancestor the
	 * containing block for fixed descendants, which would squeeze/clip this dialog
	 * inside that box (e.g. the chat input dock's `backdrop-filter: blur(20px)`).
	 * Reparenting to <body> escapes every such ancestor. Component-scoped style
	 * classes live on the elements themselves, so they travel intact.
	 * (Same idiom as MediaLightbox.)
	 */
	function portal(node: HTMLElement) {
		document.body.appendChild(node);
		return {
			destroy() {
				node.remove();
			}
		};
	}

	function onWindowKeydown(e: KeyboardEvent) {
		if (!open) return;
		if (e.key === 'Escape') {
			e.preventDefault();
			e.stopPropagation();
			cancel();
		} else if (e.key === 'Enter') {
			// Enter on a focused button or link is that control's own activation
			// (e.g. Cancel), not a confirm.
			const target = e.target instanceof Element ? e.target : null;
			if (target?.closest('button, a[href]')) return;
			e.stopPropagation();
			confirm();
		}
	}
</script>

<svelte:window onkeydown={onWindowKeydown} />

{#if open}
	<div
		use:portal
		use:focusTrap={{ initial: '[data-confirm-action]' }}
		class="ui-overlay ui-surface"
		role="dialog"
		aria-modal="true"
		aria-labelledby={titleId}
		aria-busy={busy}
		tabindex="-1"
	>
		<button
			class="ui-scrim"
			onclick={cancel}
			tabindex="-1"
			aria-label={cancelLabel}
		></button>

		<div
			class="ui-dialog"
		>
			<header class="ui-dialog-header"><h2 id={titleId} class="ui-dialog-title">{title}</h2></header>
			<div class="ui-dialog-body"><p class="mt-2 text-sm text-muted-foreground whitespace-pre-line">{message}</p>

			{@render children?.()}

			{#if checkboxLabel}
<Checkbox bind:checked={checkboxChecked}>{checkboxLabel}</Checkbox>
			{/if}

			{#if error}
				<p class="mt-3 rounded-sm border border-destructive/30 bg-destructive/10 px-3 py-2 text-sm text-destructive" role="alert">{error}</p>
			{/if}

			</div>
			<div class="ui-dialog-footer">
				<button
					onclick={cancel}
					class="ui-button"
					aria-disabled={busy || undefined}
				>
					{cancelLabel}
				</button>
				<button
					onclick={confirm}
					data-confirm-action
					class="ui-button {danger ? 'danger' : 'primary'}"
					aria-disabled={busy || undefined}
				>
					{busy && busyLabel ? busyLabel : confirmLabel}
				</button>
			</div>
		</div>
	</div>
{/if}
