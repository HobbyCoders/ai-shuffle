<script lang="ts">
	/**
	 * Integrations: Git, GitHub (the worker's gh sign-in), GitLab (a personal
	 * access token) and API users for connectors. "Add API user" adds one draft row; the key shows once after
	 * Create or Rotate.
	 */
	import { onDestroy, onMount } from 'svelte';
	import { Bot, GitBranch, Github, Gitlab, Plug, Puzzle } from 'lucide-svelte';
	import { watchResources } from '$lib/services/watch-resources';
	import { settingsNav } from '$lib/settings/navigation.svelte';
	import { FORBIDDEN_TEXT } from '$lib/settings/access.svelte';
	import { setApiUserSearchItems } from '$lib/settings/entries/integrations';
	import CollectionPage from '../shell/CollectionPage.svelte';
	import EmptyDetail from '../shell/EmptyDetail.svelte';
	import ListItem from '../rows/ListItem.svelte';
	import RowGroup from '../rows/RowGroup.svelte';
	import InlineBanner from '../rows/InlineBanner.svelte';
	import GitDetail from './GitDetail.svelte';
	import { GitSettingsFlow } from './git-settings.svelte';
	import GitHubDetail from './GitHubDetail.svelte';
	import GitLabDetail from './GitLabDetail.svelte';
	import ApiUserDetail from './ApiUserDetail.svelte';
	import { GitHubAuthFlow } from './github-auth.svelte';
	import { GitLabAuthFlow } from './gitlab-auth.svelte';
	import { ApiUsersModel, DRAFT_ID } from './api-users.svelte';

	const CATEGORY = 'integrations' as const;
	const model = new ApiUsersModel();
	const git = new GitSettingsFlow();
	const github = new GitHubAuthFlow();
	const gitlab = new GitLabAuthFlow();
	let filter = $state('');

	onMount(() => {
		void model.load();
		void git.run();
		void github.load();
		void gitlab.load();
	});
	onDestroy(() => {
		github.dispose();
		gitlab.dispose();
		model.dispose();
	});
	watchResources(['api_users', 'settings', 'agents', 'projects'], () => model.load());

	$effect(() => setApiUserSearchItems(model.users));

	const selected = $derived(settingsNav.selectedItem(CATEGORY));
	const q = $derived(filter.trim().toLowerCase());
	const matches = (...parts: (string | null | undefined)[]) =>
		!q || parts.filter(Boolean).join(' ').toLowerCase().includes(q);

	const githubSummary = $derived(
		github.forbidden
			? FORBIDDEN_TEXT
			: github.authenticated === null
				? 'Checking'
				: github.authenticated
					? github.user
						? `@${github.user}`
						: 'Connected'
					: 'Not connected'
	);
	const gitlabSummary = $derived(
		gitlab.forbidden
			? FORBIDDEN_TEXT
			: gitlab.authenticated === null
				? 'Checking'
				: gitlab.authenticated
					? gitlab.warning
						? 'Needs attention'
						: gitlab.user
							? `@${gitlab.user}`
							: 'Connected'
					: 'Not connected'
	);
	const userRows = $derived(
		model.users.map((u) => {
			// No assignments means unrestricted (every agent), not "0 agents";
			// a key assigned only removed agents stays restricted and reads 0.
			const agents = model.existingProfileCount(u.profile_ids);
			const reach = u.profile_ids?.length ? `${agents} agent${agents === 1 ? '' : 's'}` : 'all agents';
			return {
				id: u.id,
				name: u.name,
				status: !model.fresh ? undefined : u.is_active ? ('ok' as const) : ('off' as const),
				summary: !model.fresh ? 'Checking' : u.is_active ? `${u.model || 'Agent default'}, ${reach}` : 'Disabled'
			};
		})
	);
	const shownUsers = $derived(userRows.filter((r) => matches(r.name, r.summary, 'api users')));
	const showDraft = $derived(model.draft !== null && matches(model.draft.name || 'New API user', 'api users'));
	const gitSummary = $derived(git.forbidden ? FORBIDDEN_TEXT : git.summary);
	const showGit = $derived(matches('Git', gitSummary, 'accounts commit identity https server'));
	const showGithub = $derived(matches('GitHub', githubSummary, 'accounts'));
	const showGitlab = $derived(matches('GitLab', gitlabSummary, 'accounts'));

	function add() {
		const id = model.addDraft();
		settingsNav.setTab(CATEGORY, id, 'Overview');
		settingsNav.selectItem(id, CATEGORY);
	}
