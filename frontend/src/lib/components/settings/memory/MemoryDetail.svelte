<script lang="ts">
	/**
	 * One memory, or a new one (`NEW_MEMORY`). What every chat is told has a
	 * choice of models instead of a when-line; what was just learned can be
	 * undone, and nothing asks to be kept or approved. Text, when-line and (for a rule about a command, file
	 * or tool) its one-line summary stay in the form until Save. A save
	 * or delete is checked against the version the form was opened from, so a
	 * newer version is never overwritten and the draft is never lost to one.
	 */
	import { flashSaved } from '$lib/settings/save-status.svelte';
	import { settingsNav } from '$lib/settings/navigation.svelte';
	import DetailPane from '../shell/DetailPane.svelte';
	import RowGroup from '../rows/RowGroup.svelte';
	import SettingRow from '../rows/SettingRow.svelte';
	import SelectField from '../rows/SelectField.svelte';
	import TextField from '../rows/TextField.svelte';
	import InlineBanner from '../rows/InlineBanner.svelte';
	import { NEW_MEMORY, agoText, compact, dateText, savedByText, type MemoryModel } from './memory-model.svelte';

	interface Props {
		model: MemoryModel;
		id: string;
	}

	let { model, id }: Props = $props();

	const CATEGORY = 'memory' as const;
	const uid = $props.id();
	// Forms are created outside rendering; the collection keys this component by id.
	// svelte-ignore state_referenced_locally
	model.ensure(id);

	// svelte-ignore state_referenced_locally
	const adding = id === NEW_MEMORY;
	const item = $derived(model.item(id));
	const everyChat = $derived(model.everyChat(id));
	const textChars = $derived(everyChat ? (model.limits.rule_chars ?? 300) : model.limits.text_chars);
	const form = $derived(model.forms[id]);
	const dirty = $derived(model.dirty(id));
	const locked = $derived(model.locked === id);
	const saving = $derived(model.saving === id);
	const problems = $derived(model.problems(id));
	const error = $derived(model.errors[id]);
	const remote = $derived(model.remote[id]);
	const textLength = $derived(compact(form?.text ?? '').length);
	const whenLength = $derived(compact(form?.when ?? '').length);
	const summaryLength = $derived(compact(form?.summary ?? '').length);
	const summaryChars = $derived(model.limits.summary_chars ?? 140);
	// A rule about a command, file or tool, or one that already has a summary.
	const showSummary = $derived(!!item?.act_time || !!form?.base.summary);

	const status = $derived.by(() => {
		if (adding) return { tone: 'off', text: 'Not saved' } as const;
		if (dirty) return { tone: 'warn', text: 'Unsaved changes' } as const;
		if (item?.status === 'archived') return { tone: 'off', text: 'Archived' } as const;
		return { tone: 'ok', text: 'Active' } as const;
	});

	const subtitle = $derived(
		item
			? [
					item.rule && item.scope !== 'global' ? 'Every chat in this project is told this' : item.rule || item.always ? 'Every chat is told this' : '',
					item.this_worker_only ? 'Only on this worker' : ''
				]
					.filter(Boolean)
					.join(' · ')
			: adding
				? 'Agents use it from the next chat'
				: ''
	);

	function lastUsed(uses: number, at: number | null): string {
		if (!uses && !at) return 'Never';
		const times = `${uses.toLocaleString()} ${uses === 1 ? 'time' : 'times'}`;
		const ago = agoText(at);
		return ago ? `${ago}, ${times}` : times;
	}

	const notes = $derived.by(() => {
		if (!item) return [];
		const lines: string[] = [];
		if (item.status === 'archived') lines.push('This memory is archived, so agents aren’t using it. Restore it to use it again.');
		if (item.permission) lines.push('A lasting permission you gave, in your own words. To end it, tell an agent or delete it here.');
		if (item.tier === 'agent') lines.push('An agent saved this. If you edit it, it’s yours and stays as you wrote it.');
		if (item.tier === 'learned') lines.push('Learned from one of your chats. It keeps itself up to date, so there’s nothing to do here. If you edit it, it’s yours and stays as you wrote it.');
		if (item.status === 'active' && item.expires_at) lines.push(`Archived on its own if it isn’t needed by ${dateText(item.expires_at)}.`);
		return lines;
	});

	async function save() {
		const saved = await model.save(id);
		if (!saved) return;
		if (saved !== id) settingsNav.replaceItem(saved, CATEGORY);
		flashSaved();
	}

	async function undo() {
		const done = await model.undo(id);
		if (done === 'deleted') settingsNav.clearSelection(CATEGORY);
		else if (done) flashSaved();
	}

	async function remove() {
		if (!(await model.remove(id))) return;
		// On a phone this also takes the detail's Back step back, so Back can't reopen a deleted memory.
		settingsNav.clearSelection(CATEGORY);
	}
