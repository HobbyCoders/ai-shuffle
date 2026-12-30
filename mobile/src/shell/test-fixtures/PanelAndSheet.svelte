<script lang="ts">
	/** The composer's panel and its sheets, joined as ChatInput and ControlsDock join them. */
	import ComposerPanel from '$lib/components/chat/phone/ComposerPanel.svelte';
	import MobileComposerControlsSheet from '$lib/components/chat/phone/MobileComposerControlsSheet.svelte';
	import NewChatStart from '$lib/components/chat/phone/NewChatStart.svelte';
	import type { ComposerSheetKind } from '$lib/components/chat/composer-shell';

	let { newChat = false, page = false, sheet = $bindable(null), open = $bindable(true) }: { newChat?: boolean; page?: boolean; sheet?: ComposerSheetKind | null; open?: boolean } = $props();
	const setup = { model: 'Opus', effort: '', effortOptions: [], effortValue: null, effortDefault: null, accessMode: 'default', bypass: false, away: false } as any;
	let panel = $state<ComposerPanel | null>(null);
	/** What a new chat's note does. */
	export const openAgent = () => panel!.openAgent();
</script>

<div class="phone-composer">
	{#if page}<NewChatStart sheetOpen={!!sheet} onOpenSheet={(kind) => { sheet = kind; }} onOpenAgent={openAgent} />{/if}
	<ComposerPanel bind:this={panel} id="panel" {newChat} bind:open sheetOpen={!!sheet} openSheet={sheet} {setup} onOpenSheet={(kind) => { sheet = kind; }} />
	<MobileComposerControlsSheet
		open={!!sheet} {sheet} onClose={() => { sheet = null; }} onOpenSheet={(kind) => { sheet = kind; }}
		modelOptions={[]} modelValue="opus" modelLabel="Opus" onModelSelect={() => {}} contextChoice="standard" onContextChoiceSelect={() => {}}
		permissionOptions={[{ value: 'default', label: 'Ask', description: '' }]} permissionValue="default" onPermissionSelect={() => {}} />
</div>
