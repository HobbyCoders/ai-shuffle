<script lang="ts">
	/**
	 * SidebarSheet — the panel's one overlay surface.
	 *
	 * On the phone it is a bottom sheet over a dimmed scrim: drag it down past
	 * 70px, flick it down, or tap the scrim to dismiss ($lib/components/ui/sheet-drag).
	 * On desktop the same content becomes a
	 * small popover; the caller places it with `placement` (under the filter in
	 * the top row, or over the bar at the foot), and the scrim turns transparent so it only catches a click
	 * elsewhere in the panel. A press or the focus landing outside the panel closes it too, and goes on to
	 * what it landed on. A popover
	 * opened from a row passes that row as `anchor` and opens right beside it.
	 *
	 * The sheet lives inside the sidebar plane rather than a portal, so it moves
	 * with the mobile drawer and never covers the chat beside a docked sidebar.
	 *
	 * With a `marker`, the phone gets the phone app's own sheet (PhoneSheet)
	 * instead. The web UI's narrow pages use the bottom sheet here too, so they
	 * pass none.
	 */
	import { tick, type Snippet } from 'svelte';
	import { X } from 'lucide-svelte';
	import PhoneSheet from '$lib/components/ui/PhoneSheet.svelte';
	import { moveSheetDrag, sheetDragDismisses, startSheetDrag, type SheetDrag } from '$lib/components/ui/sheet-drag';
	import { anchoredPopover, type SheetAnchor } from './sheet-anchor';

	interface Props {
		open: boolean;
		/** Accessible name of the sheet (dialog or menu). */
		label: string;
		/** PhoneSheet's history entry; its visible title (`label` when unset) and the line under it. */
		marker?: string;
		title?: string;
		subtitle?: string;
		role?: 'dialog' | 'menu';
		/** True on the mobile shell: bottom sheet with a drag handle. */
		phone: boolean;
		/** Desktop: under the top row's filter ('scope') or over the foot's bar ('dock'). */
		placement?: 'scope' | 'dock';
		/** Desktop popover only: the row that opened it, so it opens beside that row. */
		anchor?: SheetAnchor | null;
		onClose: () => void;
		children: Snippet;
	}

	let { open, label, marker, title = label, subtitle, role = 'dialog', phone, placement = 'scope', anchor = null, onClose, children }: Props = $props();

	const phoneSheet = $derived(phone && !!marker);
	const anchored = $derived(!phone && anchor ? anchoredPopover(anchor) : null);

	let sheetRef = $state<HTMLDivElement | null>(null);
	let scrimRef = $state<HTMLDivElement | null>(null);
	let dragY = $state(0);
	let dragging = $state(false);
	let start: { drag: SheetDrag; id: number } | null = null;
	let returnFocus: HTMLElement | null = null;

	// Focus moves into the sheet when it opens and back to the opener when it
	// closes, so keyboard users never land behind the scrim. PhoneSheet does its own.
	$effect(() => {
		if (open && !phoneSheet) {
			returnFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
			void tick().then(() => {
				const first = sheetRef?.querySelector<HTMLElement>('button:not([disabled]):not(.sheet-close), [tabindex]:not([tabindex="-1"])');
				(first ?? sheetRef)?.focus({ preventScroll: true });
			});
			return () => {
				const target = returnFocus;
				returnFocus = null;
				// Closed by something else that took the focus: it keeps it.
				const held = document.activeElement;
				if (held && held !== document.body && !sheetRef?.contains(held)) return;
				if (target?.isConnected) target.focus({ preventScroll: true });
			};
		}
	});

	$effect(() => {
		if (!open || phone) return;
		const elsewhere = (event: Event) => {
			if (event.target instanceof Node && !sheetRef?.contains(event.target) && event.target !== scrimRef && event.target !== returnFocus) onClose();
		};
		window.addEventListener('pointerdown', elsewhere, true);
		window.addEventListener('focusin', elsewhere, true);
		return () => {
			window.removeEventListener('pointerdown', elsewhere, true);
			window.removeEventListener('focusin', elsewhere, true);
		};
	});

	function onPointerDown(e: PointerEvent) {
		if (!phone || !e.isPrimary || e.button !== 0) return;
		start = { drag: startSheetDrag({ x: e.clientX, y: e.clientY, time: e.timeStamp }), id: e.pointerId };
	}

	function onPointerMove(e: PointerEvent) {
		if (!start || e.pointerId !== start.id) return;
		// Only a downward pull drags the sheet; anything else is a tap or a
		// scroll of its content.
		const mode = moveSheetDrag(start.drag, { x: e.clientX, y: e.clientY, time: e.timeStamp });
		if (mode === 'scroll') { start = null; return; }
		if (mode !== 'drag') return;
		if (!dragging) {
			dragging = true;
			sheetRef?.setPointerCapture?.(e.pointerId);
		}
		e.preventDefault();
		dragY = start.drag.offset;
	}

	function onPointerEnd(e: PointerEvent) {
		if (!start || e.pointerId !== start.id) return;
		const drag = start.drag;
		start = null;
		if (!dragging) return;
		dragging = false;
		const dismiss = e.type !== 'pointercancel' && sheetDragDismisses(drag, e.timeStamp);
		dragY = 0;
		if (dismiss) onClose();
		// The pointerup that ends a drag must not also click a pill under it.
		const swallow = (ev: Event) => { ev.stopPropagation(); ev.preventDefault(); };
		sheetRef?.addEventListener('click', swallow, { capture: true, once: true });
		setTimeout(() => sheetRef?.removeEventListener('click', swallow, { capture: true }), 0);
	}
