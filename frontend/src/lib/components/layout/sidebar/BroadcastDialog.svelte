<script lang="ts" module>
	/** One chat the broadcast can reach, as the sidebar sees it right now. */
	export interface BroadcastCandidate {
		id: string;
		title: string;
		state: 'working' | 'parked' | 'idle' | 'needs' | 'offline';
		/** The worker running it when that is not this one. */
		worker: string | null;
	}

	/** Chats waiting on you, or on a worker that is offline, start unticked:
	 *  the message would only sit there until you answer or it reconnects. */
	export const tickedByDefault = (c: BroadcastCandidate) => c.state !== 'needs' && c.state !== 'offline';
</script>

<script lang="ts">
	import '$lib/components/ui/surfaces.css';
	/**
	 * "Message all active chats": one message to every chat in Needs you and
	 * Active, parked ones included, on every worker. Each chat gets it as a
	 * normal send (a working chat has it steered into its running turn). The
	 * chats are rows like the side panel's, each with a tick to leave it out or
	 * add it back, over a message field like the composer's. After sending, the
	 * same rows say what each chat did.
	 */
	import { slide } from 'svelte/transition';
	import { ArrowUp, Check, Loader2, X } from 'lucide-svelte';
	import RollingText from '$lib/components/ui/RollingText.svelte';
	import StateLine, { type LineState } from '$lib/components/ui/StateLine.svelte';
	import { platform } from '$lib/stores/platform.svelte';
	import { focusTrap } from '$lib/components/ui/focus-trap';
	import { portal } from '$lib/components/ui/portal';
	import { broadcastMessage, MAX_BROADCAST_CHATS, type BroadcastResult } from '$lib/api/broadcast';
	import type { ApiError } from '$lib/api/client';
	import { broadcastDialog, keepBroadcastDraft } from '$lib/stores/broadcast-dialog.svelte';
	import { closeOnPhoneBack } from '$lib/navigation/close-on-back.svelte';

	interface Props {
		open: boolean;
		candidates: BroadcastCandidate[];
		onClose: () => void;
	}

	let { open, candidates, onClose }: Props = $props();

	// The draft is kept in the store so it outlives this component: see there.
	// `picked` holds only the chips the user changed; everything else follows its
	// default, so a chat that joins Active while the dialog is open is ticked.
	const draft = broadcastDialog.draft;
	let doneButton = $state<HTMLButtonElement | null>(null);

	const included = (c: BroadcastCandidate) => draft.picked[c.id] ?? tickedByDefault(c);
	const recipients = $derived(candidates.filter(included));
	// The server takes a bounded list; say so here rather than have it refuse.
	const tooMany = $derived(recipients.length > MAX_BROADCAST_CHATS);
	const canSend = $derived(!draft.sending && recipients.length > 0 && !tooMany && draft.message.trim().length > 0);

	const allIn = $derived(candidates.length > 0 && recipients.length === candidates.length);
	const rows = $derived(
		draft.receipts ?? candidates.map((chat): { chat: BroadcastCandidate; result: BroadcastResult | null } => ({ chat, result: null }))
	);

	// The Send button is gone once receipts show: keep focus inside the dialog.
	$effect(() => {
		if (draft.receipts && doneButton) doneButton.focus();
	});

	function toggle(c: BroadcastCandidate) {
		draft.picked = { ...draft.picked, [c.id]: !included(c) };
	}

	function toggleAll() {
		const on = !allIn;
		draft.picked = Object.fromEntries(candidates.map((c) => [c.id, on]));
	}

	function close() {
		if (draft.sending) return;
		onClose();
	}

	// Writes land in the store, so a send still on its way when this dialog
	// unmounts shows its receipts in the one that replaces it.
	async function send() {
		if (!canSend) return;
		const chats = recipients.map((c) => ({ ...c }));
		draft.sending = true;
		draft.error = null;
		try {
			const answer = await broadcastMessage(chats.map((c) => c.id), draft.message.trim());
			const byId = new Map(answer.results.map((r) => [r.session_id, r]));
			draft.receipts = chats.map((chat) => ({
				chat,
				result: byId.get(chat.id) ?? { session_id: chat.id, status: 'failed', detail: 'No answer for this chat' }
			}));
		} catch (e) {
			const { status, detail } = (e ?? {}) as Partial<ApiError>;
			// A 4xx refused the whole request before any chat got it. Anything else
			// (no connection, a lost answer, a server error) may have come after
			// some chats took the message, and a resend would give them a second copy.
			draft.error = typeof status === 'number' && status >= 400 && status < 500
				? detail || 'Could not send. Nothing was sent.'
				: 'Could not confirm the send. Some chats may already have it: check them before sending again.';
		} finally {
			draft.sending = false;
		}
	}

	closeOnPhoneBack('drawerBroadcast', () => open, () => {
		keepBroadcastDraft();
		close();
	});

	function onKeydown(e: KeyboardEvent) {
		if (!open) return;
		if (e.key === 'Escape') {
			e.preventDefault();
			e.stopPropagation();
			close();
		} else if (e.key === 'Enter' && (e.metaKey || e.ctrlKey) && !draft.receipts) {
			e.preventDefault();
			void send();
		}
	}

	/** Enter sends and Shift+Enter breaks the line, as in the desktop composer. */
	function onFieldKeydown(e: KeyboardEvent) {
		if (e.key !== 'Enter' || e.shiftKey || e.altKey || e.metaKey || e.ctrlKey || e.isComposing || platform.isMobile) return;
		e.preventDefault();
		void send();
	}

	const STATE_WORD: Record<BroadcastCandidate['state'], string> = {
		working: 'Working, gets it mid-turn',
		parked: 'Parked',
		idle: 'Idle',
		needs: 'Waiting on you',
		offline: 'Offline, gets it when it reconnects'
	};
	const about = (c: BroadcastCandidate) => STATE_WORD[c.state] + (c.worker ? `, on ${c.worker}` : '');

	/** The row's line, as the side panel draws it; a send that went wrong shows on it. */
	function lineOf(c: BroadcastCandidate, result: BroadcastResult | null): LineState {
		if (result?.status === 'failed') return 'failed';
		if (result?.status === 'maybe_sent') return 'needs';
		return c.state === 'working' ? 'working' : c.state === 'needs' ? 'needs' : 'done';
	}

	/** What the chat's intake said. It reports admission only, not whether a
	 *  working chat steered it in or queued it for after the turn. */
	function receiptWord(result: BroadcastResult): string {
		if (result.status === 'failed') return 'Not sent';
		if (result.status === 'maybe_sent') return 'May have been sent';
		if (result.status === 'held') return 'Held until its move finishes';
		return 'Sent';
	}

	const arrived = (result: BroadcastResult) => result.status === 'sent' || result.status === 'held';
	const sentCount = $derived(draft.receipts?.filter((r) => arrived(r.result)).length ?? 0);
	const chatWord = (n: number) => (n === 1 ? 'chat' : 'chats');
	const slideMs = () => (window.matchMedia?.('(prefers-reduced-motion: reduce)').matches ? 0 : 200);
