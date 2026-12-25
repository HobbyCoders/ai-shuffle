<script lang="ts">
	/**
	 * RangeField: a slider with its value written inside the bar ("1.00x").
	 * Labelled by the SettingRow it sits in, or by `label`.
	 */
	import { getSettingsAccess } from '$lib/settings/access.svelte';
	import Slider from '$lib/components/ui/Slider.svelte';
	import { controlAria, getRowContext } from './row-context';

	interface Props {
		value: number;
		min: number;
		max: number;
		step?: number;
		/** Text written in the bar; defaults to the number. */
		format?: (value: number) => string;
		/** What a screen reader says for the value, e.g. "250% (boosted)"; defaults to the shown text. */
		valueText?: (value: number) => string;
		oninput?: (value: number) => void;
		label?: string;
	}

	let { value, min, max, step = 1, format = String, valueText, oninput, label }: Props = $props();

	const access = getSettingsAccess();
	const row = getRowContext();
</script>

<span class="st-range">
	<Slider
		{min}
		{max}
		{step}
		{value}
		text={format(value)}
		disabled={access.readOnly}
		{...controlAria(row, label)}
		aria-valuetext={valueText?.(value) ?? format(value)}
		oninput={(next) => oninput?.(next)}
	/>
</span>

<style>
	.st-range { --slider-height: 24px; display: inline-block; width: 180px; max-width: 100%; }
	@media (max-width: 600px), (pointer: coarse) {
		.st-range { --slider-height: 34px; width: 200px; }
	}
</style>