</script>

{#if phoneSheet && marker}
	<PhoneSheet {open} {title} {subtitle} {marker} {role} {onClose} {children} />
{:else}
<!-- svelte-ignore a11y_no_static_element_interactions, a11y_click_events_have_key_events -->
<div class="sheet-scrim" bind:this={scrimRef} class:open class:phone class:clear={!phone} onclick={onClose}></div>
<div
	bind:this={sheetRef}
	class="sheet {phone ? 'phone' : `popover ${anchored ? '' : placement}`}"
	class:open
	class:dragging
	class:above={anchored?.side === 'above'}
	style:top={anchored ? (anchored.top === null ? 'auto' : `${anchored.top}px`) : undefined}
	style:bottom={anchored?.bottom != null ? `${anchored.bottom}px` : undefined}
	style:max-height={anchored ? `${anchored.maxHeight}px` : undefined}
	{role}
	aria-label={label}
	aria-hidden={open ? undefined : 'true'}
	inert={!open}
	tabindex="-1"
	style:--sheet-drag="{dragY}px"
	onpointerdown={onPointerDown}
	onpointermove={onPointerMove}
	onpointerup={onPointerEnd}
	onpointercancel={onPointerEnd}
>
	{#if phone}
		<div class="sheet-top">
			<div class="handle" aria-hidden="true"></div>
			<button type="button" class="sheet-close" aria-label="Close {label.toLowerCase()}" onclick={onClose}>
				<X size={18} strokeWidth={1.75} aria-hidden="true" />
			</button>
		</div>
	{/if}
	{@render children()}
</div>
{/if}

<style>
	.sheet-scrim {
		position: absolute;
		inset: 0;
		z-index: 20;
		background: var(--modal-overlay);
		opacity: 0;
		pointer-events: none;
		transition: opacity 0.26s cubic-bezier(0.16, 1, 0.3, 1);
	}
	.sheet-scrim.clear { background: transparent; }
	.sheet-scrim.open { opacity: 1; pointer-events: auto; }

	.sheet {
		position: absolute;
		z-index: 21;
		background: var(--popover);
		color: var(--popover-foreground, var(--foreground));
		border: 1px solid var(--border);
		box-shadow: inset 0 1px 0 oklch(1 0 0 / 0.07), var(--shadow-l);
		outline: none;
	}

	/* Phone: a bottom sheet the thumb can pull down. */
	.sheet.phone {
		left: 6px;
		right: 6px;
		bottom: 6px;
		max-height: calc(100% - 80px);
		overflow-y: auto;
		padding: 6px 12px calc(24px + env(safe-area-inset-bottom, 0px));
		border-radius: 20px;
		touch-action: none;
		/* The plane ends above the phone tabs. Translation alone does not hide
		   a closed sheet now that rail overlays live outside the clipped list. */
		visibility: hidden;
		pointer-events: none;
		transform: translateY(calc(100% + 12px));
		transition: transform 0.32s cubic-bezier(0.16, 1, 0.3, 1), visibility 0s linear 0.32s;
	}
	.sheet.phone.open {
		visibility: visible;
		pointer-events: auto;
		transform: translateY(var(--sheet-drag, 0px));
		transition-delay: 0s;
	}
	.sheet.phone.dragging { transition: none; }
	.sheet-top {
		position: relative;
		height: 44px;
		margin-bottom: 4px;
	}
	.handle {
		position: absolute;
		top: 4px;
		left: 50%;
		width: 38px;
		height: 5px;
		margin-left: -19px;
		border-radius: 3px;
		background: var(--border-strong);
	}
	.sheet-close {
		position: absolute;
		top: 0;
		right: -4px;
		display: grid;
		place-items: center;
		width: 44px;
		height: 44px;
		padding: 0;
		border: 0;
		border-radius: 10px;
		background: transparent;
		color: var(--muted-foreground);
		cursor: pointer;
	}
	.sheet-close:active {
		background: var(--hover-overlay);
		color: var(--foreground);
	}
	.sheet-close:focus-visible {
		outline: 2px solid var(--ring);
		outline-offset: -2px;
	}

	/* Desktop: a small popover that scales in from its anchor corner. */
	.sheet.popover {
		right: 12px;
		width: min(300px, calc(100% - 24px));
		max-height: calc(100% - 140px);
		overflow-y: auto;
		padding: 12px 12px 6px;
		border: 0;
		border-radius: var(--float-radius);
		box-shadow: var(--float-edge), var(--float-shadow);
		opacity: 0;
		pointer-events: none;
		transform-origin: 100% 0;
		transform: translateY(-6px) scale(0.97);
		transition: transform 0.18s cubic-bezier(0.16, 1, 0.3, 1), opacity 0.14s ease;
	}
	.sheet.scope { top: 48px; left: 12px; right: auto; transform-origin: 60px 0; }
	.sheet.dock { bottom: 72px; left: 12px; right: auto; transform-origin: 50% 100%; transform: translateY(6px) scale(0.97); }
	/* Opened from a row low in the list: it grows up from that row instead. */
	.sheet.popover.above {
		transform-origin: 100% 100%;
		transform: translateY(6px) scale(0.97);
	}
	.sheet.popover.open { opacity: 1; pointer-events: auto; transform: none; }

	@media (prefers-reduced-motion: reduce) {
		.sheet.phone, .sheet.popover, .sheet-scrim { transition: none; }
	}
</style>
