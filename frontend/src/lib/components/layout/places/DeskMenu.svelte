<script lang="ts">
	/**
	 * DeskMenu: the page menu on the desktop, the phone's places on a surface that
	 * springs out of the menu button. Above the button when it sits low in the
	 * window (the Ask bar), under it when it sits high (the hidden panel's control).
	 */
	import { tick, untrack } from 'svelte';
	import { RefreshCw } from 'lucide-svelte';
	import type { ViewType } from '$lib/stores/layout.svelte';
	import { play, settled } from '$lib/motion/move';
	import { workerDisplayName } from '$lib/components/ui/worker-name';
	import { refreshWorkerPresence, workerInstalls } from '$lib/stores/worker-presence';
	import PlacesNav from './PlacesNav.svelte';
	import WorkerName from './WorkerName.svelte';

	interface Props {
		/** The button it came out of; null: closed. */
		anchor: HTMLElement | null;
		isAdmin?: boolean;
		onClose: () => void;
		onOpen: (type: ViewType) => void;
		/** Where the workers are kept. */
		onWorkers: () => void;
		onCheckUpdates?: (() => void) | null;
	}
	let { anchor, isAdmin = false, onClose, onOpen, onWorkers, onCheckUpdates = null }: Props = $props();

	const MARGIN = 12;
	const open = $derived(anchor !== null);
	/** Kept while the menu leaves, so it goes back where it came from. */
	let place = $state<{ left: number; width: number; top?: number; bottom?: number; origin: string } | null>(null);
	let menu = $state<HTMLDivElement>();
	let turn = 0;

	const self = $derived($workerInstalls?.find((i) => i.is_self) ?? null);
	const name = $derived(self ? workerDisplayName(self.device_name, 'This worker') : null);

	const small = { opacity: 0, transform: 'scale(.82)' }, full = { opacity: 1, transform: 'none' };

	$effect(() => {
		const from = anchor;
		if (!from) return;
		untrack(() => {
			turn++;
			const at = from.getBoundingClientRect();
			const bar = (from.closest('[data-ask-bar]') ?? from).getBoundingClientRect();
			const width = Math.min(Math.max(bar.width, 340), window.innerWidth - 2 * MARGIN);
			const left = Math.max(MARGIN, Math.min(bar.left, window.innerWidth - width - MARGIN));
			const x = at.left + at.width / 2 - left;
			const above = at.top > window.innerHeight / 2;
			place = above
				? { left, width, bottom: window.innerHeight - bar.top + 8, origin: `${x}px calc(100% + 30px)` }
				: { left, width, top: at.bottom + 10, origin: `${x}px -30px` };
			if (isAdmin) void refreshWorkerPresence().catch(() => {});
			void tick().then(() => {
				play(menu, [small, full]);
				menu?.querySelector<HTMLElement>('[data-places] button')?.focus({ preventScroll: true });
			});
		});
		return () => {
			const mine = ++turn;
			// The menu held the focus: it goes back to the button, unless a page took it.
			if (from.isConnected && (menu?.contains(document.activeElement) || document.activeElement === document.body)) from.focus({ preventScroll: true });
			void settled(play(menu, [full, small])).then(() => { if (mine === turn) place = null; });
		};
	});

	function keydown(event: KeyboardEvent) {
		if (!open) return;
		if (event.key === 'Escape') {
			event.preventDefault();
			event.stopPropagation();
			onClose();
			return;
		}
		const step = event.key === 'ArrowDown' ? 1 : event.key === 'ArrowUp' ? -1 : 0;
		if (!step && event.key !== 'Tab') return;
		const stops = [...(menu?.querySelectorAll<HTMLElement>('button') ?? [])];
		if (!stops.length) return;
		event.preventDefault();
		const at = stops.indexOf(document.activeElement as HTMLElement);
		const by = step || (event.shiftKey ? -1 : 1);
		stops[(at + by + stops.length) % stops.length].focus();
	}
	const leaveFor = (go: () => void) => () => { onClose(); go(); };
</script>

<svelte:window onkeydowncapture={keydown} onresize={() => { if (open) onClose(); }} />

{#if open}
	<!-- svelte-ignore a11y_no_static_element_interactions, a11y_click_events_have_key_events -->
	<div class="catch" onclick={onClose}></div>
{/if}
{#if place}
	<div bind:this={menu} class="desk-menu" role="dialog" aria-label="Places" aria-modal="true" inert={!open} tabindex="-1"
		style:left={`${place.left}px`} style:width={`${place.width}px`}
		style:top={place.top === undefined ? undefined : `${place.top}px`} style:bottom={place.bottom === undefined ? undefined : `${place.bottom}px`}
		style:transform-origin={place.origin}>
		{#if isAdmin && name}
			<div class="worker"><WorkerName worker={{ name, trouble: null, label: name, onOpen: leaveFor(onWorkers) }} action="Open Workers" slideTo /></div>
		{/if}
		<PlacesNav {open} {isAdmin} {onClose} onOpen={(type) => onOpen(type)} />
		{#if onCheckUpdates}
			<button type="button" class="updates" data-slide-to="updates" onclick={leaveFor(onCheckUpdates)}><RefreshCw size={14} strokeWidth={1.8} aria-hidden="true" />Check for updates</button>
		{/if}
	</div>
{/if}

<style>
	.catch { position: fixed; inset: 0; z-index: 48; }
	.desk-menu {
		position: fixed;
		z-index: 49;
		box-sizing: border-box;
		max-height: calc(100dvh - 96px);
		padding: 8px 24px 14px;
		overflow-y: auto;
		border-radius: var(--float-radius);
		background: var(--popover);
		color: var(--popover-foreground);
		box-shadow: var(--float-edge), var(--float-shadow);
		outline: none;
	}
	.worker { display: flex; justify-content: center; margin-bottom: 4px; }
	.updates {
		display: flex;
		align-items: center;
		gap: 8px;
		width: 100%;
		height: 36px;
		margin-top: 6px;
		padding: 0;
		border: 0;
		background: none;
		color: var(--muted-foreground);
		font: inherit;
		font-size: var(--fs-small);
		cursor: pointer;
	}
	.updates:hover, .updates:global([data-under]) { color: var(--foreground); }
	.updates:focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; border-radius: 8px; }
	/* The mouse says where it is; a finger does so by sliding (PlacesNav). */
	.desk-menu :global(.rest button:hover) { color: var(--foreground); }
	.desk-menu :global(.main button:hover) { color: color-mix(in oklab, var(--foreground) 72%, var(--popover)); }
</style>
