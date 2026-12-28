<script lang="ts">
	/**
	 * ColdSendCard: what a send into a large, idle chat costs, asked before it
	 * goes out (cold-send.ts). One line says why, and the two ways on are the
	 * buttons themselves, each with its price; the cheaper one is filled. How the
	 * prices were worked out is behind the line under them.
	 */
	import { ChevronDown, X } from 'lucide-svelte';
	import type { ColdSendNotice } from './cold-send';

	interface Props {
		notice: ColdSendNotice;
		/** Compact first was picked and the server has not answered yet. */
		compacting?: boolean;
		onCompact: () => void;
		onSend: () => void;
		onDismiss: () => void;
	}
	let { notice, compacting = false, onCompact, onSend, onDismiss }: Props = $props();
	const uid = $props.id();
	let showEstimate = $state(false);
</script>

<section class="cold-send" aria-labelledby={`${uid}-title`}>
	{#if compacting}
		<p class="title busy" id={`${uid}-title`} role="status">Starting to compact. Your message goes next.</p>
	{:else}
		<div class="head">
			<div role="status">
				<h2 class="title" id={`${uid}-title`}>Compact before sending?</h2>
				<p>{notice.why}</p>
			</div>
			<button type="button" class="close" aria-label="Dismiss" title="Dismiss" onclick={onDismiss}><X size={16} strokeWidth={1.75} aria-hidden="true" /></button>
		</div>
		<div class="ways">
			{#each [{ label: 'Compact first', way: notice.compact, best: notice.cheaper === 'compact', go: onCompact }, { label: 'Send anyway', way: notice.send, best: notice.cheaper === 'send', go: onSend }] as { label, way, best, go } (label)}
				<button type="button" class="way" class:best onclick={go}>
					<span class="top"><b>{label}</b>{#if way.price}<span class="price">~{way.price}</span>{/if}</span>
					<span class="sub">{way.note}</span>
				</button>
			{/each}
		</div>
		{#if notice.cheaper}
			<button type="button" class="how" aria-expanded={showEstimate} aria-controls={`${uid}-how`} onclick={() => (showEstimate = !showEstimate)}
				>Estimates at API prices<ChevronDown size={14} strokeWidth={1.75} aria-hidden="true" /></button>
			<p class="estimate" id={`${uid}-how`} hidden={!showEstimate}>{notice.estimate}</p>
		{:else}
			<p class="estimate">{notice.estimate}</p>
		{/if}
	{/if}
</section>

<style>
	.cold-send {
		--surface: var(--composer-surface, var(--card));
		margin-bottom: 8px;
		padding: 14px;
		border-radius: var(--composer-radius, 24px);
		background: var(--surface);
		color: var(--foreground);
		font-size: 14px;
		line-height: 20px;
		animation: rise var(--dur-quick) var(--spring-quick);
	}
	@keyframes rise { from { opacity: 0; transform: translateY(12px); } }
	p, h2 { margin: 0; }
	.head { display: flex; align-items: flex-start; gap: 12px; padding-left: 4px; }
	.head > div { flex: 1; min-width: 0; }
	.head p { color: var(--muted-foreground); text-wrap: pretty; }
	.title { font-size: 15px; font-weight: 620; line-height: 22px; }
	.busy { padding: 2px 4px; }
	button { border: 0; background: none; color: inherit; font: inherit; text-align: left; cursor: pointer; -webkit-tap-highlight-color: transparent; }
	button:focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; }
	.close { position: relative; display: grid; flex: none; place-items: center; width: 30px; height: 30px; margin: -3px -3px 0 0; padding: 0; border-radius: 50%; color: var(--muted-foreground); }
	/* A finger's 44px. */
	.close::after { content: ''; position: absolute; inset: -7px; }

	.ways { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; margin-top: 12px; }
	.way { display: flex; flex-direction: column; gap: 1px; min-height: 58px; padding: 9px 14px; border-radius: calc(var(--composer-radius, 24px) - 8px); background: color-mix(in oklab, var(--foreground) 8%, var(--surface)); }
	.top { display: flex; flex-wrap: wrap; align-items: baseline; justify-content: space-between; gap: 0 10px; }
	.top b { font-size: 15px; font-weight: 600; }
	.price { font-weight: 600; font-variant-numeric: tabular-nums; }
	.sub { font-size: 13px; line-height: 18px; color: var(--muted-foreground); }
	.best { background: var(--foreground); color: var(--background); }
	.best .sub { color: color-mix(in oklab, var(--background) 72%, var(--foreground)); }
	.way:active { opacity: 0.8; }

	.how { display: inline-flex; align-items: center; gap: 4px; min-height: 32px; margin: 6px 0 -6px; padding: 0 4px; border-radius: 8px; font-size: 13px; color: var(--muted-foreground); }
	.how :global(svg) { transition: transform var(--dur-quick) ease; }
	.how[aria-expanded='true'] :global(svg) { transform: rotate(180deg); }
	.estimate { margin: 8px 0 0; padding: 0 4px; font-size: 13px; line-height: 19px; color: var(--muted-foreground); text-wrap: pretty; }
	.estimate[hidden] { display: none; }

	@media (hover: hover) {
		.close:hover, .how:hover { color: var(--foreground); }
		.close:hover { background: color-mix(in oklab, var(--foreground) 8%, transparent); }
		.way:hover { background: color-mix(in oklab, var(--foreground) 14%, var(--surface)); }
		.best:hover { background: color-mix(in oklab, var(--foreground) 88%, var(--background)); }
	}
	@media (prefers-reduced-motion: reduce) {
		.cold-send { animation: none; }
		.how :global(svg) { transition: none; }
	}
</style>
