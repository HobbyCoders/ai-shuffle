<script lang="ts">
	/** The desktop's way into the page menu: click, or press, slide to a page and let go. */
	import { slideToPlace } from './menu-slide';

	interface Props {
		open: boolean;
		size?: number;
		label?: string;
		onOpen: (button: HTMLElement) => void;
		onClose: () => void;
	}
	let { open, size = 42, label = 'Open menu', onOpen, onClose }: Props = $props();
	let button = $state<HTMLButtonElement>();
	const show = () => { if (button) onOpen(button); };
</script>

<button bind:this={button} type="button" class="menu-button" class:open style:--size={`${size}px`} data-desk-menu-button
	aria-label={label} title={label === 'Open menu' ? 'Menu' : label} aria-haspopup="dialog" aria-expanded={open}
	onclick={() => (open ? onClose() : show())} use:slideToPlace={{ open: show, close: onClose }}>
	<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" aria-hidden="true">
		<path class="top" d="M4 9h16" /><path class="low" d="M4 15.5h10" />
	</svg>
</button>

<style>
	.menu-button {
		display: grid;
		flex: none;
		place-items: center;
		width: var(--size);
		height: var(--size);
		padding: 0;
		border: 0;
		border-radius: 50%;
		background: none;
		color: inherit;
		cursor: pointer;
		touch-action: none;
	}
	.menu-button:hover { background: var(--row-hover); }
	.menu-button.open { background: var(--row-selected); }
	.menu-button:focus-visible { outline: 2px solid var(--ring); outline-offset: -2px; }
	/* Two lines that cross into the way out. */
	path { transform-box: fill-box; transform-origin: center; transition: transform var(--dur-quick) var(--spring-quick, ease); }
	.open .top { transform: translateY(3.25px) rotate(45deg); }
	.open .low { transform: translate(3px, -3.25px) rotate(-45deg) scaleX(1.6); }
	@media (prefers-reduced-motion: reduce) { path { transition: none; } }
</style>
