<script lang="ts">
	/**
	 * PhoneMenu — what every phone submenu looks like inside its sheet.
	 *
	 * It answers one question: the one thing you most likely want, large
	 * (`lead`), at most three more rows (`children`), and everything else behind
	 * a quiet "More" (`more`) that opens in place. More stays at the bottom of
	 * the sheet, under the finger that tapped it, and the rows appear above it:
	 * a second tap there, Android Back or Escape closes them again. A swipe up
	 * over the sheet opens them too, and a swipe down closes them.
	 *
	 * Rows are `phone-sheet-row` (phone-sheet.css): a name and at most one
	 * `value`. The lead is a `phone-menu-lead` button, or any one control. A menu
	 * of plain actions has no lead: every row the same size, each with an icon
	 * (`icons` gives More one as well, so the words line up).
	 */
	import { tick, untrack, type Snippet } from 'svelte';
	import { ChevronUp } from 'lucide-svelte';
	import { sheetLayers } from './sheet-layers';

	interface Props {
		lead?: Snippet;
		children?: Snippet;
		/** The rest. Leave it out when there is nothing: no empty More. */
		more?: Snippet;
		/** Says what is behind it when that is one thing. */
		moreLabel?: string;
		moreOpen?: boolean;
		/** Its rows have icons. */
		icons?: boolean;
		/** Accessible name of the whole menu. */
		label?: string;
	}

	let { lead, children, more, moreLabel = 'More', moreOpen = $bindable(false), icons = false, label }: Props = $props();

	const uid = $props.id();
	const layers = sheetLayers();
	let extra = $state<HTMLElement | null>(null);
	let button = $state<HTMLButtonElement | null>(null);
	const shown = $derived(moreOpen && !!more);

	$effect(() => {
		if (!shown) return;
		return untrack(() => layers?.add(close));
	});

	$effect(() => {
		if (!more) return;
		return untrack(() => layers?.offerMore({ open: () => shown, set }));
	});

	/** From a swipe: focus only moves when what held it is going away. */
	function set(open: boolean) {
		if (!open && extra?.contains(document.activeElement)) close();
		else moreOpen = open;
	}

	function close() {
		moreOpen = false;
		button?.focus({ preventScroll: true });
	}

	async function toggle() {
		if (shown) return close();
		moreOpen = true;
		await tick();
		extra?.querySelector<HTMLElement>('button:not(:disabled), a[href], input')?.focus({ preventScroll: true });
	}
</script>

<div class="phone-menu" role="group" aria-label={label}>
	{@render lead?.()}
	{@render children?.()}
	{#if shown}
		<div bind:this={extra} id="{uid}-more" class="phone-menu-extra">{@render more?.()}</div>
	{/if}
	{#if more}
		<div class="phone-menu-foot">
			<button bind:this={button} type="button" class="phone-sheet-row phone-menu-more" aria-expanded={shown}
				aria-controls={shown ? `${uid}-more` : undefined} onclick={toggle}>{#if icons}<ChevronUp size={20} strokeWidth={1.8} aria-hidden="true" />{/if}{shown ? 'Less' : moreLabel}</button>
		</div>
	{/if}
</div>
