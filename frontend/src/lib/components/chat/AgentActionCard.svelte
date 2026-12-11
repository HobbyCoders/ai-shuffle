<script lang="ts" module>
	// The post card reads its items through this one import.
	export { proposedActions } from '$lib/utils/agent-action';
</script>

<script lang="ts">
	/**
	 * AgentActionCard — one thing the owner's agent wants to send, post or
	 * delete (#2261, phase 2), inside the post that proposed it.
	 *
	 * It shows exactly what will go out (From, To, Cc, Bcc, Subject, the whole
	 * body), why, and Approve / Edit / Skip. It never expires: its state is
	 * read from the actions API (agentActions), so it still works days later,
	 * after a restart and on another device. Once decided it collapses to one
	 * line ("Sent exactly as approved, 9:41 AM") that opens to what went.
	 *
	 * Approving sends the hash of the content on screen. If the stored action
	 * changed since (`needs_card`), the card redraws with the current content
	 * and asks again instead of approving. Edit changes the body only, never a
	 * recipient, and approves against the original's hash.
	 *
	 * Things the agent may never do (pay, refund, change a password, move
	 * money) arrive handed to the owner: a hand-off card with Done and Dismiss.
	 *
	 * Every field came from the agent, which may have copied it from mail: it is
	 * shown as plain text, so no link or image in it does anything.
	 */
	import '../deck/cards/card-design-system.css';
	import { untrack } from 'svelte';
	import { Check, ChevronDown, CircleAlert, CircleHelp, CircleMinus, Clock, Hand, Mail, MessageSquare, SquareTerminal, Trash2, Zap } from 'lucide-svelte';
	import { AgentActionError, type AgentActionCard, type AgentActionDecision } from '$lib/api/owner-agent';
	import { agentActions } from '$lib/stores/agentActions.svelte';
	import {
		approveLabel,
		cardPhase,
		cardView,
		editableBodyKey,
		editedPayload,
		handedRule,
		isLongBody,
		kindLabel,
		outcomeLine,
		whenLabel,
		type ProposedAction
	} from '$lib/utils/agent-action';
	import { randomUUID } from '$lib/utils/id';

	interface Props {
		entry: ProposedAction;
		/** The post's own text: a card whose summary only repeats it does not show it again. */
		postText?: string | null;
	}

	let { entry, postText = null }: Props = $props();
	const uid = $props.id();
	/** The decision "Send again" sends for an unsure row (p2-store's settle follow-up). */
	const RESEND: AgentActionDecision = 'resend';
	const echoed = $derived(!!entry.summary && (postText ?? '').trim() === entry.summary.trim());

	const id = $derived(entry.action_id);
	$effect(() => {
		const actionId = id;
		return untrack(() => agentActions.track([actionId]));
	});

	const live = $derived(agentActions.get(id));
	// What is on screen while it waits, and the hash an approval sends: the
	// proposal, until the server says the stored version is another one.
	let shownCard = $state<AgentActionCard | null>(null);
	let shownHash = $state<string | null>(null);
	const card = $derived(shownCard ?? entry.card);
	const hash = $derived(shownHash ?? entry.payload_hash);

	const phase = $derived(live ? cardPhase(live) : null);
	const handed = $derived(phase === 'handed' || (!live && card.type === 'handoff'));
	// The answering worker could not draw the envelope (no executor for this
	// kind there): its card lists the raw payload. Same content as shown? Draw
	// the shown envelope; a different one (edited) is listed as stored.
	const liveCard = $derived(live && live.card?.type === 'unavailable' && live.payload_hash === hash ? card : live?.card);
	// Undecided: what was shown. Decided: what was (or will be) sent, edits included.
	const drawn = $derived(phase === 'waiting' || phase === 'handed' || !live ? card : liveCard);
	const view = $derived(cardView(drawn));
	// Only a session's prompt folds; an email's body is always shown whole.
	const foldable = $derived(view.layout === 'session' && isLongBody(view.body));
	let unfolded = $state(false);
	// The app's sentence about why it can't run this yet is worked out live.
	const note = $derived(phase === 'waiting' || phase === 'sending' ? cardView(live?.card).note : null);
	const outcome = $derived(live ? outcomeLine(live) : null);
	const bodyKey = $derived(live ? editableBodyKey(liveCard, live.payload) : null);
	const kind = $derived(live?.kind ?? entry.kind);
	const prepared = $derived(whenLabel(live?.created_at));

	// Unsure opens by itself: the owner needs the envelope to look for it in Sent.
	let opened = $state<boolean | null>(null);
	const expanded = $derived(opened ?? live?.status === 'unsure');
	let editing = $state(false);
	let draft = $state('');
	let busy = $state<AgentActionDecision | null>(null);
	let notice = $state<{ text: string; tone: 'warn' | 'failed' | 'quiet' } | null>(null);
	/** The last tap's request id while it got no answer: the next same tap reuses it. */
	let retry: { decision: AgentActionDecision; id: string } | null = null;

	const unreachable = $derived(!live && !agentActions.isMissing(id) ? agentActions.unavailable : null);

	function startEdit() {
		if (!live || !bodyKey) return;
		draft = String(live.payload?.[bodyKey] ?? '');
		notice = null;
		editing = true;
	}

	function redraw(action: { card: AgentActionCard; payload_hash: string }, text: string) {
		shownCard = action.card;
		shownHash = action.payload_hash;
		editing = false;
		notice = { text, tone: 'warn' };
	}

	async function decide(decision: AgentActionDecision, edit = false) {
		if (busy || !live) return;
		let edited: Record<string, unknown> | null = null;
		if (edit && bodyKey && live.payload) {
			// The edit is applied to the payload the card shows, never to another version.
			if (live.payload_hash !== hash) {
				redraw(live, 'This changed since you saw it. Check it and decide again.');
				return;
			}
			if (draft !== String(live.payload[bodyKey] ?? '')) edited = editedPayload(live.payload, bodyKey, draft);
		}
		// A tap whose request got no answer is tried again under the same id, so
		// the server answers it as the first one instead of acting twice (a
		// resend above all). An edit always goes as a new request.
		const requestId = !edited && retry?.decision === decision ? retry.id : randomUUID();
		retry = { decision, id: requestId };
		busy = decision;
		notice = null;
		try {
			await agentActions.decide(id, decision, { expectedHash: hash, editedPayload: edited, requestId });
			retry = null;
			editing = false;
			opened = null;
		} catch (error) {
			const e = error instanceof AgentActionError ? error : null;
			if (e && e.status > 0 && e.status < 500) retry = null;
			if (e?.code === 'needs_card' && e.action && e.action.status === 'waiting') {
				redraw(e.action, 'This changed since you saw it. Check it and decide again.');
			} else {
				if (e?.code === 'already_decided' || e?.code === 'needs_card') editing = false;
				notice = { text: e?.message || 'That decision could not be saved. Try again.', tone: e?.code === 'already_decided' ? 'quiet' : 'failed' };
			}
		} finally {
			busy = null;
		}
	}

	function KindIcon(k: string) {
		if (k === 'mail.trash') return Trash2;
		if (k.startsWith('mail.')) return Mail;
		if (k === 'chat.post') return MessageSquare;
		if (k === 'session.start') return SquareTerminal;
		return Zap;
	}
	const Icon = $derived(KindIcon(kind));
	const OutcomeIcon = $derived(
		outcome?.tone === 'failed' ? CircleAlert : outcome?.tone === 'warn' ? CircleHelp : outcome?.tone === 'done' ? Check : outcome?.tone === 'live' ? Clock : CircleMinus
	);
