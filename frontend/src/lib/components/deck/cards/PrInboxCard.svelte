<script lang="ts">
	/**
	 * PrInboxCard — pull requests across every project, in one list.
	 *
	 * The server resolves each project's GitHub origin, folds projects that
	 * share a repository, and lists each repository's pull requests with their
	 * review and check state. State is a server filter (gh's --state); Review,
	 * Checks and Project filter the loaded list here. Projects the server could
	 * not read are listed under the results, with why.
	 */
	import StateIcon from '$lib/components/ui/StateIcon.svelte';
	import StateLine from '$lib/components/ui/StateLine.svelte';
	import { platform } from '$lib/stores/platform.svelte';
	import { sidePanel } from '$lib/stores/view-panel.svelte';
	import { onMount } from 'svelte';
	import { GitPullRequest, GitPullRequestDraft, GitMerge, GitPullRequestClosed, RefreshCw, ListFilter, Check, X, MessageSquare, ExternalLink, Eye } from 'lucide-svelte';
	import { prWatches, watchKey, watchSummary } from '$lib/stores/pr-watches.svelte';
	import { ViewShell, ViewPanel, PanelIconButton, ListItem, Segmented, SettingRow, SelectField, Switch, DetailPane, EmptyDetail, InlineBanner } from '$lib/components/layout/view';
	import PanelField from '$lib/components/layout/view/PanelField.svelte';
	import { groups, projectSelectGroups } from '$lib/stores/groups.svelte';
	import SidebarSheet from '$lib/components/layout/sidebar/SidebarSheet.svelte';
	import { getPullRequestInbox, type InboxPullRequest, type PullRequestInbox } from '$lib/api/github';
	import {
		activityAge,
		CHECKS_LABELS,
		DEFAULT_FILTERS,
		filterInbox,
		inboxProjects,
		prStanding,
		REVIEW_LABELS,
		STATE_OPTIONS,
		type InboxFilters,
		type ServerState
	} from './pr-inbox';
	import { closeOnPhoneBack } from '$lib/navigation/close-on-back.svelte';

	let serverState = $state<ServerState>('open');
	let filters = $state<InboxFilters>({ ...DEFAULT_FILTERS });
	let inbox = $state<PullRequestInbox | null>(null);
	let loading = $state(true);
	let error = $state<string | null>(null);
	let now = $state(Date.now());
	let request = 0;

	const projects = $derived(inbox ? inboxProjects(inbox.items) : []);
	const shown = $derived(inbox ? filterInbox(inbox.items, filters) : []);
	/** The desktop's rows: what is done waiting first, newest first within that. */
	const rows = $derived(shown.map((pr) => ({ pr, stands: prStanding(pr) })).sort((a, b) => a.stands.order - b.stands.order));
	const facts = $derived.by(() => {
		if (!inbox) return '';
		const count = `${shown.length} ${serverState === 'all' ? (shown.length === 1 ? 'pull request' : 'pull requests') : serverState}`;
		const checked = (checks: string) => shown.filter((pr) => pr.state !== 'merged' && pr.state !== 'closed' && pr.checks === checks).length;
		const passed = checked('passing'), failed = checked('failing');
		return [count, passed ? `checks passed on ${passed}` : '', failed ? `checks failed on ${failed}` : ''].filter(Boolean).join(', ');
	});
	const filterCount = $derived(Number(filters.review !== 'any') + Number(filters.checks !== 'any') + Number(filters.project !== 'any') + Number(filters.hideDrafts));
 const filtered = $derived(filterCount > 0);
 let filtersOpen = $state(false);
 closeOnPhoneBack('prFilters', () => filtersOpen, () => { filtersOpen = false; });
 let stacked = $state(false);
 /** The side panel holds the states and the refresh; hidden, they come back onto the page. */
 const inPanel = $derived(platform.isDesktop && !!sidePanel.list && sidePanel.open);

	/** The desktop's filters open at their button. */
	let surface = $state<HTMLElement>();
	let filtersAt = $state<{ top: number; bottom: number; height: number; right: number } | null>(null);
	function toggleFilters(event: MouseEvent) {
		if (platform.isDesktop && surface) {
			const page = surface.getBoundingClientRect();
			const button = (event.currentTarget as HTMLElement).getBoundingClientRect();
			filtersAt = { top: button.top - page.top, bottom: button.bottom - page.top, height: page.height, right: page.right - button.right };
		}
		filtersOpen = !filtersOpen;
	}

	async function load() {
		const mine = ++request;
		loading = true;
		error = null;
		try {
			const next = await getPullRequestInbox(serverState);
			if (mine !== request) return;
			inbox = next;
			now = Date.now();
			if (filters.project !== 'any' && !next.items.some((pr) => pr.projects.some((p) => p.id === filters.project))) {
				filters.project = 'any';
			}
		} catch (e) {
			if (mine !== request) return;
			const err = e as { status?: number; detail?: string; message?: string };
			error = err.status === 401
				? 'GitHub CLI is not signed in on this server. Run gh auth login there, then refresh.'
				: err.detail || err.message || 'Could not load pull requests';
		} finally {
			if (mine === request) loading = false;
		}
	}

	function setServerState(next: ServerState) {
		if (next === serverState) return;
		serverState = next;
		void load();
	}

	function clearFilters() {
		filters = { ...DEFAULT_FILTERS };
	}

	/** Head → base when both are known, else whichever branch there is. */
	function branchLabel(pr: InboxPullRequest): string {
		return pr.head_branch && pr.base_branch ? `${pr.head_branch} → ${pr.base_branch}` : pr.head_branch || pr.base_branch || '';
	}

	/** The whole meta line, for the tooltip when the row cuts it short. */
	function metaLine(pr: InboxPullRequest): string {
		return [branchLabel(pr), `${pr.repo}#${pr.number}`, `by ${pr.author}`, pr.projects.map((p) => p.name).join(', ')].filter(Boolean).join(' · ');
	}

	function stateLabel(pr: InboxPullRequest): string {
		return pr.state === 'draft' ? 'Draft' : pr.state === 'merged' ? 'Merged' : pr.state === 'closed' ? 'Closed' : 'Open';
	}

	onMount(() => {
		void load();
		void prWatches.load(true);
	});

	function watchable(pr: InboxPullRequest): boolean {
		return pr.state === 'open' || pr.state === 'draft';
	}

	let detailOpen = $state(false);
