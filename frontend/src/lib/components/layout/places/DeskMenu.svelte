<script lang="ts">
	/**
	 * DeskMenu: the page menu's surface on the desktop (what it holds: PlacesNav,
	 * shared with the phone). The Ask bar itself opens upward and its foot becomes
	 * the field that finds a page. While the side panel is hidden there is no bar:
	 * the menu springs out under the button that stands for it.
	 */
	import { tick, untrack } from 'svelte';
	import type { ViewType } from '$lib/stores/layout.svelte';
	import { play, settled } from '$lib/motion/move';
	import PlacesNav from './PlacesNav.svelte';

	interface Props {
		/** The button it came out of; null: closed. */
		anchor: HTMLElement | null;
		isAdmin?: boolean;
		onClose: () => void;
		onOpen: (type: ViewType) => void;
		onCheckUpdates?: (() => void) | null;
	}
	let { anchor, isAdmin = false, onClose, onOpen, onCheckUpdates = null }: Props = $props();

	const MARGIN = 12;
	/** Wide enough for the longest page and its fact. */
	const LEAST = 320;
	const open = $derived(anchor !== null);
	/** Kept while the menu leaves, so it goes back where it came from. */
	let place = $state.raw<{ left: number; width: number; height: number; top?: number; bottom?: number; from: Keyframe; origin?: string } | null>(null);
	let menu = $state<HTMLDivElement>();
	let turn = 0;

	/** Past the edges, so the shadow shows. */
	const full: Keyframe = { opacity: 1, transform: 'none', clipPath: 'inset(-80px -80px -80px -80px round 26px)' };

	$effect(() => {
		const button = anchor;
		if (!button) return;
		untrack(() => {
			turn++;
			const at = button.getBoundingClientRect();
			const bar = button.closest('[data-ask-bar]')?.getBoundingClientRect();
			const width = Math.min(Math.max(bar?.width ?? 0, LEAST), window.innerWidth - 2 * MARGIN);
			const left = Math.max(MARGIN, Math.min(bar?.left ?? at.left, window.innerWidth - width - MARGIN));
			if (bar) {
				place = {
					left, width, height: bar.bottom - MARGIN, bottom: window.innerHeight - bar.bottom,
					from: { opacity: 1, transform: 'none', clipPath: `inset(calc(100% - ${bar.height}px) ${Math.max(0, width - bar.width)}px 0px 0px round 26px)` }
				};
			} else {
				const top = at.bottom + 10;
				place = { left, width, height: window.innerHeight - top - MARGIN, top, origin: `${at.left + at.width / 2 - left}px -30px`, from: { ...full, opacity: 0, transform: 'scale(.82)' } };
			}
			void tick().then(() => {
				if (place) play(menu, [place.from, full]);
				// A touch screen would answer the field with its keyboard, over the pages.
				const touch = window.matchMedia?.('(pointer: coarse)').matches;
				menu?.querySelector<HTMLElement>(touch ? '[data-places] .on' : 'input')?.focus({ preventScroll: true });
			});
		});
		return () => {
			const mine = ++turn;
			// The menu held the focus: it goes back to the button, unless a page took it.
			if (button.isConnected && (menu?.contains(document.activeElement) || document.activeElement === document.body)) button.focus({ preventScroll: true });
			void settled(place && play(menu, [full, place.from], { fill: 'both' })).then(() => { if (mine === turn) place = null; });
		};
	});

	function keydown(event: KeyboardEvent) {
		if (!open || (event.key !== 'Escape' && event.key !== 'Tab')) return;
		event.preventDefault();
		if (event.key === 'Escape') {
			event.stopPropagation();
			onClose();
			return;
		}
		const stops = [...(menu?.querySelectorAll<HTMLElement>('button, input') ?? [])];
		const at = stops.indexOf(document.activeElement as HTMLElement);
		stops[(at + (event.shiftKey ? -1 : 1) + stops.length) % stops.length]?.focus();
	}
</script>

<svelte:window onkeydowncapture={keydown} onresize={() => { if (open) onClose(); }} />

{#if open}
	<!-- svelte-ignore a11y_no_static_element_interactions, a11y_click_events_have_key_events -->
	<div class="catch" onclick={onClose}></div>
{/if}
{#if place}
	<div bind:this={menu} class="desk-menu" role="dialog" aria-label="Places" aria-modal="true" inert={!open} tabindex="-1"
		style:left={`${place.left}px`} style:width={`${place.width}px`} style:max-height={`${place.height}px`}
		style:top={place.top === undefined ? undefined : `${place.top}px`} style:bottom={place.bottom === undefined ? undefined : `${place.bottom}px`}
		style:transform-origin={place.origin}>
		<PlacesNav {open} {isAdmin} foot={place.bottom !== undefined} {onClose} onOpen={(type) => onOpen(type)} {onCheckUpdates} />
	</div>
{/if}

<style>
	.catch { position: fixed; inset: 0; z-index: 48; }
	.desk-menu {
		position: fixed;
		z-index: 49;
		display: flex;
		border-radius: 26px;
		background: var(--popover);
		color: var(--popover-foreground);
		box-shadow: var(--float-edge), var(--float-shadow);
		outline: none;
	}
</style>
