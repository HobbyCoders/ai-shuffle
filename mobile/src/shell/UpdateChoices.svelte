<script lang="ts">
	/**
	 * UpdateChoices: what an update waits for, and what the person can do about
	 * it, as a page of the Workers sheet. The same panels and choices as the
	 * desktop's update button (DesktopUpdateButton), in the sheet's rows.
	 */
	import { INSTALLER_ACTION, INSTALLER_URL, DATA_KEPT } from '$lib/components/settings/pages/update-remedy';
	import { refusedWorkers, STOP_STOPS_IT, type BlockerView } from '$lib/components/settings/pages/update-waiting';
	import type { UpdateControl } from '$lib/components/layout/sidebar/update-control.svelte';
	import type { ConnectionWorker } from './worker-connection';
	import { updateAlong, updateName, updateOthers, updateScope } from './worker-updates';

	interface Props {
		updates: UpdateControl;
		/** The sheet's own list. */
		workers: readonly ConnectionWorker[];
	}
	let { updates: u, workers }: Props = $props();

	/** The first few say enough. */
	const SHOWN = 3;
	const scope = $derived(updateScope(u, workers, 'install'));
	const along = $derived(updateAlong(u, workers));
	const checks = $derived(updateScope(u, workers, 'check'));
	const others = $derived(updateOthers(u, workers));
	const waits = $derived(u.restartWaits);
	const named = $derived(waits.length > 1 || u.all);
	const off = $derived(u.pending || u.locked);
</script>

{#snippet work(lines: { key: string; text: string; more: string }[])}
	<ul>
		{#each lines.slice(0, SHOWN) as line (line.key)}<li>{line.text}{#if line.more}<small>{line.more}</small>{/if}</li>{/each}
		{#if lines.length > SHOWN}<li>and {lines.length - SHOWN} more</li>{/if}
	</ul>
{/snippet}
{#snippet blockers(list: BlockerView[], stop: boolean)}
	{@render work(list.map((b) => ({ key: b.key, text: b.text, more: b.meta.filter((line) => stop || line !== STOP_STOPS_IT).join(' ') })))}
{/snippet}
{#snippet later()}<button type="button" class="phone-sheet-row" disabled={off} onclick={() => u.restartLater('when_idle')}>Restart when work finishes</button>{/snippet}
{#snippet stopNow()}<button type="button" class="phone-sheet-row danger" disabled={off} onclick={() => u.restartLater('stop')}>Stop running work and restart</button>{/snippet}
{#snippet covers(offered: boolean)}{#if u.notSent}<p class="changed" role="alert">{u.notSent}</p>{/if}{#if scope && offered}<p>Restarts: {scope}</p>{#if along}<p>{along}</p>{/if}{/if}{/snippet}
{#snippet check(isOff: boolean)}
	<button type="button" class="phone-sheet-row" disabled={isOff} onclick={() => { u.closePanel(); void u.check(); }}><span class="grow">Check for updates{#if checks}<small>{checks}</small>{/if}</span></button>
{/snippet}
{#snippet quiet(label: string, run: () => void)}<button type="button" class="phone-sheet-row quiet" onclick={run}>{label}</button>{/snippet}

{#if u.panel?.kind === 'busy'}
	<div class="about">
		<p>Restart would stop it.</p>
		{#each u.panel.workers as group, i (group.device_id ?? i)}
			{#if u.panel.workers.length > 1}<h3>{updateName(group, workers)}</h3>{/if}
			{#if group.blockers}{@render blockers(group.blockers, true)}
			{:else}{@render work(group.busy.map((b) => ({ key: b.session_id, text: b.title, more: b.tasks.join(', ') })))}{/if}
		{/each}
		{@render covers(true)}
	</div>
	{@render later()}
	{@render stopNow()}
	{@render quiet('Not now', u.closePanel)}
{:else if u.panel?.kind === 'waiting'}
	<div class="about">
		{#each waits as wait (wait.worker.device_id)}
			{#if named}<h3>{updateName(wait.worker, workers)}</h3>{/if}
			<p>{wait.view.text}</p>
			{#if wait.view.blockers?.length}{@render blockers(wait.view.blockers, u.offerStop)}{/if}
			{#each wait.view.notes as note (note)}<p>{note}</p>{/each}
		{/each}
		{#if !u.locked}{@render covers(u.offerStop || u.offerWhenIdle)}{/if}
		{#if u.locked}<p>Another stop or restart can be requested once this one finishes.</p>{/if}
		{#if u.hold && !u.locked}<p>{u.hold}</p>{/if}
	</div>
	{#if u.checkHelps && !u.locked}{@render check(u.pending)}{/if}
	{#if u.offerWhenIdle}{@render later()}{/if}
	{#if u.offerStop}{@render stopNow()}{/if}
	{#if u.offerCancel}<button type="button" class="phone-sheet-row" disabled={u.pending} onclick={() => u.cancelRestart()}>Cancel schedule</button>{/if}
	{#if !u.locked && !u.offerCancel}{@render quiet('Not now', u.closePanel)}{/if}
{:else if u.panel?.kind === 'installer'}
	<div class="about">
		<p>This update cannot finish inside the app. Run the latest installer to finish it.{u.dataKept ? ` ${DATA_KEPT}` : ''}</p>
		{#each u.installer as { worker } (worker.device_id)}
			<h3>{updateName(worker, workers)}</h3>
			{#if worker.error || worker.message}<p>{worker.error || worker.message}</p>{/if}
		{/each}
	</div>
	<a class="phone-sheet-row" href={INSTALLER_URL} target="_blank" rel="noopener noreferrer" onclick={u.closePanel}>{INSTALLER_ACTION}</a>
	{#if others}
		<button type="button" class="phone-sheet-row" disabled={off} onclick={() => { u.closePanel(); others.run?.(); }}><span class="grow">{others.label}{#if others.scope}<small>{others.scope}</small>{/if}</span></button>
	{/if}
	<!-- The one row that would check is this step, so the check is here. -->
	{@render check(off)}
{:else if u.panel?.kind === 'outcome' && u.operation}
	<div class="about">
		{#each refusedWorkers(u.operation) as worker, i (worker.device_id ?? i)}<h3>{updateName(worker, workers)}</h3><p>{worker.reason}</p>{/each}
	</div>
	{@render quiet('Close', u.closeOutcome)}
{/if}

<style>
	.about { padding-bottom: 8px; font-size: 15px; line-height: 21px; color: var(--muted-foreground); overflow-wrap: anywhere; }
	p, h3 { margin: 0; }
	p + p, ul + p { margin-top: 4px; }
	h3 { margin-top: 12px; font-size: 15px; font-weight: 600; color: var(--foreground); }
	h3:first-child { margin-top: 0; }
	ul { margin: 6px 0 0; padding: 0; list-style: none; }
	li { color: var(--foreground); }
	li + li { margin-top: 8px; }
	li small { display: block; font-size: 15px; color: var(--muted-foreground); }
	.changed { margin-top: 12px; color: var(--foreground); }
	.quiet { color: var(--muted-foreground); }
</style>
