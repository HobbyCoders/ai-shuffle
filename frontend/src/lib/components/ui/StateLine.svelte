<script lang="ts" module>
	export type LineState = 'working' | 'needs' | 'failed' | 'done';
</script>

<script lang="ts">
	/**
	 * StateLine: how a chat stands, as one short line.
	 *
	 * Three strands weave while an agent works. The line opens a gap when the
	 * chat waits for the person, one half drops when it failed, and it lies flat
	 * when it is done. Shape and colour both carry the state.
	 *
	 * All CSS: the strands move by transform only, so a list of working chats
	 * costs the compositor and nothing else. `gap` (0 to 1) lets a control close
	 * the gap by hand, as the approval slider does.
	 *
	 * Decorative by default; pass `label` where no text beside it says the state.
	 */
	interface Props {
		state: LineState;
		width?: number | string;
		height?: number;
		gap?: number;
		label?: string;
		class?: string;
	}

	let { state: current, width = 26, height = 14, gap = 1, label, class: className = '' }: Props = $props();

	const css = $derived(typeof width === 'number' ? `${width}px` : width);
</script>

<span
	class="state-line {className}"
	data-state={current}
	style:width={css}
	style:height="{height}px"
	style:--gap={gap}
	role={label ? 'img' : undefined}
	aria-label={label}
	aria-hidden={label ? undefined : 'true'}
>
	<span class="weave"><i></i><i></i><i></i></span>
	<b class="left"></b><b class="right"></b>
</span>

<style>
	.state-line {
		position: relative;
		display: inline-block;
		flex: none;
		overflow: hidden;
		color: var(--muted-foreground);
		transition: color 300ms ease;
	}
	/* A solid tone, not opacity: the halves overlap by a pixel, which would show as a dot. */
	.state-line[data-state='done'] { color: color-mix(in oklab, var(--muted-foreground) 62%, var(--background)); }
	.state-line[data-state='working'] { color: var(--primary); }
	.state-line[data-state='needs'] { color: var(--warning); }
	.state-line[data-state='failed'] { color: var(--destructive); }

	.weave {
		position: absolute;
		inset: 0;
		opacity: 0;
		transform: scaleY(0);
		transition: transform 380ms var(--spring-move, ease), opacity 160ms ease 200ms;
		-webkit-mask-image: linear-gradient(90deg, transparent, #000 22%, #000 78%, transparent);
		mask-image: linear-gradient(90deg, transparent, #000 22%, #000 78%, transparent);
	}
	[data-state='working'] .weave { opacity: 1; transform: none; transition-delay: 0s; }

	.weave i {
		position: absolute;
		top: calc(50% - 7px);
		left: 0;
		width: calc(100% + 24px);
		height: 14px;
		background: currentColor;
		-webkit-mask: var(--strand) 0 0 / var(--period) 14px repeat-x;
		mask: var(--strand) 0 0 / var(--period) 14px repeat-x;
	}
	.weave i:nth-child(1) {
		--period: 18px;
		--strand: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='18' height='14' fill='none' stroke='%23000' stroke-width='1.7'%3E%3Cpath d='M-9 7Q-4.5-2.4 0 7T9 7T18 7T27 7'/%3E%3C/svg%3E");
	}
	.weave i:nth-child(2) {
		--period: 23px;
		opacity: 0.55;
		--strand: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='23' height='14' fill='none' stroke='%23000' stroke-width='1.6'%3E%3Cpath d='M-11.5 7Q-5.75 15 0 7T11.5 7T23 7T34.5 7'/%3E%3C/svg%3E");
	}
	.weave i:nth-child(3) {
		--period: 15px;
		opacity: 0.32;
		--strand: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='15' height='14' fill='none' stroke='%23000' stroke-width='1.5'%3E%3Cpath d='M-7.5 7Q-3.75 1 0 7T7.5 7T15 7T22.5 7'/%3E%3C/svg%3E");
	}
	[data-state='working'] .weave i { animation: weave 1.5s linear infinite; }
	[data-state='working'] .weave i:nth-child(2) { animation-duration: 2.3s; animation-direction: reverse; }
	[data-state='working'] .weave i:nth-child(3) { animation-duration: 1.05s; }
	@keyframes weave { to { transform: translateX(calc(var(--period) * -1)); } }

	b {
		position: absolute;
		top: calc(50% - 0.85px);
		width: calc(50% + 1px);
		height: 1.7px;
		border-radius: 1px;
		background: currentColor;
		transition: width 320ms var(--spring-move, ease), transform 320ms var(--spring-move, ease), opacity 160ms ease;
	}
	.left { left: 0; }
	.right { right: 0; }
	[data-state='working'] b { opacity: 0; }
	[data-state='needs'] b, [data-state='failed'] b { width: calc(50% - 4px * var(--gap)); }
	[data-state='failed'] .left { transform: translateY(-2px); }
	[data-state='failed'] .right { transform: translateY(3px); }

	@media (prefers-reduced-motion: reduce) {
		.state-line, .weave, b { transition: none; }
		[data-state='working'] .weave i { animation: none; }
	}
</style>
