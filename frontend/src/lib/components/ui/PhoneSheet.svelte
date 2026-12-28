<script lang="ts">
	/**
	 * PhoneSheet — the phone app's one bottom sheet.
	 *
	 * One rounded panel floating at the bottom: a grab handle, one title with a
	 * 44px Close, and a PhoneMenu under it (phone-sheet.css). Pull or flick it down
	 * by its handle (the line the title is on), tap the dimmed page, press Escape
	 * or Android Back to close it; Escape and Back close an open "More" inside it
	 * first (sheet-layers.ts). A swipe up over it opens More, one down over its
	 * content closes More again and never the sheet.
	 *
	 * It is as tall as its content, up to 82% of the screen, and springs to its
	 * new height when a tap changes what it shows; `tall` fills the
	 * screen under the app bar instead, for a sheet with a list to search. It is
	 * portaled to <body>, so a transformed ancestor (the drawer) never clips it.
	 *
	 * Shared components render it only while `platform.isMobile`.
	 */
	import { onDestroy, untrack, type Snippet } from 'svelte';
	import { ChevronLeft, X } from 'lucide-svelte';
	import { obscuresTranscript } from '$lib/components/chat/transcript-reading-area';
	import { overlayEntry } from '$lib/navigation/app-history.svelte';
	import { focusTrap } from './focus-trap';
	import { portal } from './portal';
	import { shieldTaps } from './tap-shield';
	import { growsWithContent, provideSheetLayers, swipesForMore } from './sheet-layers';
	import { reducedMotion } from '$lib/motion/spring';
	import { canStartSheetDrag, moveSheetDrag, sheetDragDismisses, startSheetDrag, type SheetDrag } from './sheet-drag';
	import './phone-sheet.css';

	interface Props {
		open: boolean;
		title: string;
		/** Accessible name, when the title on screen is not enough ("Chat actions" for a chat's name). */
		label?: string;
		/** Quiet, after the title on its line: which chat, branch or project it acts on. */
		subtitle?: string;
		/** In the title's place, for a sheet that needs none: something to use, or null for no line at all. */
		heading?: Snippet | null;
		/** Grows out of the bar at the thumb (ThumbBar) and goes back into it. */
		fromBar?: boolean;
		/** False: the content has its own way out where the thumb is. */
		closeButton?: boolean;
		/** Names this sheet's history entry. Two sheets that can be open together need different ones. */
		marker: string;
		role?: 'dialog' | 'menu';
		tall?: boolean;
		/** Selector of the control that takes focus first; the sheet itself otherwise. */
		initialFocus?: string;
		/** Shows a Back button: the sheet is on a page opened from its own list. */
		onBack?: () => void;
		onClose: () => void;
		children: Snippet;
	}

	let { open, title, label = title, subtitle, heading, fromBar = false, closeButton = true, marker, role = 'dialog', tall = false, initialFocus, onBack, onClose, children }: Props = $props();

	const LEAVE_MS = 220;
	let rendered = $state(false);
	let leaving = $state(false);
	let leaveTimer: ReturnType<typeof setTimeout> | undefined;
	let sheetRef = $state<HTMLElement | null>(null);

	/** What is open inside the sheet ("More"), closed before the sheet. */
	const layers = provideSheetLayers();

	// Android Back closes the sheet; with something open inside it, or on one of
	// its pages, that goes back first and the sheet stands on a new entry.
	const entry = untrack(() =>
		overlayEntry(marker, () => {
			if (!open) return;
			if (stepBack()) entry.opened();
			else onClose();
		})
	);

	function stepBack(): boolean {
		if (layers.closeTop()) return true;
		if (!onBack) return false;
		onBack();
		return true;
	}

	$effect(() => {
		const isOpen = open;
		untrack(() => {
			clearTimeout(leaveTimer);
			if (isOpen) {
				rendered = true;
				leaving = false;
				entry.opened();
				return;
			}
			if (!rendered) return;
			shieldTaps();
			entry.dismissed();
			if (reducedMotion()) rendered = false;
			else {
				leaving = true;
				leaveTimer = setTimeout(() => {
					rendered = false;
					leaving = false;
				}, LEAVE_MS);
			}
		});
	});
	onDestroy(() => {
		clearTimeout(leaveTimer);
		if (open) {
			shieldTaps();
			entry.dismissed();
		}
		entry.release();
	});

	/** Escape goes back a page, or closes. A dialog opened over the sheet keeps its own. */
	function onWindowKeydown(event: KeyboardEvent) {
		if (!open || event.key !== 'Escape' || event.defaultPrevented) return;
		const dialog = document.activeElement?.closest('[aria-modal="true"]');
		if (dialog && dialog !== sheetRef) return;
		event.preventDefault();
		if (!stepBack()) onClose();
	}

	// ── Pull the handle down to close (swipesForMore has the content) ─────
	let drag: SheetDrag | null = null;
	let dragY = $state(0);
	let dragging = $state(false);

	/** Touch listeners by hand: the move must be able to cancel the scroll. */
	function pullToClose(node: HTMLElement) {
		const point = (event: TouchEvent) => {
			const touch = event.touches[0] ?? event.changedTouches[0];
			return { x: touch.clientX, y: touch.clientY, time: event.timeStamp };
		};
		const start = (event: TouchEvent) => {
			if (event.touches.length !== 1) return end(event, true);
			const byHandle = !!(event.target as Element | null)?.closest?.('.phone-sheet-head');
			drag = byHandle ? startSheetDrag(point(event), canStartSheetDrag(event.target, node)) : null;
		};
		const move = (event: TouchEvent) => {
			if (!drag || moveSheetDrag(drag, point(event)) !== 'drag') return;
			if (event.cancelable) event.preventDefault();
			dragging = true;
			dragY = drag.offset;
		};
		const end = (event: TouchEvent, cancelled = event.type === 'touchcancel') => {
			const ended = drag;
			drag = null;
			if (!dragging || !ended) return;
			dragging = false;
			if (!cancelled && sheetDragDismisses(ended, event.timeStamp)) onClose();
			else dragY = 0;
		};
		const finish = (event: TouchEvent) => end(event);
		node.addEventListener('touchstart', start, { passive: true });
		node.addEventListener('touchmove', move, { passive: false });
		node.addEventListener('touchend', finish);
		node.addEventListener('touchcancel', finish);
		dragY = 0;
		return {
			destroy() {
				node.removeEventListener('touchstart', start);
				node.removeEventListener('touchmove', move);
				node.removeEventListener('touchend', finish);
				node.removeEventListener('touchcancel', finish);
			}
		};
	}

	/** Focus goes back to the opener unless the reader already moved it elsewhere. */
	const holdsFocus = () => {
		const active = document.activeElement;
		return !active || active === document.body || !!sheetRef?.contains(active);
	};
