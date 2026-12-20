<script lang="ts">
	import { GitBranch } from 'lucide-svelte';
	import { FORBIDDEN_TEXT } from '$lib/settings/access.svelte';
	import DetailPane from '../shell/DetailPane.svelte';
	import EmptyDetail from '../shell/EmptyDetail.svelte';
	import RowGroup from '../rows/RowGroup.svelte';
	import SettingRow from '../rows/SettingRow.svelte';
	import TextField from '../rows/TextField.svelte';
	import ValueText from '../rows/ValueText.svelte';
	import InlineBanner from '../rows/InlineBanner.svelte';
	import type { GitSettingsFlow } from './git-settings.svelte';

	let { flow }: { flow: GitSettingsFlow } = $props();
	const git = $derived(flow.settings);
	const changed = $derived(flow.name.trim() !== git?.name || flow.email.trim() !== git?.email);
	let server = $state('');
	let username = $state('');
	let token = $state('');

	async function connect() {
		const saving = flow.run({ action: 'connect', server, username, token });
		token = '';
		await saving;
		if (flow.settings?.server) server = username = '';
	}
</script>

{#if flow.forbidden}
	<EmptyDetail icon={GitBranch} title="Git" message={FORBIDDEN_TEXT} />
{:else}
	<DetailPane
		name="Git"
		icon={GitBranch}
		badge="This worker"
		subtitle={git?.version ?? 'Local Git and HTTPS access'}
		status={git?.version ? 'ok' : git ? 'warn' : 'standby'}
		statusText={git?.version ? 'Installed' : flow.summary}
		danger={[
			...(git?.server ? [{
				label: 'Disconnect Git server', hint: 'Forget the saved credentials on this worker.',
				button: 'Disconnect', question: `Forget credentials for ${git.server}?`,
				onConfirm: () => flow.run({ action: 'disconnect' }), disabled: flow.busy
			}] : []),
			...(git?.managed ? [{
				label: 'Reset commit identity', hint: 'Remove only the name and email set here.',
				button: 'Reset', question: 'Restore the previous Git defaults?',
				onConfirm: () => flow.run({ action: 'reset' }), disabled: flow.busy
			}] : [])
		]}
	>
		{#snippet banner()}
			{#if flow.error || (git && !git.version)}
				<InlineBanner tone="warn">
					<span role="alert">{flow.error || 'Install Git on this worker, then check again.'}</span>
					{#snippet actions()}
						{#if !git?.version}
							<button type="button" class="st-btn sm" disabled={flow.busy} onclick={() => flow.run()}>Check again</button>
						{/if}
					{/snippet}
				</InlineBanner>
			{/if}
		{/snippet}
		{#if git?.version}
			<RowGroup title="Commit identity">
				<SettingRow label="Name" stackOnPhone>
					<TextField bind:value={flow.name} disabled={flow.busy} maxlength={255} />
				</SettingRow>
				<SettingRow label="Email" stackOnPhone>
					<TextField type="email" bind:value={flow.email} disabled={flow.busy} maxlength={255} />
				</SettingRow>
				<SettingRow label="Global Git defaults" hint="Applies to all Git tools for this worker’s user. Repository settings take precedence." wrapHint>
					<button type="button" class="st-btn primary" onclick={() => flow.run({ action: 'identity', name: flow.name, email: flow.email })}
						disabled={flow.busy || !changed || !flow.name.trim() || !flow.email.trim()}>
						{git.managed && !changed ? 'Saved' : 'Save identity'}
					</button>
				</SettingRow>
			</RowGroup>
		{/if}
		{#if git?.server}
			<RowGroup title="HTTPS access">
				<SettingRow label="Server"><ValueText value={git.server} mono /></SettingRow>
				<SettingRow label="Username"><ValueText value={git.username} /></SettingRow>
				<SettingRow label="Credentials saved" hint="Paste a clone URL in Add project. Git checks access when you clone, fetch or push." wrapHint />
			</RowGroup>
		{:else if git?.version}
			<RowGroup title="HTTPS access">
				<SettingRow label="Git server" hint="For other hosts, without GitHub or GitLab." stackOnPhone wrapHint>
					<TextField mono placeholder="https://git.example.com" bind:value={server} disabled={flow.busy} />
				</SettingRow>
				<SettingRow label="Username" stackOnPhone>
					<TextField bind:value={username} disabled={flow.busy} />
				</SettingRow>
				<SettingRow label="Access token or password" stackOnPhone>
					<TextField type="password" autocomplete="new-password" bind:value={token} disabled={flow.busy} />
				</SettingRow>
				<SettingRow label="Clone, fetch and push" hint="Stores credentials on this worker for all repositories on this server. Git checks access on first use." wrapHint>
					<button type="button" class="st-btn primary" onclick={connect}
						disabled={flow.busy || !server.trim() || !username.trim() || !token.trim()}>Save credentials</button>
				</SettingRow>
			</RowGroup>
		{/if}
	</DetailPane>
{/if}