</script>

<div bind:this={surface} class="pri-surface settings-shell" style:--filters-right={filtersAt ? `${filtersAt.right}px` : undefined} data-stacked={stacked ? '' : undefined}>
<ViewShell inheritScope label="Pull requests" contentFirst bind:stacked {detailOpen} onBack={() => detailOpen = false}>
 {#snippet panel()}
  <ViewPanel title="Pull requests" {loading}>
   {#snippet actions()}<PanelIconButton label="Refresh pull requests" icon={RefreshCw} onclick={load} disabled={loading} />{/snippet}
   <div role="group" aria-label="Pull request state">
    {#each STATE_OPTIONS as option (option.value)}
     <ListItem variant="plain" id={option.value} name={option.label} selected={serverState === option.value} onselect={() => { setServerState(option.value); detailOpen = true; }} />
    {/each}
   </div>

  </ViewPanel>
 {/snippet}
 {#snippet main()}
  {#snippet filterButton()}<button type="button" class="st-btn pri-filter" aria-label={`Filter pull requests${filterCount ? `, ${filterCount} active` : ''}`} aria-expanded={filtersOpen} onclick={toggleFilters}><ListFilter size={16} /><span>Filters</span>{#if filterCount}<span class="pri-count">{filterCount}</span>{/if}</button>{/snippet}
  {#snippet watchButton(pr: InboxPullRequest)}
		{#if watchable(pr)}
			{@const watch = prWatches.active(pr.repo, pr.number)}
			{@const key = watchKey(pr.repo, pr.number)}
			<button type="button" class="st-btn pri-watch" aria-pressed={!!watch} data-on={watch ? '' : undefined}
				disabled={!!prWatches.busy[key]}
				aria-label={watch ? `Stop watching ${pr.repo}#${pr.number}` : `Watch ${pr.repo}#${pr.number}`}
				title={prWatches.error[key] || (watch ? `Watching: ${watchSummary(watch)}. Click to stop.` : 'Watch for failed CI, reviews and conflicts, and wake the chat that opened this PR. Limits are in Settings > Usage > PR watch.')}
				onclick={() => prWatches.toggle({ repo: pr.repo, number: pr.number, url: pr.url, title: pr.title })}>
				<Eye size={14} aria-hidden="true" /><span>{watch ? (watch.needs_owner ? 'Needs you' : 'Watching') : 'Watch'}</span>
			</button>
		{/if}
  {/snippet}
  {#snippet refresh()}<button type="button" class="st-btn icon" title="Refresh pull requests" aria-label="Refresh pull requests" onclick={load} disabled={loading}><RefreshCw size={16} class={loading ? 'spin' : ''} /></button>{/snippet}
  <DetailPane width="data" contentFirst primary={platform.isDesktop && !inPanel ? refresh : undefined} name={platform.isDesktop && !inPanel ? 'Pull requests' : `${STATE_OPTIONS.find(o => o.value === serverState)?.label} pull requests`} subtitle={platform.isDesktop ? facts : `${shown.length} ${shown.length === 1 ? 'pull request' : 'pull requests'}`}>
   {#snippet heading()}
    {#if platform.isDesktop && !inPanel}<h2>Pull requests</h2>{:else}<div class="pri-heading"><h2>{STATE_OPTIONS.find(o => o.value === serverState)?.label} pull requests</h2>
    {@render filterButton()}
    </div>{/if}
   {/snippet}
   {#if stacked || (platform.isDesktop && !inPanel)}<div class="pri-toolbar"><Segmented label="Pull request state" options={STATE_OPTIONS} value={serverState} onchange={setServerState} />{#if platform.isDesktop}{@render filterButton()}{/if}</div>{/if}
   {#if error}<div role="alert"><InlineBanner tone="warn">{error}</InlineBanner></div>
   {:else if loading && !inbox}<EmptyDetail title="Loading pull requests" message="Fetching repository status…" />
   {:else if inbox}
				{#if inbox.items.length === 0}
					<div class="pri-empty">
						{inbox.repos.length === 0 ? 'No project has a GitHub remote yet.' : `No ${serverState === 'all' ? '' : `${serverState} `}pull requests.`}
					</div>
				{:else if shown.length === 0}
					<EmptyDetail title="No matching pull requests" message="No pull requests match these filters." actionLabel="Clear filters" onAction={clearFilters} />
				{:else if platform.isDesktop}
					<ul class="pri-rows" aria-label="Pull requests">
						{#each rows as { pr, stands } (`${pr.repo}#${pr.number}`)}
							{@const key = watchKey(pr.repo, pr.number)}
							<li class="pri-line" data-state={pr.state}>
								<StateLine state={stands.mark} />
								<div class="pri-main">
									<a class="pri-name" href={pr.url} target="_blank" rel="noopener noreferrer" title={pr.title}>{pr.title}</a>
									<span class="pri-detail" title={metaLine(pr)}>{pr.repo}#{pr.number}{#if branchLabel(pr)}, <span class="pri-branch">{pr.head_branch || pr.base_branch}</span>{/if}, by {pr.author}</span>
								</div>
								<span class="pri-note" class:strong={stands.strong}>{stands.note}</span>
								{@render watchButton(pr)}
								<span class="pri-when" title={new Date(pr.updated_at).toLocaleString()}>{activityAge(pr.updated_at, now)}</span>
								{#if prWatches.error[key]}<div class="pri-watch-error" role="alert">{prWatches.error[key]}</div>{/if}
							</li>
						{/each}
					</ul>
				{:else}
					<ul class="pri-list st-card" aria-label="Pull requests">
						{#each shown as pr (`${pr.repo}#${pr.number}`)}
							<li class="pri-row" data-state={pr.state}>
								<span class="pri-state" title={stateLabel(pr)} aria-label={stateLabel(pr)}>
									{#if pr.state === 'draft'}<GitPullRequestDraft size={16} />
									{:else if pr.state === 'merged'}<GitMerge size={16} />
									{:else if pr.state === 'closed'}<GitPullRequestClosed size={16} />
									{:else}<GitPullRequest size={16} />{/if}
								</span>
								<div class="pri-main">
									<a class="pri-title" href={pr.url} target="_blank" rel="noopener noreferrer">
										<span>{pr.title}</span><span class="pri-external"><ExternalLink size={12} aria-hidden="true" /></span>
									</a>
									<div class="pri-meta" title={metaLine(pr)}>
										{#if branchLabel(pr)}<span class="pri-branch" title={branchLabel(pr)}>{branchLabel(pr)}</span>{/if}
										<span class="pri-repo" title="{pr.repo}#{pr.number}">{pr.repo}#{pr.number}</span>
										<span class="pri-attribution"><span>by {pr.author}</span><span class="pri-projects" title={pr.projects.map((p) => p.name).join(', ')}>{pr.projects.map((p) => p.name).join(', ')}</span></span>
									</div>
									{#if prWatches.error[watchKey(pr.repo, pr.number)]}<div class="pri-watch-error" role="alert">{prWatches.error[watchKey(pr.repo, pr.number)]}</div>{/if}
								</div>
								<div class="pri-badges">
									{#if pr.review !== 'none' && REVIEW_LABELS[pr.review]}
										<span class="pri-chip" data-review={pr.review} title={REVIEW_LABELS[pr.review]} aria-label={REVIEW_LABELS[pr.review]}>
            {#if pr.review === 'approved'}<Check size={14} />{:else if pr.review === 'changes_requested'}<X size={14} />{:else}<MessageSquare size={14} />{/if}<span>{pr.review === 'review_required' ? 'Review pending' : REVIEW_LABELS[pr.review]}</span>
           </span>
									{/if}
									{#if pr.checks !== 'none' && CHECKS_LABELS[pr.checks]}
										<span class="pri-checks" data-checks={pr.checks} title={CHECKS_LABELS[pr.checks]} aria-label={CHECKS_LABELS[pr.checks]}>
											<StateIcon state={pr.checks === 'passing' ? 'done' : pr.checks === 'failing' ? 'failed' : 'active'} size={15} /><span>{pr.checks === 'passing' ? 'Checks passed' : pr.checks === 'failing' ? 'Checks failed' : 'Checks running'}</span>
										</span>
									{/if}
									<span class="pri-age" title={new Date(pr.updated_at).toLocaleString()}>{activityAge(pr.updated_at, now)}</span>
								</div>
								{@render watchButton(pr)}
							</li>
						{/each}
					</ul>
				{/if}

				{#if inbox.skipped.length > 0}
					<details class="pri-skipped">
						<summary>{inbox.skipped.length} {inbox.skipped.length === 1 ? 'project or repository' : 'projects or repositories'} not included</summary>
						<ul>
							{#each inbox.skipped as skip, i (i)}
								<li><strong>{skip.project_name ?? skip.repo ?? 'Unknown'}</strong> — {skip.reason}</li>
							{/each}
						</ul>
					</details>
				{/if}
   {/if}
  </DetailPane>
 {/snippet}
</ViewShell>
<SidebarSheet open={filtersOpen} label="Filter pull requests" phone={stacked && platform.isMobile} anchor={filtersAt} onClose={() => filtersOpen = false}>
 <div class="pri-filters">
  <h3>Filter pull requests</h3>
  <PanelField label="Review"><SelectField bind:value={filters.review} label="Review" options={[{value:'any', label:'Any'}, ...Object.entries(REVIEW_LABELS).map(([value, label]) => ({value, label}))]} /></PanelField>
  <PanelField label="Checks"><SelectField bind:value={filters.checks} label="Checks" options={[{value:'any', label:'Any'}, ...Object.entries(CHECKS_LABELS).map(([value, label]) => ({value, label}))]} /></PanelField>
  <PanelField label="Project"><SelectField bind:value={filters.project} label="Project" groups={projectSelectGroups(projects, $groups, [{value:'any', label:'All projects'}])} /></PanelField>
  {#if serverState === 'open' || serverState === 'all'}<SettingRow label="Hide drafts"><Switch bind:checked={filters.hideDrafts} label="Hide drafts" /></SettingRow>{/if}
  <div class="pri-filter-actions">{#if filtered}<button type="button" class="st-btn" onclick={clearFilters}>Clear filters</button>{/if}<button type="button" class="st-btn" onclick={() => filtersOpen = false}>Done</button></div>
 </div>
</SidebarSheet>
</div>
<style>
 .pri-surface { position: relative; display: block; height: 100%; min-height: 0; min-width: 0; }
 .pri-toolbar { display: flex; align-items: center; gap: 8px; margin-bottom: 16px; flex-wrap: wrap; }
 .pri-heading { display: flex; width: 100%; align-items: flex-start; gap: 16px; }
 .pri-heading h2 { margin: 0; font-size: 24px; font-weight: 600; letter-spacing: -.01em; line-height: 1.25; overflow-wrap: anywhere; }
 .pri-filter { margin-left: auto; flex: none; }
 .pri-count { font-variant-numeric: tabular-nums; }
 .pri-filters { color: var(--foreground); padding: 8px; }
 .pri-filters h3 { font-size: 14px; font-weight: 600; margin: 0 0 12px; }
 .pri-filter-actions { display: flex; justify-content: flex-end; gap: 8px; margin: 16px 0 8px; }
 .pri-filters :global(.panel-field) { margin-bottom: 12px; }
 .pri-list { list-style: none; padding: 0; margin: 0; overflow: hidden; }
 .pri-row { display: flex; align-items: center; gap: 12px; padding: 14px 16px; border-bottom: 1px solid var(--st-border); }
 .pri-row:last-child { border-bottom: 0; }
 .pri-state { flex: none; color: var(--st-success); }
 .pri-row[data-state='draft'] .pri-state { color: var(--st-mfg); }
 .pri-row[data-state='merged'] .pri-state { color: var(--chart-3, var(--st-mfg)); }
 .pri-row[data-state='closed'] .pri-state { color: var(--st-destructive); }
 .pri-main { flex: 1; min-width: 0; }
 .pri-title { display: grid; grid-template-columns: minmax(0, 1fr) 20px; align-items: start; gap: 6px; width: fit-content; max-width: 100%; font-size: 14px; font-weight: 500; color: var(--st-fg); overflow-wrap: anywhere; }
 .pri-external { display: flex; justify-content: center; padding-top: 3px; }
 .pri-title:hover { color: var(--st-primary); }
 /* The second line, desktop and phone alike: "branch → base · repo#142 · by
    author · projects" on ONE line, in the chat rows' second-line grey (12px,
    --subtle-foreground). The branch leads and gives way last; the repository
    path ends in an ellipsis first, then the projects, then the author. Every
    part carries its middot in a 16px seat in front; the row starts 16px early
    and clips that strip, so the line never starts with "·". */
 .pri-meta { display: flex; flex-wrap: nowrap; align-items: baseline; min-width: 0; margin-top: 4px; margin-left: -16px; clip-path: inset(0 0 0 16px); color: var(--subtle-foreground); font-size: 12px; line-height: 16px; white-space: nowrap; }
 .pri-attribution { display: contents; }
 .pri-meta > span:not(.pri-attribution), .pri-attribution > span { display: block; min-width: 0; overflow: hidden; text-overflow: ellipsis; }
 .pri-meta > span:not(.pri-attribution)::before, .pri-attribution > span::before { content: '·' / ''; display: inline-block; width: 16px; text-align: center; font-family: var(--font-sans); }
 /* Shrink order: the repository path first, then projects, then the author;
    the branch last (and never past 70% of the line). */
 .pri-branch { flex: 0 1 auto; max-width: 70%; }
 .pri-repo { flex: 0 1000 auto; min-width: calc(16px + 4em); }
 .pri-attribution > span:first-child { flex: 0 10 auto; }
 .pri-attribution > .pri-projects { flex: 0 100 auto; }
 /* Checks running: an amber dot in the 14px icon seat, not a hollow ring that reads as "unchecked". */
 .pri-branch { font-family: var(--st-mono); }
 .pri-badges { display: flex; align-items: center; justify-content: flex-end; flex-wrap: wrap; gap: 8px; color: var(--st-mfg); font-size: 12px; }
 .pri-chip, .pri-checks { display: inline-flex; align-items: center; gap: 5px; color: var(--st-mfg); white-space: nowrap; }
 .pri-age { font-variant-numeric: tabular-nums; }
 /* Watch: a quiet outline button; filled with the primary tint while on. */
 .pri-watch { flex: none; display: inline-flex; align-items: center; gap: 5px; font-size: 12px; }
 .pri-watch-error { margin-top: 4px; color: var(--st-destructive); font-size: 12px; }
 .pri-watch[data-on] { color: var(--st-primary); border-color: color-mix(in srgb, var(--st-primary) 45%, transparent); background: color-mix(in srgb, var(--st-primary) 10%, transparent); }
 .pri-empty { padding: 48px 0; color: var(--st-mfg); display: grid; justify-items: center; gap: 16px; text-align: center; }
 .pri-skipped { margin-top: 24px; color: var(--st-mfg); font-size: 13px; }
 .pri-skipped summary { cursor: pointer; }
 @media (max-width:600px) { .pri-toolbar :global(.st-seg button) { min-height: 44px; padding-inline: 10px; } .pri-filter { min-height: 44px; } .pri-filter-actions button { min-height: 44px; }}
 /* Phone card: title; the same one meta line; status on one line. */
 @media (max-width: 600px) {
  .pri-row { display: grid; grid-template-columns: 16px minmax(0, 1fr); column-gap: 12px; row-gap: 6px; align-items: start; }
  .pri-state { padding-top: 2px; }
  .pri-title { width: 100%; }
  .pri-badges { grid-column: 2; flex-wrap: nowrap; justify-content: flex-start; min-width: 0; overflow: hidden; }
  .pri-chip, .pri-checks { min-width: 0; }
  .pri-chip > span, .pri-checks > span:last-child { overflow: hidden; text-overflow: ellipsis; }
  .pri-watch { grid-column: 2; justify-self: start; min-height: 44px; }
 }
 .pri-surface > :global(.sheet.popover) { right: var(--filters-right, 12px); left: auto; transform-origin: 100% 0; }
 /* The desktop page's rows: a mark, a name with its detail, how it stands, when. */
 .pri-rows { margin: 10px -16px 0; padding: 0; list-style: none; }
 .pri-line { position: relative; display: grid; grid-template-columns: 26px minmax(180px, 44%) minmax(0, 1fr) auto auto; align-items: center; column-gap: 14px; min-height: 66px; padding: 8px 16px; border-radius: 12px; }
 .pri-line:hover { background: var(--st-hover); }
 .pri-line .pri-main { display: grid; }
 .pri-name { min-width: 0; overflow: hidden; color: var(--st-fg); font-size: 17px; font-weight: 600; line-height: 24px; letter-spacing: -0.014em; text-overflow: ellipsis; white-space: nowrap; outline: none; }
 /* The whole row opens it; Watch lies above. */
 .pri-name::after { content: ''; position: absolute; inset: 0; border-radius: 12px; }
 .pri-name:focus-visible::after { outline: 2px solid var(--ring); outline-offset: -2px; }
 .pri-line .pri-watch { position: relative; z-index: 1; grid-column: 4; }
 .pri-detail { overflow: hidden; color: var(--st-mfg); font-size: 14px; line-height: 20px; text-overflow: ellipsis; white-space: nowrap; }
 .pri-detail .pri-branch { font-family: inherit; }
 .pri-note { overflow: hidden; padding-left: 14px; color: var(--st-mfg); font-size: 15px; line-height: 22px; text-overflow: ellipsis; white-space: nowrap; }
 .pri-note.strong { color: var(--st-fg); }
 .pri-when { grid-column: 5; min-width: 44px; color: var(--st-mfg); font-size: 14px; text-align: right; font-variant-numeric: tabular-nums; }
 .pri-line > .pri-watch-error { grid-column: 2 / -1; margin: 0; }
 .pri-surface :global(.spin) { animation: pri-spin 900ms linear infinite; }
 @keyframes pri-spin { to { transform: rotate(360deg); } }
 @media (prefers-reduced-motion: reduce) { .pri-surface :global(.spin) { animation: none; } }
 @container st-detail (max-width: 760px) {
  .pri-line { grid-template-columns: 26px minmax(0, 1fr) auto auto; }
  .pri-line .pri-note { grid-row: 2; grid-column: 2; padding-left: 0; }
  .pri-line .pri-watch { grid-row: 1; grid-column: 3; }
  .pri-line .pri-when { grid-row: 1; grid-column: 4; }
  .pri-line .pri-detail { display: none; }
 }
</style>
