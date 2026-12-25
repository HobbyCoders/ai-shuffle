<script lang="ts">
	/**
	 * BrowserPhoneMenu: everything the phone's one-line browser bar leaves out.
	 * The title says who controls the page. Large: Return control while you hold
	 * it, else marking up the page, else a new tab. Tabs and "Size and
	 * microphone" are pages of the sheet. An action that cannot run now is left out.
	 */
	import { X } from 'lucide-svelte';
	import PhoneMenu from '$lib/components/ui/PhoneMenu.svelte';
	import PhoneSheet from '$lib/components/ui/PhoneSheet.svelte';
	import { ownsControl, type BrowserWorkspaceState } from '$lib/browser-panel/workspace';
	import BrowserWorkspaceToolbar from './BrowserWorkspaceToolbar.svelte';

	interface Props {
		open: boolean;
		workspace: BrowserWorkspaceState | null;
		viewerId: string | null;
		connected: boolean;
		starting: boolean;
		canNavigate: boolean;
		/** The page on screen is current, so it can be copied from and marked up. */
		pageReady: boolean;
		inspectMode: boolean;
		designCount: number;
		externalHref: string | null;
		onCommand: (op: string, args: Record<string, unknown>) => void;
		onForward: () => void;
		onCopy: () => void;
		onDesign: () => void;
		onClose: () => void;
	}
	let { open, workspace, viewerId, connected, starting, canNavigate, pageReady, inspectMode, designCount, externalHref,
		onCommand, onForward, onCopy, onDesign, onClose }: Props = $props();

	let page = $state<'tabs' | 'settings' | null>(null);
	let moreOpen = $state(false);
	$effect(() => { if (!open) { page = null; moreOpen = false; } });

	const tabs = $derived(workspace?.tabs ?? []);
	const owner = $derived(connected && ownsControl(workspace, viewerId));
	const pending = $derived(!!viewerId && workspace?.control.pending_viewer_id === viewerId);
	const other = $derived(!!workspace && ((workspace.control.owner === 'human' && !owner) || (!!workspace.control.pending_viewer_id && !pending)));
	const control = $derived(!connected ? 'Connecting' : !workspace?.available ? 'Not running'
		: pending ? 'Asking for control' : owner ? 'You control the page' : other ? 'Another device controls the page' : 'The agent controls the page');

	const designable = $derived(inspectMode || pageReady);
	const canOpenTab = $derived(!starting && !other);
	const first = $derived(owner || pending ? 'release' : designable ? 'design' : 'tab');

	/** Close first, so the page is in view when the action lands. */
	const act = (fn: () => void) => { onClose(); fn(); };
	const host = (url: string) => url.replace(/^https?:\/\//, '');
</script>

{#snippet design(look: string)}
	<button type="button" class={look} aria-pressed={inspectMode} onclick={() => act(onDesign)}>
		{inspectMode ? 'Leave design mode' : 'Mark up the page'}{#if designCount}<span class="value">{designCount}</span>{/if}
	</button>
{/snippet}
{#snippet newTab(look: string)}
	<button type="button" class={look} onclick={() => act(() => onCommand('tabs', { action: 'create' }))}>New tab</button>
{/snippet}

<PhoneSheet {open} title={page === 'settings' ? 'Size and microphone' : page === 'tabs' ? 'Tabs' : control} label={page ? undefined : 'Browser'} marker="browser-menu"
	onBack={page ? () => (page = null) : undefined} {onClose}>
	{#if page === 'settings'}
		<BrowserWorkspaceToolbar mode="settings" {workspace} {viewerId} {connected} {onCommand} />
	{:else if page === 'tabs'}
		<div class="phone-menu" role="group" aria-label="Tabs">
			{#each tabs as tab (tab.id)}
				{@const name = tab.title || host(tab.url) || 'New tab'}
				<div class="tab">
					<button type="button" class="phone-sheet-row" class:current={tab.current} aria-label={`Select ${name}`} aria-current={tab.current ? 'page' : undefined}
						disabled={!connected || !workspace?.available || other}
						onclick={() => act(() => { if (!tab.current) onCommand('tabs', { action: 'select', tab_id: tab.id }); })}>
						<span class="grow name">{name}</span>
					</button>
					{#if tabs.length > 1}
						<button type="button" class="phone-sheet-btn close" aria-label={`Close ${name}`} disabled={!connected || other}
							onclick={() => onCommand('tabs', { action: 'close', tab_id: tab.id })}><X size={18} strokeWidth={1.8} aria-hidden="true" /></button>
					{/if}
				</div>
			{/each}
			{#if canOpenTab}{@render newTab('phone-sheet-row quiet')}{/if}
		</div>
	{:else}
		<PhoneMenu label="Browser" bind:moreOpen>
			{#snippet lead()}
				{#if first === 'release'}
					<button type="button" class="phone-menu-lead" onclick={() => act(() => onCommand('release', {}))}>Return control</button>
				{:else if first === 'design'}
					{@render design('phone-menu-lead')}
				{:else if canOpenTab}
					{@render newTab('phone-menu-lead')}
				{/if}
			{/snippet}
			{#if designable && first !== 'design'}{@render design('phone-sheet-row')}{/if}
			{#if tabs.length}
				<button type="button" class="phone-sheet-row" onclick={() => (page = 'tabs')}>Tabs<span class="value">{tabs.length}</span></button>
			{/if}
			{#if externalHref}
				<a class="phone-sheet-row" href={externalHref} target="_blank" rel="noopener noreferrer" onclick={onClose}>Open in your browser</a>
			{/if}
			{#snippet more()}
				{#if canOpenTab && first !== 'tab'}{@render newTab('phone-sheet-row')}{/if}
				{#if canNavigate}<button type="button" class="phone-sheet-row" onclick={() => act(onForward)}>Go forward</button>{/if}
				<!-- The clipboard write must start inside this tap. -->
				{#if pageReady}<button type="button" class="phone-sheet-row" onclick={() => act(onCopy)}>Copy selected text</button>{/if}
				<button type="button" class="phone-sheet-row" onclick={() => (page = 'settings')}>Size and microphone</button>
			{/snippet}
		</PhoneMenu>
	{/if}
</PhoneSheet>

<style>
	.tab { display: flex; align-items: center; gap: 8px; }
	.tab .phone-sheet-row { flex: 1; min-width: 0; }
	.name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
	/* The tab on screen; the others are quieter. */
	.tab .phone-sheet-row:not(.current), .phone-menu :global(.quiet) { color: var(--muted-foreground); }
	.current { font-weight: 600; }
	.close { margin-right: -12px; }
	.close:disabled { opacity: 0.4; }
</style>