</script>

<CollectionPage
	category={CATEGORY}
	count={3 + model.users.length}
	addLabel="Add API user"
 filterPlaceholder={3 + model.users.length + Number(!!model.draft) > 6 ? 'Filter integrations' : null}
	onAdd={add}
	addDisabled={model.forbidden}
	bind:filter
>
	{#snippet list()}
		<!-- App connections (Slack, Gmail, Discord...) live under Plugins > Apps;
		     this page is Git, GitHub, GitLab and keys for outside callers. Point there. -->
		<InlineBanner tone="info" icon={Puzzle}>
			Connected apps such as Slack, Gmail and Discord are set up in Plugins.
			{#snippet actions()}<button type="button" class="st-btn sm" onclick={() => settingsNav.go({ category: 'plugins' })}
					>Open Plugins</button
				>{/snippet}
		</InlineBanner>
		{#if showGit || showGithub || showGitlab}
			<RowGroup title="Accounts">
			{#if showGit}
				<ListItem id="git" name="Git" icon={GitBranch} category={CATEGORY}
					status={git.settings?.version ? 'ok' : 'off'} summary={gitSummary} />
			{/if}
			{#if showGithub}
				<ListItem
					id="github"
					name="GitHub"
					icon={Github}
					category={CATEGORY}
					status={github.authenticated ? 'ok' : 'off'}
					summary={githubSummary}
				/>
			{/if}
			{#if showGitlab}
				<ListItem
					id="gitlab"
					name="GitLab"
					icon={Gitlab}
					category={CATEGORY}
					status={gitlab.authenticated ? (gitlab.warning ? 'warn' : 'ok') : 'off'}
					summary={gitlabSummary}
				/>
			{/if}
   </RowGroup>
		{/if}
		<div data-setting-anchor="integrations.apiUsers">
			<RowGroup title="API users">
			{#if model.error === 'Failed to load data'}
				<InlineBanner tone="warn">
					<span role="alert">Could not load API users</span>
					{#snippet actions()}
						<button type="button" class="st-btn sm" onclick={() => model.load()}>Retry</button>
					{/snippet}
				</InlineBanner>
			{/if}
			{#if showDraft && model.draft}
				<ListItem
					id={DRAFT_ID}
					name={model.draft.name.trim() || 'New API user'}
					icon={Bot}
					category={CATEGORY}
					status="busy"
					summary="Not created yet"
				/>
			{/if}
			{#each shownUsers as row (row.id)}
				<ListItem
					id={row.id}
					name={row.name}
					icon={Bot}
					category={CATEGORY}
					status={row.status}
					summary={row.summary}
				/>
			{/each}
			{#if model.forbidden}
				<p class="st-empty">{FORBIDDEN_TEXT}</p>
			{:else if model.loading && !model.users.length}
				<p class="st-empty" role="status">Loading API users…</p>
			{:else if model.users.length === 0 && !model.draft}
				<p class="st-empty">No API users yet.</p>
			{:else if q && shownUsers.length === 0 && !showDraft}
				<EmptyDetail message="Nothing matches." actionLabel="Clear" onAction={() => filter = ''} />
			{/if}
   </RowGroup>
		</div>
	{/snippet}
	{#snippet detail()}
		{#if selected === 'git'}
			<GitDetail flow={git} />
		{:else if selected === 'github'}
			<GitHubDetail flow={github} />
		{:else if selected === 'gitlab'}
			<GitLabDetail flow={gitlab} />
		{:else if selected === DRAFT_ID && model.draft}
			<ApiUserDetail {model} id={DRAFT_ID} />
		{:else if selected && selected !== DRAFT_ID && !model.fresh && !model.error && !model.forbidden}
			<EmptyDetail icon={Plug} message="Loading API users…" />
		{:else if selected && model.userById(selected)}
			<ApiUserDetail {model} id={selected} />
		{:else if selected && selected !== DRAFT_ID && !model.loading}
			<EmptyDetail icon={Plug} title="Not found" message="This API user was deleted." />
		{:else}
			<EmptyDetail icon={Plug} message="Select Git, GitHub, GitLab or an API user." idle />
		{/if}
	{/snippet}
</CollectionPage>