</script>

<svelte:window onkeydown={onWindowKeydown} />

{#if rendered}
	<div class="phone-sheet-layer" use:portal data-no-drawer-swipe data-composer-owned-overlay="true">
		<!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_static_element_interactions -->
		<div class="phone-sheet-scrim" class:leaving onclick={onClose}></div>
		<div
			bind:this={sheetRef}
			class="phone-sheet"
			class:tall
			class:dragging
			class:leaving
			class:from-bar={fromBar}
			{role}
			aria-modal={role === 'dialog' ? 'true' : undefined}
			aria-label={label}
			inert={leaving}
			tabindex="-1"
			style:--sheet-drag="{dragY}px"
			use:focusTrap={{ initial: initialFocus, returnFocus: holdsFocus }}
			use:obscuresTranscript={true}
			use:pullToClose
			use:swipesForMore={layers}
			use:growsWithContent
		>
			<header class="phone-sheet-head" class:bare={heading === null}>
				<span class="phone-sheet-grab" aria-hidden="true"></span>
				<div class="phone-sheet-bar">
					{#if onBack}
						<button type="button" class="phone-sheet-btn back" aria-label="Back" onclick={onBack}><ChevronLeft size={20} strokeWidth={1.8} aria-hidden="true" /></button>
					{/if}
					<div class="phone-sheet-titles">
						{#if heading}{@render heading()}
						{:else if heading === undefined}<h2 class="phone-sheet-title">{title}{#if subtitle}<span class="phone-sheet-subtitle">{subtitle}</span>{/if}</h2>{/if}
					</div>
					{#if closeButton}<button type="button" class="phone-sheet-btn close" aria-label="Close" onclick={onClose}><X size={20} strokeWidth={1.8} aria-hidden="true" /></button>{/if}
				</div>
			</header>
			<div class="phone-sheet-body">
				{@render children()}
			</div>
		</div>
	</div>
{/if}
