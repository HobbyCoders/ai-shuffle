<script lang="ts">
	/**
	 * BrowserPhoneMenu: everything the phone's one-line browser bar leaves out.
	 * Tabs, page actions, returning control, and the size and microphone page.
	 */
	import { ArrowRight, Check, Copy, ExternalLink, Hand, PencilRuler, Plus, Settings2, X, ChevronRight, Globe } from 'lucide-svelte';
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

	let settings = $state(false);
	$effect(() => { if (!open) settings = false; });

	const tabs = $derived(workspace?.tabs ?? []);
	const owner = $derived(connected && ownsControl(workspace, viewerId));
	const pending = $derived(!!viewerId && workspace?.control.pending_viewer_id === viewerId);
	const other = $derived(!!workspace && ((workspace.control.owner === 'human' && !owner) || (!!workspace.control.pending_viewer_id && !pending)));
	const control = $derived(!connected ? 'Connecting' : !workspace?.available ? 'Not running'
		: pending ? 'Asking for control' : owner ? 'You control the page' : other ? 'Another device controls the page' : 'The agent controls the page');

	/** Close first, so the page is in view when the action lands. */
	const act = (fn: () => void) => { onClose(); fn(); };
	const host = (url: string) => url.replace(/^https?:\/\//, '');
</script>

<PhoneSheet {open} title={settings ? 'Size and microphone' : 'Browser'} subtitle={settings ? undefined : control} marker="browser-menu"
	onBack={settings ? () => (settings = false) : undefined} {onClose}>
	{#if settings}
		<BrowserWorkspaceToolbar mode="settings" {workspace} {viewerId} {connected} {onCommand} />
	{:else}
		{#if owner || pending}
			<div class="phone-sheet-group">
				<button type="button" class="phone-sheet-row" onclick={() => act(() => onCommand('release', {}))}>
					<Hand size={18} strokeWidth={1.8} aria-hidden="true" /><span class="grow">Return control<small>Let the agent use the page again</small></span>
				</button>
			</div>
		{/if}
		<p class="phone-sheet-label">Tabs</p>
		<div class="phone-sheet-group">
			{#each tabs as tab (tab.id)}
				{@const name = tab.title || host(tab.url) || 'New tab'}
				<div class="tab">
					<button type="button" class="phone-sheet-row" aria-label={`Select ${name}`} aria-current={tab.current ? 'page' : undefined}
						disabled={!connected || !workspace?.available || other}
						onclick={() => act(() => { if (!tab.current) onCommand('tabs', { action: 'select', tab_id: tab.id }); })}>
						<Globe size={18} strokeWidth={1.8} aria-hidden="true" />
						<span class="grow name">{name}{#if tab.title && tab.url}<small>{host(tab.url)}</small>{/if}</span>
						{#if tab.current}<Check size={18} strokeWidth={1.8} aria-hidden="true" />{/if}
					</button>
					{#if tabs.length > 1}
						<button type="button" class="close" aria-label={`Close ${name}`} disabled={!connected || other}
							onclick={() => onCommand('tabs', { action: 'close', tab_id: tab.id })}><X size={18} strokeWidth={1.8} aria-hidden="true" /></button>
					{/if}
				</div>
			{/each}
			<button type="button" class="phone-sheet-row" disabled={starting || other} onclick={() => act(() => onCommand('tabs', { action: 'create' }))}>
				<Plus size={18} strokeWidth={1.8} aria-hidden="true" /><span class="grow">New tab</span>
			</button>
		</div>
		<p class="phone-sheet-label page">Page</p>
		<div class="phone-sheet-group">
			<button type="button" class="phone-sheet-row" disabled={!canNavigate} onclick={() => act(onForward)}>
				<ArrowRight size={18} strokeWidth={1.8} aria-hidden="true" /><span class="grow">Go forward</span>
			</button>
			<!-- The clipboard write must start inside this tap. -->
			<button type="button" class="phone-sheet-row" disabled={!pageReady} onclick={() => act(onCopy)}>
				<Copy size={18} strokeWidth={1.8} aria-hidden="true" /><span class="grow">Copy selected text</span>
			</button>
			<button type="button" class="phone-sheet-row" aria-pressed={inspectMode} disabled={!inspectMode && !pageReady} onclick={() => act(onDesign)}>
				<PencilRuler size={18} strokeWidth={1.8} aria-hidden="true" />
				<span class="grow">{inspectMode ? 'Leave design mode' : 'Design'}{#if !inspectMode}<small>Mark changes on the page for the agent</small>{/if}</span>
				{#if designCount}<span class="value">{designCount}</span>{/if}
			</button>
			{#if externalHref}
				<a class="phone-sheet-row" href={externalHref} target="_blank" rel="noopener noreferrer" onclick={onClose}>
					<ExternalLink size={18} strokeWidth={1.8} aria-hidden="true" /><span class="grow">Open in your browser</span>
				</a>
			{/if}
			<button type="button" class="phone-sheet-row" onclick={() => (settings = true)}>
				<Settings2 size={18} strokeWidth={1.8} aria-hidden="true" /><span class="grow">Size and microphone</span>
				<ChevronRight size={18} strokeWidth={1.8} aria-hidden="true" />
			</button>
		</div>
	{/if}
</PhoneSheet>

<style>
	.phone-sheet-group + .phone-sheet-label { padding-top: 0; }
	.tab { display: flex; align-items: stretch; }
	.tab .phone-sheet-row { flex: 1; min-width: 0; }
	.name, .name small { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
	.close { display: grid; flex: none; place-items: center; width: 48px; padding: 0; border: 0; border-left: 1px solid var(--border); background: transparent; color: var(--muted-foreground); cursor: pointer; }
	.close:active:not(:disabled) { background: var(--muted); }
	.close:disabled { opacity: 0.5; }
	.close:focus-visible { outline: 2px solid var(--ring); outline-offset: -2px; }
</style>
