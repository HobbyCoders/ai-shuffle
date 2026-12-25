<script lang="ts">
	/**
	 * NumberField: a number with its unit between a minus and a plus. Typing
	 * commits on blur or Enter, clamped to [min, max]; an empty or invalid entry,
	 * or one `accept` rejects, reverts to the current value. The buttons change
	 * the value at once and report it once they rest, so a run of clicks is one
	 * save. They stay out of the tab order: the arrow keys do the same job.
	 */
	import { onDestroy } from 'svelte';
	import { getSettingsAccess } from '$lib/settings/access.svelte';
	import { controlAria, getRowContext } from './row-context';

	interface Props {
		value: number;
		onchange?: (value: number) => void;
		min?: number;
		max?: number;
		step?: number;
		unit?: string;
		disabled?: boolean;
		label?: string;
		/** Checked before clamping; returning false reverts the entry instead of saving it. */
		accept?: (value: number) => boolean;
		/** Off for a number nobody counts up to, like a port. */
		stepper?: boolean;
	}

	let { value = $bindable(0), onchange, min, max, step = 1, unit, disabled = false, label, accept, stepper = true }: Props = $props();

	const access = getSettingsAccess();
	const row = getRowContext();
	let draft = $state('');
	let editing = $state(false);
	const shown = $derived(editing ? draft : String(value));

	function commit() {
		editing = false;
		const n = Number(draft);
		if (draft.trim() === '' || !Number.isFinite(n)) return;
		if (accept && !accept(n)) return;
		let next = n;
		if (min !== undefined) next = Math.max(min, next);
		if (max !== undefined) next = Math.min(max, next);
		if (next === value) return;
		value = next;
		cancelReport();
		onchange?.(next);
	}

	const off = $derived(disabled || access.readOnly);
	const current = $derived(editing && draft.trim() !== '' && Number.isFinite(Number(draft)) ? Number(draft) : value);
	let input = $state<HTMLInputElement | null>(null);
	let report: ReturnType<typeof setTimeout> | undefined;
	function cancelReport() {
		clearTimeout(report);
		report = undefined;
	}
	function flush() {
		if (report === undefined) return;
		cancelReport();
		onchange?.(value);
	}
	onDestroy(flush);

	function stepBy(direction: 1 | -1) {
		if (off) return;
		// 0.1 + 0.2: keep the decimals the step itself has.
		const places = Math.max(...[step, current].map((n) => String(n).split('.')[1]?.length ?? 0));
		const next = Number(Math.min(max ?? Infinity, Math.max(min ?? -Infinity, current + direction * step)).toFixed(places));
		editing = false;
		if (next === value || (accept && !accept(next))) return;
		value = next;
		cancelReport();
		report = setTimeout(flush, 400);
		if (typeof input?.animate === 'function' && !matchMedia('(prefers-reduced-motion: reduce)').matches) {
			input.animate([{ transform: `translateY(${direction * 45}%)`, opacity: 0.2 }, { transform: 'none', opacity: 1 }], { duration: 170, easing: 'cubic-bezier(0.3, 1.32, 0.5, 1)' });
		}
	}
</script>

{#snippet stepButton(direction: 1 | -1)}
	<button type="button" class="step" tabindex="-1" aria-hidden="true"
		disabled={off || (direction < 0 ? min !== undefined && current <= min : max !== undefined && current >= max)}
		onclick={(event) => { event.preventDefault(); stepBy(direction); }}
	><i class="bar"></i>{#if direction > 0}<i class="bar up"></i>{/if}</button>
{/snippet}

<label class="st-num" class:stepper>
	{#if stepper}{@render stepButton(-1)}{/if}
	<input
		bind:this={input}
		type="number"
		{min}
		{max}
		{step}
		value={shown}
		disabled={off}
		{...controlAria(row, label)}
		oninput={(e) => {
			editing = true;
			draft = e.currentTarget.value;
		}}
		onblur={commit}
		onkeydown={(e) => {
			if (e.key === 'Enter') {
				e.preventDefault();
				commit();
			} else if (e.key === 'Escape' && editing) {
				e.stopPropagation();
				editing = false;
			}
		}}
	/>
	{#if unit}<span>{unit}</span>{/if}
	{#if stepper}{@render stepButton(1)}{/if}
</label>

<style>
	.st-num {
		display: inline-flex;
		align-items: center;
		height: 32px;
		border: 1px solid var(--st-input);
		background: var(--st-field);
		border-radius: 7px;
		overflow: hidden;
	}
	.st-num input {
		width: 56px;
		border: 0;
		background: none;
		text-align: right;
		padding: 0 4px 0 8px;
		font-variant-numeric: tabular-nums;
		font-size: 13px;
		color: var(--st-fg);
		-moz-appearance: textfield;
		appearance: textfield;
	}
	.st-num input::-webkit-inner-spin-button,
	.st-num input::-webkit-outer-spin-button {
		-webkit-appearance: none;
	}
	.st-num input:focus {
		outline: none;
	}
	.st-num input:disabled {
		opacity: 0.55;
	}
	.st-num > span {
		font-size: 12.5px;
		color: var(--st-mfg);
		padding-right: 10px;
		white-space: nowrap;
	}
	.st-num:not(:has(span), .stepper) input {
		padding-right: 8px;
	}
	/* The stepper is the control kit's track with two raised ends. */
	.st-num.stepper { padding: 2px; border: 0; background: var(--ctl-track); box-shadow: inset 0 0 0 1px var(--ctl-edge-soft); }
	.st-num.stepper input { width: 52px; padding: 0 4px; text-align: center; }
	.st-num.stepper:has(span) input { text-align: right; padding-right: 3px; }
	.st-num.stepper span { min-width: 20px; padding-right: 6px; }
	.step {
		position: relative;
		flex: none;
		width: 26px;
		height: 100%;
		padding: 0;
		border: 0;
		border-radius: 5px;
		background: var(--segment-selected);
		box-shadow: 0 0 0 0.5px var(--border-strong), 0 1px 2px var(--switch-thumb-edge);
		color: var(--st-mfg);
		transition: transform var(--ctl-dur) var(--ease-snap), color 120ms ease, opacity 120ms ease;
	}
	.step:hover:not(:disabled) { color: var(--st-fg); }
	.step:active:not(:disabled) { transform: scale(0.92); }
	.step:disabled { opacity: 0.45; }
	.bar { position: absolute; top: calc(50% - 1px); left: calc(50% - 5px); width: 10px; height: 2px; border-radius: 1px; background: currentColor; }
	.bar.up { transform: rotate(90deg); }
	@media (max-width: 600px), (pointer: coarse) {
		.st-num.stepper { height: 40px; }
		.step { width: 40px; }
	}
	.st-num:has(input:focus) {
		border-color: var(--st-field-focus);
		box-shadow: 0 0 0 3px var(--st-primary-soft);
	}
</style>