</script>

{#if form}
	<div class="mem-detail">
		<DetailPane
			name={adding ? 'New memory' : 'Memory'}
			status={status.tone}
			statusText={status.text}
			badge={item?.scope_label}
			{subtitle}
			category={CATEGORY}
			item={id}
			phonePrimary="inline"
			facts={item
				? [
						{ label: 'Saved by', value: savedByText(item) },
						{ label: 'Project', value: item.scope_label },
						...(item.rule ? [{ label: 'Models', value: item.rule.applies_label }] : []),
						{ label: 'Created', value: dateText(item.created_at) || 'Unknown' },
						{ label: 'Last used', value: lastUsed(item.uses, item.last_recalled_at) }
					]
				: []}
			danger={item
				? [
						{
							label: 'Delete this memory',
							hint: 'Removed on all your workers',
							button: 'Delete',
							question: 'Delete this permanently on all your workers? Agents won’t be able to save this same fact again. Past chats are not erased.',
							onConfirm: remove
						}
					]
				: []}
		>
			{#snippet primary()}
				{#if dirty && !settingsNav.stacked}
					<button type="button" class="st-btn ghost" disabled={saving} onclick={() => model.discard(id)}>Discard</button>
				{/if}
				{#if !item?.permission}
					<button type="button" class="st-btn primary" disabled={!model.canSave(id)} onclick={save}>
						{saving ? 'Saving…' : adding ? 'Add' : item?.status === 'archived' && !dirty ? 'Restore' : 'Save'}
					</button>
				{/if}
			{/snippet}
			{#snippet banner()}
				{#if remote === 'deleted'}
					<InlineBanner tone="warn">This memory was deleted elsewhere, so these edits can’t be saved. Copy anything you want to keep.</InlineBanner>
				{:else if remote === 'changed' && !error}
					<InlineBanner tone="warn">
						Changed elsewhere, your edits kept
						{#snippet actions()}
							<button type="button" class="st-btn sm" onclick={() => model.loadLatest(id)}>Load latest</button>
						{/snippet}
					</InlineBanner>
				{/if}
				{#if item?.new}
					<InlineBanner tone="info">
						{#if item.moved_from}
							Moved from {item.moved_from} to {item.scope_label}.
						{:else}
							{item.previous_text ? 'Updated from your chats' : 'Learned from your chats'} {agoText(item.updated_at)}.
						{/if}
						{#snippet actions()}
							<button type="button" class="st-btn sm" disabled={saving || dirty} onclick={undo}>Undo</button>
						{/snippet}
					</InlineBanner>
				{/if}
				{#if error}
					<InlineBanner tone="warn">
						<span role="alert">{error.message}{error.conflict ? ' Your edits are still here; loading the latest version replaces them.' : ''}</span>
						{#snippet actions()}
							{#if error.conflict}
								<button type="button" class="st-btn sm" onclick={() => model.loadLatest(id)}>Load latest</button>
							{/if}
						{/snippet}
					</InlineBanner>
				{/if}
			{/snippet}
			{#snippet children()}
				<RowGroup title="Memory">
					<SettingRow label="What to remember">
						{#snippet expanded()}
							<textarea
								class="st-area mem-text"
								aria-label="What to remember"
								readonly={item?.permission || locked}
								placeholder="For example: when a test fails, read the whole log before retrying"
								aria-invalid={problems.text ? 'true' : undefined}
								aria-describedby="{uid}-text"
								bind:value={form.text}
							></textarea>
							<div class="mem-foot" id="{uid}-text">
								<span class="mem-problem" role={problems.text ? 'alert' : undefined}>{dirty ? (problems.text ?? '') : ''}</span>
								{#if !item?.permission}
									<span class="mem-count" class:over={textLength > textChars}>{textLength.toLocaleString()} / {textChars.toLocaleString()}</span>
								{/if}
							</div>
						{/snippet}
					</SettingRow>
					{#if adding || (!item?.rule && !item?.permission)}
					<SettingRow label="When this applies" hint={adding ? 'Leave empty to tell every chat' : 'When agents should load this memory'}>
						{#snippet expanded()}
							<TextField
								bind:value={form.when}
								label="When this applies"
								disabled={locked}
								placeholder="For example: when writing release notes"
								width="full"
								invalid={!!problems.when}
								errorId="{uid}-when"
							/>
							<div class="mem-foot" id="{uid}-when">
								<span class="mem-problem" role={problems.when ? 'alert' : undefined}>{dirty ? (problems.when ?? '') : ''}</span>
								<span class="mem-count" class:over={whenLength > model.limits.when_chars}>{whenLength.toLocaleString()} / {model.limits.when_chars.toLocaleString()}</span>
							</div>
						{/snippet}
					</SettingRow>
					{/if}
					{#if everyChat}
						<SettingRow label="Models" hint="Every model, or one model family">
							<SelectField label="Models" value={form.appliesTo} options={model.models} width={200} disabled={locked} onchange={(v) => (form.appliesTo = v)} />
						</SettingRow>
					{/if}
					{#if item?.new && item.previous_text}
						<SettingRow label="Before this update" hint={item.previous_text} wrapHint />
					{/if}
					{#if showSummary}
						<SettingRow label="Rule before acting" hint="One line agents read before running the command or editing the file">
							{#snippet expanded()}
								<TextField
									bind:value={form.summary}
									label="Rule before acting"
									disabled={locked}
									placeholder={item?.derived_summary || 'For example: not while CI is still running; wait for green first'}
									width="full"
									invalid={!!problems.summary}
									errorId="{uid}-summary"
								/>
								<div class="mem-foot" id="{uid}-summary">
									{#if dirty && problems.summary}
										<span class="mem-problem" role="alert">{problems.summary}</span>
									{:else if !dirty && !form.summary && item?.derived_summary}
										<span class="mem-derived">Taken from the first sentence until you write one.</span>
									{/if}
									<span class="mem-count" class:over={summaryLength > summaryChars}>{summaryLength.toLocaleString()} / {summaryChars.toLocaleString()}</span>
								</div>
							{/snippet}
						</SettingRow>
					{/if}
				</RowGroup>
				{#if dirty && settingsNav.stacked}
					<!-- In the phone header this button would wrap the title and move the box being typed in. -->
					<div class="mem-discard">
						<button type="button" class="st-btn ghost" disabled={saving} onclick={() => model.discard(id)}>Discard</button>
					</div>
				{/if}
				{#if notes.length}
					<!-- Below the form: saving clears these, and that must not move the box being typed in. -->
					<div class="mem-notes"><InlineBanner tone="info" compact>{notes.join(' ')}</InlineBanner></div>
				{/if}
			{/snippet}
		</DetailPane>
	</div>
{/if}

<style>
	:global(.settings-shell) textarea.st-area.mem-text {
		min-height: 120px;
		max-height: 420px;
		field-sizing: content;
		overflow-wrap: anywhere;
	}
	.mem-notes {
		margin-top: 8px;
	}
	.mem-discard {
		display: flex;
		justify-content: flex-end;
		margin-top: 8px;
	}
	.mem-foot {
		display: flex;
		justify-content: space-between;
		gap: 12px;
		margin-top: 6px;
		font-size: 12px;
		color: var(--st-mfg);
	}
	.mem-problem {
		color: var(--st-destructive);
		min-width: 0;
	}
	.mem-derived {
		min-width: 0;
	}
	.mem-count {
		margin-left: auto;
		white-space: nowrap;
		font-variant-numeric: tabular-nums;
	}
	.mem-count.over {
		color: var(--st-destructive);
		font-weight: 500;
	}
	/* "Learned automatically" must read in full in the narrow two-pane strip. */
	.mem-detail :global(.st-facts dd) {
		white-space: normal;
		text-overflow: clip;
		overflow-wrap: anywhere;
	}
	/* A long project name truncates; the Project fact shows it in full. */
	.mem-detail :global(.st-dhn .badge) {
		display: block;
		max-width: 100%;
		overflow: hidden;
		text-overflow: ellipsis;
	}
	/* The delete question is a full sentence; let it wrap. */
	.mem-detail :global(.st-ask) {
		white-space: normal;
		text-align: right;
	}
	@media (max-width: 600px) {
		.mem-detail :global(.st-ask) {
			text-align: left;
		}
	}
</style>