</script>

<svelte:window onkeydown={onKeydown} />

{#if open}
	<div
		use:portal
		use:focusTrap={{ initial: 'textarea:not([disabled])' }}
		class="ui-overlay ui-surface"
		role="dialog"
		aria-modal="true"
		aria-labelledby="broadcast-title"
		tabindex="-1"
	>
		<button class="ui-scrim" type="button" tabindex="-1" aria-label="Close" onclick={close}></button>
		<div class="bc">
			<header class="head">
				<h2 id="broadcast-title">
					{#if draft.receipts}
						Sent to {sentCount === draft.receipts.length ? '' : `${sentCount} of `}{draft.receipts.length} {chatWord(draft.receipts.length)}
					{:else if recipients.length === 0}
						Message your chats
					{:else}
						Message <RollingText text={recipients.length} /> {chatWord(recipients.length)}
					{/if}
				</h2>
				{#if !draft.receipts && candidates.length > 2}
					<button class="all" type="button" onclick={toggleAll} disabled={draft.sending}>{allIn ? 'Select none' : 'Select all'}</button>
				{/if}
				<button class="close" type="button" aria-label="Close" title="Close" onclick={close} disabled={draft.sending}>
					<X size={18} strokeWidth={1.75} aria-hidden="true" />
				</button>
			</header>

			{#if rows.length === 0}
				<p class="empty">No active chats to message.</p>
			{:else}
				<ul class="rows" aria-label={draft.receipts ? 'What each chat did' : 'Chats'}>
					{#each rows as { chat, result } (chat.id)}
						{@const on = included(chat)}
						<li data-status={result?.status} out:slide={{ duration: slideMs() }}>
							{#if result}
								<div class="row">
									<StateLine state={lineOf(chat, result)} />
									<span class="words">
										<span class="title" title={chat.title}>{chat.title}</span>
										{#if result.detail && result.status !== 'sent'}<span class="sub detail">{result.detail}</span>{/if}
									</span>
									<span class="receipt"><span class="r-word">{receiptWord(result)}</span>{#if arrived(result)}<Check size={16} strokeWidth={2.25} aria-hidden="true" />{/if}</span>
								</div>
							{:else}
								<button class="row pick" class:off={!on} type="button" aria-pressed={on} disabled={draft.sending} onclick={() => toggle(chat)}>
									<StateLine state={lineOf(chat, null)} />
									<span class="words">
										<span class="title" title={chat.title}>{chat.title}</span>
										<span class="sub">{about(chat)}</span>
									</span>
									<span class="ctl-box" class:on aria-hidden="true"></span>
								</button>
							{/if}
						</li>
					{/each}
				</ul>
			{/if}

			{#if draft.receipts}
				<div class="foot">
					<button class="done" type="button" data-broadcast-done bind:this={doneButton} onclick={close}>Done</button>
				</div>
			{:else if candidates.length > 0}
				{#if tooMany}<p class="err">One message can go to {MAX_BROADCAST_CHATS} chats at most. Untick {recipients.length - MAX_BROADCAST_CHATS}.</p>{/if}
				{#if draft.error}<p class="err" role="alert">{draft.error}</p>{/if}
				<div class="field">
					<textarea
						bind:value={draft.message}
						rows="1"
						placeholder="Your message"
						aria-label="Message"
						disabled={draft.sending}
						onkeydown={onFieldKeydown}
					></textarea>
					<button
						class="send"
						type="button"
						aria-label={`Send to ${recipients.length} ${chatWord(recipients.length)}`}
						title={recipients.length === 0 ? 'Pick a chat first' : `Send to ${recipients.length} ${chatWord(recipients.length)}`}
						onclick={send}
						disabled={!canSend}
					>
						{#if draft.sending}<Loader2 size={18} class="spin" aria-hidden="true" />{:else}<ArrowUp size={18} strokeWidth={2.4} aria-hidden="true" />{/if}
					</button>
				</div>
			{/if}
		</div>
	</div>
{/if}

<style>
	.bc {
		--tint: color-mix(in oklab, var(--foreground) 6%, var(--popover));
		position: relative;
		display: flex;
		flex-direction: column;
		width: min(520px, 100%);
		max-height: min(100%, 720px);
		padding: 12px;
		overflow: hidden;
		border-radius: 28px;
		background: var(--popover);
		box-shadow: var(--ui-dialog-shadow);
		animation: bc-in var(--dur-move) var(--spring-move);
	}
	@keyframes bc-in { from { opacity: 0; transform: translateY(16px) scale(0.98); } }
	h2, p, ul { margin: 0; padding: 0; }
	button { border: 0; background: none; color: inherit; font: inherit; cursor: pointer; -webkit-tap-highlight-color: transparent; }
	button:disabled { cursor: default; }

	.head { display: flex; flex: none; align-items: center; gap: 4px; padding: 6px 0 12px 12px; }
	h2 { flex: 1; min-width: 0; font-size: 24px; font-weight: 600; line-height: 1.2; letter-spacing: -0.03em; }
	.all { height: 32px; padding: 0 12px; border-radius: 16px; font-size: 13px; font-weight: 500; color: var(--muted-foreground); }
	.close { display: grid; flex: none; place-items: center; width: 32px; height: 32px; padding: 0; border-radius: 50%; color: var(--muted-foreground); }

	.rows { flex: 0 1 auto; min-height: 60px; overflow-y: auto; overscroll-behavior: contain; list-style: none; scrollbar-width: thin; scrollbar-color: var(--border-strong) transparent; }
	.row { display: flex; align-items: center; gap: 12px; width: 100%; min-height: 56px; padding: 8px 12px; border-radius: 16px; text-align: left; }
	.words { display: flex; flex: 1; flex-direction: column; min-width: 0; transition: opacity var(--dur-quick) ease; }
	.title { overflow: hidden; font-size: 15px; font-weight: 550; line-height: 20px; text-overflow: ellipsis; white-space: nowrap; }
	.sub { overflow: hidden; font-size: 13px; line-height: 18px; color: var(--muted-foreground); text-overflow: ellipsis; white-space: nowrap; }
	.sub.detail { white-space: normal; }
	.row > :global(.state-line) { transition: opacity var(--dur-quick) ease; }
	.off .words, .off > :global(.state-line) { opacity: 0.55; }
	.row .ctl-box { --box: 20px; }

	.receipt { display: inline-flex; flex: none; align-items: center; gap: 6px; max-width: 45%; font-size: 13px; color: var(--muted-foreground); animation: bc-said var(--dur-move) var(--spring-move); }
	.receipt :global(svg) { flex: none; color: var(--success); }
	li[data-status='failed'] .r-word { color: var(--destructive); }
	li[data-status='maybe_sent'] .r-word { color: var(--warning); }
	@keyframes bc-said { from { opacity: 0; transform: translateX(8px); } }

	.err { flex: none; padding: 8px 12px 0; font-size: 13px; line-height: 18px; color: var(--destructive); text-wrap: pretty; }
	.empty { padding: 0 12px 12px; font-size: 14px; color: var(--muted-foreground); }

	.field { display: flex; flex: none; align-items: flex-end; gap: 8px; margin-top: 12px; padding: 6px; border-radius: 24px; background: var(--tint); }
	.field textarea {
		flex: 1;
		min-width: 0;
		min-height: 36px;
		max-height: 180px;
		padding: 7px 4px 7px 14px;
		border: 0;
		outline: none;
		box-shadow: none;
		resize: none;
		field-sizing: content;
		background: none;
		color: var(--foreground);
		font: inherit;
		font-size: 15px;
		line-height: 22px;
		scrollbar-width: none;
	}
	.field textarea::placeholder { color: var(--muted-foreground); }
	.send { display: grid; flex: none; place-items: center; width: 36px; height: 36px; padding: 0; border-radius: 50%; background: var(--action); color: var(--action-foreground); transition: opacity var(--dur-quick) ease, transform var(--dur-quick) var(--spring-quick); }
	.send:disabled { opacity: var(--action-disabled-opacity, 0.4); }
	.send:active:not(:disabled) { transform: scale(0.92); }

	.foot { display: flex; flex: none; justify-content: flex-end; margin-top: 12px; }
	.done { height: 40px; padding: 0 20px; border-radius: 20px; background: var(--action); color: var(--action-foreground); font-size: 14px; font-weight: 600; }

	@media (hover: hover) {
		.pick:hover:not(:disabled) { background: var(--tint); }
		:is(.all, .close):hover:not(:disabled) { background: var(--tint); color: var(--foreground); }
		:is(.send, .done):hover:not(:disabled) { background: var(--action-hover); }
	}
	.pick:focus-visible { outline-offset: -2px; }
	.send :global(.spin) { animation: bc-spin 0.9s linear infinite; }
	@keyframes bc-spin { to { transform: rotate(360deg); } }

	/* A phone: one floating sheet at the thumb, like the app's other sheets. */
	@media (max-width: 600px) {
		.bc { width: calc(100% - 16px); max-height: 88dvh; margin: 0 8px calc(env(safe-area-inset-bottom, 0px) + 8px); }
		.close, .all { height: 44px; }
		.close { width: 44px; }
		.all { border-radius: 22px; }
		.row { min-height: 60px; }
		.field { border-radius: 28px; }
		.field textarea { min-height: 44px; padding-block: 11px; font-size: 16px; }
		.send { width: 44px; height: 44px; }
		.done { flex: 1; height: 48px; border-radius: 24px; }
	}
	@media (prefers-reduced-motion: reduce) {
		.bc, .receipt, .send :global(.spin) { animation: none; }
		.words, .send, .row > :global(.state-line) { transition: none; }
	}
</style>
