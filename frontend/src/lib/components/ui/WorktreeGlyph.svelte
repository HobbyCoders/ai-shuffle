<script lang="ts">
	/**
	 * The worktree chip's on/off mark: the app's switch at the size of the row
	 * under the composer. Decorative: the control around it carries the name and
	 * the state, and it sits inside a button or label so it cannot be a second
	 * button itself (settings/rows/Switch.svelte).
	 */
	interface Props {
		on: boolean;
	}

	let { on }: Props = $props();
</script>

<span class="ctl-switch worktree-switch" class:on aria-hidden="true"></span>

<style>
	/* The chip's gap is 6px; the label starts 8px after the track. */
	.worktree-switch { --w: 28px; --h: 16px; margin-right: 2px; }
</style>
