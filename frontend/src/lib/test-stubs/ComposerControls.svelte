<script lang="ts">
	/** The composer's controls joined as ChatInput joins them: ControlsDock with
	 *  the status line and the open panel of tools and settings. */
	import ControlsDock from '$lib/components/chat/ControlsDock.svelte';
	import ComposerLine from '$lib/components/chat/phone/ComposerLine.svelte';
	import ComposerPanel from '$lib/components/chat/phone/ComposerPanel.svelte';
	import type { ComposerSetupState, ComposerSheetKind, ComposerUsageState } from '$lib/components/chat/composer-shell';

	let { onSetupChange }: { onSetupChange?: (state: ComposerSetupState) => void } = $props();
	let dock = $state<ControlsDock | null>(null);
	let setup = $state<ComposerSetupState | null>(null);
	let usage = $state<ComposerUsageState | null>(null);
	let sheet = $state<ComposerSheetKind | null>(null);
	let open = $state(true);
	// It closes with a chat switch; a test reads the next chat's tiles at once.
	$effect(() => { if (!open) open = true; });
	const shared = $derived({
		setup, usage, sheetOpen: !!sheet, openSheet: sheet,
		onOpenSheet: (kind: ComposerSheetKind) => dock?.setMobileSheet(sheet === kind ? null : kind),
		onEffort: (value: string) => { void dock?.setEffort(value); },
		onToggleFast: () => dock?.toggleFast(),
		onSelectSpeed: (speed: Parameters<ControlsDock['setSpeed']>[0]) => dock?.setSpeed(speed)
	});
	const onToggleAway = () => { void dock?.toggleAway(); };
	export const setEffort = (value: string) => dock?.setEffort(value);
	export const toggleFast = () => dock?.toggleFast();
</script>

<div class="phone-composer desktop-composer">
	<ComposerLine {...shared} />
	<ComposerPanel {...shared} {onToggleAway} id="panel" newChat={false} bind:open />
	<ControlsDock bind:this={dock} onSetupChange={(state) => { setup = state; onSetupChange?.(state); }}
		onUsageChange={(state) => { usage = state; }} onSheetOpenChange={(kind) => { sheet = kind; }} />
</div>