</script>

{#snippet envelope(readonly: boolean)}
	{#if view.addresses.length || view.subject}
		<dl class="env">
			{#each view.addresses as row (row.label)}
				<dt>{row.label}</dt><dd>{row.value}</dd>
			{/each}
			{#if view.subject}
				<dt>Subject</dt><dd class="subject">{view.subject}</dd>
			{/if}
		</dl>
	{/if}
	{#if view.inReplyTo}
		<p class="reply-to">In reply to {view.inReplyTo}</p>
	{/if}
	{#if view.body !== null}
		{#if editing && !readonly}
			<label class="edit">
				<span class="sr-only">Body</span>
				<textarea bind:value={draft} rows={Math.min(16, Math.max(5, draft.split('\n').length + 1))} disabled={!!busy} data-testid="action-edit-body"></textarea>
			</label>
			<p class="hint">Only the body can change. The recipients stay as shown.</p>
		{:else}
			{#if view.bodyLabel}<p class="body-label">{view.bodyLabel}</p>{/if}
			<!-- A long prompt starts folded, never cut: the whole text is in the
			     block and the button under it says how long it is. -->
			<div class="body" class:folded={foldable && !unfolded} id="{uid}-body" data-testid="action-body">{view.body}</div>
			{#if foldable}
				<button type="button" class="unfold" aria-expanded={unfolded} aria-controls="{uid}-body" onclick={() => (unfolded = !unfolded)} data-testid="action-unfold">
					{unfolded ? 'Show less' : `Show the whole ${(view.bodyLabel ?? 'text').toLowerCase()} (${view.body.length.toLocaleString()} characters)`}
				</button>
			{/if}
		{/if}
	{/if}
	{#if view.rows.length}
		<dl class="env rows">
			{#each view.rows as row, i (i)}
				<dt>{row.label}</dt><dd>{row.value}</dd>
			{/each}
		</dl>
	{/if}
{/snippet}

<section
	class="action"
	class:handed
	class:settled={!!live && phase !== 'waiting' && phase !== 'handed'}
	data-agent-action={id}
	data-action-status={live?.status ?? (agentActions.isMissing(id) ? 'missing' : 'loading')}
	data-tone={outcome?.tone ?? 'live'}
	aria-label="{kindLabel(kind)}: {entry.summary}"
>
	{#if !live}
		<!-- Until the agent's worker answers: one line, no buttons, so a card
		     decided elsewhere never offers Approve for a moment. -->
		<div class="line static">
			<span class="glyph" aria-hidden="true"><Icon size={14} /></span>
			<span class="what">{entry.summary || kindLabel(kind)}</span>
			<span class="by">{agentActions.isMissing(id) ? 'No longer on record' : unreachable ? "Can't check right now" : 'Checking…'}</span>
		</div>
		{#if unreachable}
			<p class="notice" data-tone="quiet">{unreachable}</p>
		{/if}
	{:else if phase === 'waiting' || phase === 'handed'}
		<header class="head">
			<span class="kicker">
				<span class="glyph" aria-hidden="true">{#if handed}<Hand size={14} />{:else}<Icon size={14} />{/if}</span>
				<span class="kind">{kindLabel(kind)}</span>
				{#if view.account}<span class="sep" aria-hidden="true">·</span><span class="account">{view.account}</span>{/if}
			</span>
			{#if live.code}<span class="code" title="Its code: you can also say “send {live.code}”">#{live.code}</span>{/if}
			<span class="card-badge {handed ? 'card-badge--warning' : live.status === 'unsure' ? 'card-badge--warning' : 'card-badge--primary'} badge">
				{handed ? 'Yours to do' : 'Waiting for you'}
			</span>
		</header>
		{#if !echoed}<p class="summary">{entry.summary}</p>{/if}
		{@render envelope(false)}
		{#if note}
			<p class="notice" data-tone="warn">{note}</p>
		{/if}
		{#if live.why}
			<p class="why"><span class="label">Why</span><span class="text">{live.why}</span></p>
		{/if}
		{#if handed}
			<p class="rule">{handedRule(kind)}</p>
		{/if}
		{#if prepared}
			<p class="meta">{handed ? 'Handed to you' : 'Prepared'} {prepared}</p>
		{/if}
		<div class="actions" class:editing>
			{#if handed}
				<button type="button" class="card-btn-primary approve" disabled={!!busy} onclick={() => decide('done')}>{busy === 'done' ? 'Saving…' : 'Done'}</button>
				<button type="button" class="card-btn-secondary" disabled={!!busy} onclick={() => decide('dismiss')}>{busy === 'dismiss' ? 'Saving…' : 'Dismiss'}</button>
			{:else if editing}
				<button type="button" class="card-btn-primary approve" disabled={!!busy || !draft.trim()} onclick={() => decide('approve', true)}>{busy === 'approve' ? 'Sending…' : approveLabel(kind, card)}</button>
				<button type="button" class="card-btn-secondary" disabled={!!busy} onclick={() => { editing = false; notice = null; }}>Cancel</button>
			{:else}
				<button type="button" class="card-btn-primary approve" disabled={!!busy} onclick={() => decide('approve')}>{busy === 'approve' ? 'Sending…' : approveLabel(kind, card)}</button>
				{#if bodyKey}
					<button type="button" class="card-btn-secondary" disabled={!!busy} onclick={startEdit}>Edit</button>
				{/if}
				<button type="button" class="card-btn-secondary" disabled={!!busy} onclick={() => decide('skip')}>{busy === 'skip' ? 'Skipping…' : 'Skip'}</button>
			{/if}
		</div>
		{#if notice}
			<p class="notice" data-tone={notice.tone} role="status">{notice.text}</p>
		{/if}
	{:else if outcome}
		<button type="button" class="line" aria-expanded={expanded} onclick={() => (opened = !expanded)} data-testid="action-outcome">
			<span class="glyph" aria-hidden="true"><OutcomeIcon size={14} /></span>
			<span class="outcome">{outcome.text}</span>
			{#if !echoed}<span class="what">{entry.summary}</span>{/if}
			<span class="chev" class:open={expanded} aria-hidden="true"><ChevronDown size={14} /></span>
		</button>
		{#if outcome.by}
			<p class="by-line">{outcome.by}</p>
		{/if}
		{#if expanded}
			<div class="opened">
				{@render envelope(true)}
				{#if note}
					<p class="notice" data-tone="warn">{note}</p>
				{/if}
				{#if live.why}
					<p class="why"><span class="label">Why</span><span class="text">{live.why}</span></p>
				{/if}
			</div>
		{/if}
		{#if live.status === 'unsure'}
			<!-- The owner checked Sent: settle it. Send again goes through the
			     app once more, on this card (never a second one). -->
			<div class="actions" data-testid="unsure-actions">
				<button type="button" class="card-btn-primary approve" disabled={!!busy} onclick={() => decide('done')}>{busy === 'done' ? 'Saving…' : 'It went'}</button>
				<button type="button" class="card-btn-secondary" disabled={!!busy} onclick={() => decide('dismiss')}>{busy === 'dismiss' ? 'Saving…' : "It didn't go"}</button>
				<button type="button" class="card-btn-secondary" disabled={!!busy} onclick={() => decide(RESEND)} aria-describedby="{uid}-resend">{busy === RESEND ? 'Sending…' : 'Send again'}</button>
			</div>
			<!-- A resend is a new send: nothing drops a duplicate. -->
			<p class="hint" id="{uid}-resend" data-testid="resend-warning">If the first one did go, Send again sends it a second time. Check Sent first.</p>
		{/if}
		{#if notice}
			<p class="notice" data-tone={notice.tone} role="status">{notice.text}</p>
		{/if}
	{/if}
</section>

<style>
	/* The chat's card language (ApprovalRequestCard, the Vault cards): one
	   neutral surface on the theme radius, a sentence-case badge, theme
	   buttons. A hand-off carries the hand-off card's coloured left edge. */
	.action {
		--ac-accent: var(--primary);
		container-type: inline-size;
		display: flex;
		flex-direction: column;
		gap: 6px;
		width: 100%;
		max-width: 640px;
		min-width: 0;
		margin: 8px 0 2px;
		padding: 12px;
		border: 1px solid var(--border-strong, var(--border));
		border-radius: var(--radius, 8px);
		background: var(--card);
		color: var(--card-foreground, var(--foreground));
	}
	.action.handed {
		--ac-accent: var(--warning);
		border-color: var(--border);
		border-left: 2px solid color-mix(in oklch, var(--warning) 60%, transparent);
		background:
			linear-gradient(90deg, color-mix(in oklch, var(--warning) 6%, transparent), transparent 62%),
			var(--card);
	}
	.action.settled,
	.action[data-action-status='loading'],
	.action[data-action-status='missing'] {
		padding: 6px 10px;
		gap: 2px;
		border-color: var(--border);
		background: transparent;
	}
	.action[data-tone='done'] { --ac-accent: var(--success); }
	.action[data-tone='warn'] { --ac-accent: var(--warning); }
	.action[data-tone='failed'] { --ac-accent: var(--destructive); }
	.action[data-tone='quiet'] { --ac-accent: var(--muted-foreground); }

	.head {
		display: flex;
		align-items: center;
		flex-wrap: wrap;
		gap: 4px 8px;
		min-width: 0;
	}
	.kicker {
		display: inline-flex;
		align-items: center;
		gap: 6px;
		flex: 1 1 auto;
		min-width: 0;
		font-size: 12px;
		font-weight: 500;
		color: var(--muted-foreground);
	}
	.kind, .account { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
	.sep { color: var(--subtle-foreground); }
	.glyph {
		flex: none;
		display: inline-grid;
		place-items: center;
		color: var(--ac-accent);
	}
	.code {
		flex: none;
		font-family: var(--font-mono);
		font-size: 11px;
		color: var(--subtle-foreground);
	}
	.badge { flex: none; padding: 1px 6px; }

	.summary {
		margin: 0;
		font-size: 14px;
		font-weight: 600;
		line-height: 1.4;
		overflow-wrap: anywhere;
	}

	.env {
		display: grid;
		grid-template-columns: max-content minmax(0, 1fr);
		gap: 2px 10px;
		margin: 0;
		font-size: 13px;
		line-height: 1.45;
	}
	.env dt { color: var(--muted-foreground); }
	/* pre-wrap: a field this app does not know may hold lines; keep them. */
	.env dd { margin: 0; min-width: 0; overflow-wrap: anywhere; white-space: pre-wrap; }
	.env .subject { font-weight: 500; }
	.env.rows { font-size: 12px; }
	.reply-to {
		margin: 0;
		font-size: 12px;
		color: var(--muted-foreground);
		overflow-wrap: anywhere;
	}

	/* The exact text that goes out: plain, wrapped, never scrolled sideways. */
	.body {
		margin: 2px 0;
		padding: 10px 12px;
		border-radius: var(--radius-control, 8px);
		background: var(--muted);
		font-size: 13.5px;
		line-height: 1.55;
		white-space: pre-wrap;
		overflow-wrap: anywhere;
		word-break: break-word;
	}
	.body-label {
		margin: 2px 0 0;
		font-size: 13px;
		line-height: 1.45;
		color: var(--muted-foreground);
	}
	/* About twelve lines, fading out at the bottom so it reads as more below. */
	.body.folded {
		max-height: calc(13.5px * 1.55 * 12 + 20px);
		overflow: hidden;
		-webkit-mask-image: linear-gradient(to bottom, #000 70%, transparent);
		mask-image: linear-gradient(to bottom, #000 70%, transparent);
	}
	.unfold {
		align-self: flex-start;
		margin: 0;
		padding: 2px 0;
		border: 0;
		background: none;
		color: var(--primary);
		font: inherit;
		font-size: 12.5px;
		font-weight: 500;
		cursor: pointer;
	}
	.unfold:hover { text-decoration: underline; }
	.unfold:focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; border-radius: 4px; }
	.edit textarea {
		display: block;
		width: 100%;
		margin: 2px 0;
		padding: 10px 12px;
		border: 1px solid var(--input);
		border-radius: var(--radius-control, 8px);
		background: var(--background);
		color: var(--foreground);
		font: inherit;
		font-size: 13.5px;
		line-height: 1.55;
		resize: vertical;
	}
	.edit textarea:focus-visible { outline: 2px solid var(--ring); outline-offset: 1px; }
	.hint, .meta, .rule, .by-line {
		margin: 0;
		font-size: 12px;
		line-height: 1.45;
		color: var(--muted-foreground);
	}
	.rule { color: var(--foreground); }

	.why {
		display: flex;
		gap: 8px;
		align-items: baseline;
		margin: 0;
		font-size: 12.5px;
		line-height: 1.5;
		min-width: 0;
	}
	.why .label {
		flex: none;
		font-family: var(--font-mono);
		font-size: 10px;
		letter-spacing: 0.06em;
		text-transform: uppercase;
		color: var(--subtle-foreground);
	}
	.why .text { min-width: 0; overflow-wrap: anywhere; color: var(--foreground); }

	.actions {
		display: flex;
		flex-wrap: wrap;
		gap: 8px;
		margin-top: 4px;
	}
	.actions button {
		padding: 7px 14px;
		font-size: 13px;
		border-radius: var(--radius-control, 8px);
		min-height: 36px;
	}
	.actions .approve { order: 3; margin-left: auto; }
	.actions:not(.editing) .card-btn-secondary { order: 1; }

	.notice {
		margin: 2px 0 0;
		padding: 6px 10px;
		border-radius: 6px;
		font-size: 12.5px;
		line-height: 1.45;
		overflow-wrap: anywhere;
		color: var(--foreground);
		background: color-mix(in oklch, var(--muted-foreground) 10%, transparent);
	}
	.notice[data-tone='warn'] { background: color-mix(in oklch, var(--warning) 12%, transparent); }
	.notice[data-tone='failed'] { background: color-mix(in oklch, var(--destructive) 12%, transparent); }

	/* A decided card: one line that opens to what went. */
	/* One row: a long outcome wraps inside itself, the summary truncates, and
	   the icon and chevron stay on its first line. */
	.line {
		display: flex;
		align-items: flex-start;
		gap: 8px;
		width: 100%;
		min-width: 0;
		padding: 2px 0;
		border: 0;
		background: none;
		color: inherit;
		font: inherit;
		text-align: left;
		cursor: pointer;
	}
	.line.static { cursor: default; }
	.line .glyph { flex: none; margin-top: 2px; }
	.line:focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; border-radius: 4px; }
	.outcome { flex: 0 1 auto; min-width: 0; font-size: 13px; font-weight: 500; color: var(--foreground); overflow-wrap: anywhere; }
	.what {
		flex: 1 1 12ch;
		min-width: 0;
		padding-top: 1px;
		font-size: 12.5px;
		color: var(--muted-foreground);
		overflow: hidden;
		text-overflow: ellipsis;
		white-space: nowrap;
	}
	.line .by { flex: none; padding-top: 1px; font-size: 12px; color: var(--subtle-foreground); }
	.chev { flex: none; margin-top: 2px; margin-left: auto; color: var(--muted-foreground); transition: transform 0.15s ease-out; }
	.chev.open { transform: rotate(180deg); }
	.by-line { padding-left: 22px; }
	.opened { display: flex; flex-direction: column; gap: 6px; padding: 6px 0 4px; }

	/* Phones and narrow panes: the approve button takes its own row, full
	   width, where a thumb reaches it; the others share the row under it. */
	@container (max-width: 420px) {
		.actions .approve { order: 0; flex: 1 1 100%; margin-left: 0; }
		.actions .card-btn-secondary { flex: 1 1 0; }
		/* A decided card's summary gets its own line under the outcome
		   instead of a few truncated letters beside it. */
		.line { flex-wrap: wrap; row-gap: 0; }
		.outcome { flex: 1 1 0; }
		.what { order: 5; flex: 1 1 100%; padding-left: 22px; }
	}

	@media (prefers-reduced-motion: reduce) {
		.chev { transition: none; }
	}
</style>
