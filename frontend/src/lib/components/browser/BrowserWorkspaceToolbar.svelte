<script lang="ts">
	import { Plus, X, RotateCw, Settings2, MicOff } from 'lucide-svelte';
	import '../ui/surfaces.css';
	import { SelectField, Switch } from '$lib/components/layout/view';
	import { browserPanel } from '$lib/stores/browser-panel.svelte';
	import {
		ownsControl,
		validViewport,
		type BrowserWorkspaceState,
		type BrowserViewport,
	} from '$lib/browser-panel/workspace';
	let {
		mode = 'all',
		workspace,
		viewerId,
		connected,
		starting = false,
		onCommand,
	}: {
		/** `settings`: only the size and microphone page, inside the phone's menu. */
		mode?: 'all' | 'tabs' | 'controls' | 'settings';
		workspace: BrowserWorkspaceState | null;
		viewerId: string | null;
		connected: boolean;
		starting?: boolean;
		onCommand: (op: string, args: Record<string, unknown>) => void;
	} = $props();
	const owner = $derived(connected && ownsControl(workspace, viewerId));
	const pending = $derived(
		!!viewerId && workspace?.control.pending_viewer_id === viewerId,
	);
	const other = $derived(
		!!workspace &&
			((workspace.control.owner === 'human' && !owner) ||
				(!!workspace.control.pending_viewer_id && !pending)),
	);
	const activeUrl = $derived(workspace?.tabs.find((tab) => tab.id === workspace.active_tab_id)?.url ?? '');
	const captureAlternative = $derived(/^https?:\/\//i.test(activeUrl) ? activeUrl : null);
	let customWidth = $state(1280);
	let customHeight = $state(800);
	let error = $state('');
	let settingsEl = $state<HTMLDetailsElement>();
	const viewportWidth = $derived(workspace?.viewport.width);
	const viewportHeight = $derived(workspace?.viewport.height);
	$effect(() => {
		if (viewportWidth !== undefined) customWidth = viewportWidth;
	});
	$effect(() => {
		if (viewportHeight !== undefined) customHeight = viewportHeight;
	});
	function apply(viewport: BrowserViewport) {
		if (!validViewport(viewport)) {
			error = 'Use width 240–3840 and height 240–2160, in whole pixels.';
			return;
		}
		error = '';
		onCommand('viewport', { ...viewport });
	}
	function preset(value: string) {
		if (value === 'fit')
			apply({
				mode: 'fit',
				width: workspace?.viewport.width ?? 1280,
				height: workspace?.viewport.height ?? 800,
			});
		else {
			const [width, height] = value.split('x').map(Number);
			apply({ mode: 'fixed', width, height });
		}
	}
</script>

<svelte:window onkeydown={(e) => {
	if (e.key === 'Escape' && settingsEl?.open && settingsEl.contains(e.target as Node)) {
		e.preventDefault();
		settingsEl.open = false;
		settingsEl.querySelector('summary')?.focus();
	}
}} />

{#snippet settings()}
	<section class="capture-limits" aria-label="Microphone limitations">
		<strong>Microphone capture is unsupported in this panel.</strong>
		<p>The agent browser runs on its worker, which may be another machine. It does not use this device’s microphone. Desktop app microphone permissions are separate.</p>
		{#if captureAlternative}
			<a href={captureAlternative} target="_blank" rel="noopener noreferrer">Open this page in your normal browser to use your microphone</a>
		{:else}
			<p>Open the site in your normal browser to use your microphone.</p>
		{/if}
	</section>
	<div class="preset-field"><span>Size</span><SelectField label="Viewport preset" value=""
                options={[{value:'',label:'Choose viewport',disabled:true},{value:'fit',label:'Fit panel'},{value:'1440x900',label:'Desktop · 1440 × 900'},{value:'768x1024',label:'Tablet · 768 × 1024'},{value:'390x844',label:'Mobile · 390 × 844'}]}
                disabled={!connected || !workspace?.available || other} onchange={(value) => preset(value)} /></div>
	<form
		onsubmit={(e) => {
			e.preventDefault();
			apply({ mode: 'fixed', width: customWidth, height: customHeight });
		}}
	>
		<label
			>Width<input
				aria-label="Viewport width"
				type="number"
				min="240"
				max="3840"
				step="1"
				bind:value={customWidth}
				disabled={!connected || !workspace?.available || other}
			/></label
		><span>×</span><label
			>Height<input
				aria-label="Viewport height"
				type="number"
				min="240"
				max="2160"
				step="1"
				bind:value={customHeight}
				disabled={!connected || !workspace?.available || other}
			/></label
		>
		<button disabled={!connected || !workspace?.available || other}>Apply</button><button
			type="button"
			disabled={!connected || !workspace?.available || other}
			aria-label="Rotate viewport"
			onclick={() =>
				apply({ mode: 'fixed', width: customHeight, height: customWidth })}
			><RotateCw size={14} /></button
		>
	</form>
	{#if error}<p role="alert">{error}</p>{/if}
	<div class="defaults">
		<button
			disabled={!connected || !workspace?.available || other}
			onclick={() => apply(browserPanel.current.defaultViewport)}
			>Apply saved default</button
		><button
			disabled={!workspace?.available}
			onclick={() =>
				workspace && browserPanel.setDefaultViewport(workspace.viewport)}
			>Save current as default</button
		>
	</div>
	<div class="policy"><Switch label="Open panel when the agent uses the browser" checked={browserPanel.current.autoOpen}
                onchange={(checked) => browserPanel.setAutoOpen(checked)} /><span>Open panel when the agent uses the browser</span></div>
	<p>
		Fixed viewports keep their size when you resize this panel. Defaults
		apply only when you choose them.
	</p>
{/snippet}

<div class="workspace-tools ui-surface" class:tabs-only={mode === 'tabs'}>
	{#if mode === 'settings'}
	<div class="settings-page">{@render settings()}</div>
	{:else}
	{#if mode !== 'controls'}
	<nav class="tabs" aria-label="Shared browser tabs">
		{#if !workspace?.tabs.length}<div class="tab current"><span class="tab-select">New tab</span></div>{/if}
		{#each workspace?.tabs ?? [] as tab (tab.id)}
			<div class="tab" class:current={tab.id === workspace?.active_tab_id}>
				<button
					class="tab-select"
					aria-label={`Select ${tab.title || tab.url || 'New tab'}`}
					aria-current={tab.current ? 'page' : undefined}
					disabled={!connected || !workspace?.available || other}
					onclick={() =>
						onCommand('tabs', { action: 'select', tab_id: tab.id })}
					title={tab.title || tab.url}><span class="tab-title">{tab.title || tab.url || 'New tab'}</span></button
				>
				{#if (workspace?.tabs.length ?? 0) > 1}<button
					class="icon"
					disabled={!connected || other || (workspace?.tabs.length ?? 0) <= 1}
					aria-label={`Close ${tab.title || 'tab'}`}
					onclick={() => onCommand('tabs', { action: 'close', tab_id: tab.id })}
					><X size={12} /></button
				>{/if}
			</div>
		{/each}
		<button
			class="new-tab"
			aria-label="New tab"
			title="New tab"
			disabled={starting || other}
			onclick={() => onCommand('tabs', { action: 'create' })}
			><Plus size={14} /></button
		>
	</nav>
	{/if}
	{#if mode !== 'tabs'}
	<div class="ownership">
		<span role="status" class="ownership-label"
			>{!connected
				? 'View only · connecting'
				: !workspace?.available
					? 'No browser runtime'
					: pending
						? 'Requesting control'
						: owner
							? 'You control'
							: other
								? 'Another viewer controls'
								: 'Agent control'}{workspace?.busy && pending
				? ' · waiting for current action'
				: ''}</span
		>

		{#if connected && workspace?.available && (owner || pending)}
			<button class="return-control" onclick={() => onCommand('release', {})}>Return control</button>
		{/if}
	</div>
	<details class="viewport" bind:this={settingsEl}>
		<summary aria-label="Browser settings" title="Viewport settings and microphone limitations"><Settings2 size={15} /><MicOff size={14} aria-label="Microphone capture unsupported" /></summary>
		<div class="viewport-content">
			{@render settings()}
		</div>
	</details>
	{/if}
	{/if}
</div>

<style>
	.workspace-tools { display: contents; font-size: 13px; color: var(--foreground); }
	.workspace-tools.tabs-only { display: block; flex: 1; min-width: 0; }
	.viewport { position: static; }
	/* Opens below the header row, whatever its height, so it never covers its own gear. */
	.viewport-content { position: absolute; top: 100%; right: 5px; width: min(340px, calc(100% - 10px)); box-sizing: border-box; z-index: 30; background: var(--popover); border: 1px solid var(--menu-border); border-radius: var(--menu-radius); box-shadow: var(--menu-shadow); }
	.ownership-label { display: none; }
	.capture-limits { display: grid; gap: 6px; padding-bottom: 10px; border-bottom: 1px solid var(--border); }
	.capture-limits a { color: var(--primary); text-decoration: underline; }
	.return-control { font-size: 11px; }

	button,
	input {
		font: inherit;
		color: inherit;
	}
	button,
	input[type='number'] {
		border: 1px solid var(--border);
		border-radius: var(--radius);
		background: var(--background);
		padding: 5px 7px;
	}
	button {
		cursor: pointer;
		white-space: nowrap;
	}
	button:hover:not(:disabled) { background: var(--hover-overlay); }
        button:active:not(:disabled) { opacity: .8; }
	button:disabled,
	input:disabled {
		opacity: 0.45;
		cursor: default;
	}
	button:focus-visible,
	summary:focus-visible,
	input:focus-visible {
		outline: 2px solid var(--ring);
		outline-offset: 2px;
	}
	.tabs {
		display: flex;
		gap: 4px;
		overflow: auto;
		padding: 3px 4px;
		background: var(--muted);
	}
	.tab {
		display: flex;
		align-items: center;
		flex: 0 1 180px;
		min-width: 100px;
		max-width: 180px;
		position: relative;
		border-radius: 7px 7px 0 0;
		border: 1px solid transparent;
	}
	.tab.current {
		background: var(--background);
		border-color: var(--border);
	}
	.tab-select {
		min-width: 0;
		display: flex;
		align-items: center;
		justify-content: center;
		padding-inline: 24px;
		min-height: 32px;
		overflow: hidden;
		text-overflow: ellipsis;
		border: 0;
		background: transparent;
		flex: 1;
		text-align: center;
	}
	.tab-title { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; min-width: 0; }
	.icon {
		position: absolute;
		right: 0;
		flex-shrink: 0;
		display: flex;
		border: 0;
		background: transparent;
		padding: 6px;
	}
	.new-tab {
		border-radius: 7px 7px 0 0;
		display: flex;
		align-items: center;
		gap: 4px;
		flex-shrink: 0;
	}
	.ownership {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 8px;
		padding: 3px 4px;
	}
	.ownership > span {
		color: var(--muted-foreground);
	}
	summary {
		display: flex;
		align-items: center;
		gap: 8px;
		padding: 3px 4px;
		cursor: pointer;
	}
	.viewport-content {
		padding: 12px;
		display: grid;
		gap: 9px;
	}
	.settings-page { display: grid; gap: 14px; padding: 0 8px; font-size: 14px; }
	.preset-field {
		display: flex;
		align-items: center;
		gap: 8px;
	}
	form {
		display: flex;
		gap: 6px;
		align-items: end;
	}
	form label {
		display: grid;
		gap: 3px;
		min-width: 0;
		flex: 1;
	}
	input[type='number'] {
		width: 100%;
		box-sizing: border-box;
		min-width: 0;
	}
	form > span {
		align-self: center;
	}
	.defaults {
		display: flex;
		flex-wrap: wrap;
		gap: 6px;
	}
	.policy {
		display: flex;
		align-items: center;
		gap: 6px;
	}
	p {
		margin: 0;
		color: var(--muted-foreground);
		line-height: 1.5;
	}
	@media (max-width: 600px) {
		button, summary, input { min-height: 44px; }
            input { font-size: 16px; }
		.tabs {
			padding-block: 3px;
		}
		.ownership {
			padding-block: 3px;
		}
	}
</style>