<script lang="ts">
	/**
	 * Switch: the app's one on/off control. `role="switch"` with
	 * `aria-checked`. Inside a SettingRow it is labelled by the row; elsewhere
	 * pass `label`. Disabled while Settings is read-only. An `onchange`
	 * that reports a failed save (see `settle`) flips it back. With `controlled`
	 * it never moves on its own: it asks, and shows what `checked` says.
	 */
	import { getSettingsAccess } from '$lib/settings/access.svelte';
	import { controlAria, getRowContext, settle, type ChangeResult } from './row-context';

	interface Props {
		checked: boolean;
		onchange?: (checked: boolean) => ChangeResult;
		size?: 'md' | 'sm';
		disabled?: boolean;
		/** Accessible name when not inside a SettingRow (or to override it). */
		label?: string;
		title?: string;
		controlled?: boolean;
	}

	let { checked = $bindable(false), onchange, size = 'md', disabled = false, label, title, controlled = false }: Props = $props();

	const access = getSettingsAccess();
	const row = getRowContext();
	const off = $derived(disabled || access.readOnly);

	function toggle() {
		if (off) return;
		if (controlled) {
			onchange?.(!checked);
			return;
		}
		const before = checked;
		checked = !before;
		settle(onchange?.(checked), () => (checked = before));
	}
</script>

<button
	type="button"
	role="switch"
	class="st-sw"
	class:sm={size === 'sm'}
	aria-checked={checked}
	disabled={off}
	{title}
	{...controlAria(row, label)}
	onclick={toggle}
><span class="ctl-switch"></span></button>

<style>
	/* The track, thumb and tick are styles/controls.css's `.ctl-switch`. */
	.st-sw {
		position: relative;
		display: inline-block;
		flex: none;
		padding: 0;
		border: 0;
		border-radius: 6px;
		background: none;
		cursor: pointer;
	}
	/* The track is small; a finger's target is not. */
	.st-sw::before {
		content: '';
		position: absolute;
		inset: -13px -6px;
	}
	.st-sw:focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; }
	.st-sw:disabled { opacity: 0.4; cursor: default; }
	.st-sw.sm .ctl-switch { --w: 28px; --h: 16px; }
	@media (max-width: 600px), (pointer: coarse) {
		.st-sw { margin-inline: 4px; }
		.st-sw::before { inset: -11px -4px; }
		.st-sw .ctl-switch, .st-sw.sm .ctl-switch { --w: 38px; --h: 22px; }
	}
</style>
