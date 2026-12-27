<script lang="ts">
	/**
	 * AppTopBar - the phone's bar at the top of a chat or a page (56px).
	 *
	 *   chat: ‹ 2 | title ⌄ | parent | Git
	 *   new:  ‹   | the projects, by name
	 *   page: Large title            | the page's own actions
	 *
	 * Rendered by MobileAppLayout; the mobile shell is selected by build
	 * (VITE_SHUFFLE_SHELL), never a viewport width. Home has no bar: it is the
	 * chat list with its own headline. A page's Back sits at the thumb
	 * (ThumbBar), so only a chat has one here. The number beside it is how many
	 * other chats wait on the reader; they are the first thing on home. A new chat
	 * starts there too (owner, 2026-12-26), so the title gets the room.
	 *
	 * The title opens Chat actions (SessionTitleMenu variant="sheet"). Under it
	 * a line names the worker only when there is something to say: the connection
	 * is lost or is not to the usual worker. A subagent's chat adds the link to
	 * its parent. `actions` is MainPanel's header cluster: the compact Git
	 * button. The bar has no rule until something is scrolled under it.
	 */
	import type { Snippet } from 'svelte';
	import { ChevronLeft, Mic } from 'lucide-svelte';
	import { phonePanelActions } from '$lib/components/layout/view/ViewPanel.svelte';
	import { phoneBack } from '$lib/components/settings/shell/BackRow.svelte';
	import { settingsNav } from '$lib/settings/navigation.svelte';
	import { hotkeyPreferences } from '$lib/stores/hotkeyPreferences.svelte';
	import { globalSttState, triggerToggle } from '$lib/services/globalStt';
	import { activeView } from '$lib/stores/layout.svelte';
	import type { ViewType } from '$lib/stores/layout.svelte';
	import { activeSession } from '$lib/stores/active-session';
	import { needsYouElsewhere } from '$lib/stores/needs-you.svelte';
	import SessionBreadcrumbs from '$lib/components/layout/SessionBreadcrumbs.svelte';
	import ProjectNames from '$lib/components/chat/phone/ProjectNames.svelte';
	import SessionTitleMenu from '$lib/components/layout/SessionTitleMenu.svelte';
	import { projects } from '$lib/stores/app-data.svelte';
	import { chatHeaderTitle } from '$lib/components/layout/chat-empty-state';

	interface Props {
		/** Back to the chat list. */
		onHome: () => void;
		hideGlobalStt?: boolean;
		/** Content is scrolled under the bar. */
		ruled?: boolean;
		/** The connected worker in words, what is unusual about it, and its sheet. */
		worker: { label: string; notable: string | null; labelId: string; onOpen: () => void };
		/** Chat actions on the bar's right (Git); omit off-chat. */
		actions?: Snippet;
	}

	let { onHome, hideGlobalStt = false, ruled = false, worker, actions }: Props = $props();

	const phoneHost = Symbol('native-bar');
	$effect(() => { phoneBack.host = phoneHost; return () => { if (phoneBack.host === phoneHost) phoneBack.host = null; }; });
	const BUILD_MEMBERS: ViewType[] = ['build', 'profile'];
	const currentType = $derived($activeView?.type ?? null);
	const inChat = $derived(currentType === null || currentType === 'session' || currentType === 'board');

	const TITLES: Record<string, string> = {
		'file-browser': 'Files',
		notes: 'Notes',
		automations: 'Automations',
		project: 'Projects',
		docs: 'Docs',
		stats: 'Stats',
		prs: 'Pull requests',
		terminal: 'Terminal',
		settings: 'Settings',
		// Plugins, MCP servers and Hooks all live in Settings.
		plugins: 'Settings',
		mcp: 'Settings',
		hooks: 'Settings'
	};
	const boundChatId = $derived(currentType === 'session' ? ($activeSession.sessionId ?? null) : null);
	const title = $derived.by(() => {
		if (inChat) {
			const s = $activeSession;
			return chatHeaderTitle({ sessionId: s?.sessionId, title: s?.title, messageCount: s?.messages?.length ?? 0 });
		}
		if (currentType && BUILD_MEMBERS.includes(currentType)) return 'Agents';
		return (currentType && TITLES[currentType]) || 'AI Shuffle';
	});
	// A page's own detail names itself in the page; its bar holds only actions.
	const detail = $derived(!inChat && (!!phoneBack.onclick
		|| (title === 'Settings' && settingsNav.stacked && settingsNav.view !== 'index')));
	const projectLabel = $derived(
		$activeSession.project ? ($projects.find((p) => p.id === $activeSession.project)?.name ?? null) : 'No project'
	);

	const waiting = $derived(needsYouElsewhere(boundChatId).length);
	const backLabel = $derived(waiting ? `Back to chats (${waiting === 1 ? '1 chat needs' : `${waiting} chats need`} you)` : 'Back to chats');
</script>

<header class="topbar topbar-mobile" class:page={!inChat} class:ruled class:detail>
	{#if inChat}
		<button class="tb-btn tb-home" onclick={onHome} aria-label={backLabel}>
			<ChevronLeft size={24} strokeWidth={1.8} aria-hidden="true" />
			{#if waiting}<span class="tb-count" aria-hidden="true">{waiting > 9 ? '9+' : waiting}</span>{/if}
		</button>
	{/if}
	<div class="tb-context">
		{#if boundChatId}
			<div class="tb-chat" class:two={!!worker.notable}>
				<SessionTitleMenu
					variant="sheet"
					{title}
					sessionId={boundChatId}
					{projectLabel}
					worker={{ label: worker.label, onOpen: worker.onOpen }}
					describedBy={worker.labelId}
				/>
			</div>
			{#if worker.notable}<span class="tb-sub" aria-hidden="true">{worker.notable}</span>{/if}
		{:else if inChat}
			<span class="sr-only">{title}</span>
			<div class="tb-new">
				<!-- Once it is sent, its project is settled; the title comes in a moment. -->
				{#if !$activeSession.messages.length}<ProjectNames />{/if}
				{#if worker.notable}<button type="button" class="tb-worker" aria-haspopup="dialog" onclick={worker.onOpen}>{worker.notable}</button>{/if}
			</div>
		{:else}
			<h1 class="tb-title" class:sr-only={detail}>{title}</h1>
		{/if}
	</div>
	{#if boundChatId}
		<SessionBreadcrumbs {title} sessionId={boundChatId} mobile />
	{/if}

	<div class="tb-actions">
		{#if phoneBack.onclick}{@render phoneBack.status?.()}{@render phoneBack.actions?.()}
		{:else if phonePanelActions.label === title}{@render phonePanelActions.content?.()}{/if}
		{@render actions?.()}
		{#if $hotkeyPreferences.globalSttEnabled && !hideGlobalStt}
			<button class="tb-btn" class:recording={$globalSttState.isRecording}
				onclick={triggerToggle}
				aria-label={$globalSttState.isRecording ? 'Stop recording' : 'Start voice input'}>
				<Mic size={20} strokeWidth={1.8} />
			</button>
		{/if}
	</div>
</header>

<style>
	.topbar {
		position: relative;
		z-index: 40;
		display: flex;
		flex: none;
		align-items: center;
		height: 56px;
		box-sizing: border-box;
		padding: 0 6px;
		background: var(--background);
		border-bottom: 1px solid transparent;
		transition: border-color 160ms ease;
	}
	.topbar.ruled { border-bottom-color: var(--border); }
	/* A page's name is the largest thing on it. */
	.topbar.page { height: auto; min-height: 76px; padding: 18px 10px 8px 24px; }
	.topbar.page.detail { min-height: 52px; padding-block: 4px; }

	.tb-btn {
		display: inline-flex;
		flex: none;
		align-items: center;
		justify-content: center;
		min-width: 44px;
		height: 44px;
		padding: 0;
		border: 0;
		border-radius: 22px;
		background: none;
		color: var(--foreground);
		font: inherit;
		cursor: pointer;
		-webkit-tap-highlight-color: transparent;
	}
	.tb-btn:active { background: var(--muted); }
	.tb-home { padding-right: 4px; }
	.tb-count { margin-left: -2px; font-size: 16px; font-weight: 600; font-variant-numeric: tabular-nums; color: color-mix(in oklab, var(--warning) 62%, var(--foreground)); }

	/* Never put popovers in an overflow rail: unfolded phones are wider than
	   the phone breakpoint and their anchored dialogs would be clipped. */
	.tb-actions { display: flex; flex: none; align-items: center; margin-left: auto; }
	.tb-actions :global(.native-panel-actions:empty) { display: none; }
	/* The "Saved" tick keeps no width until it has something to say. */
	.tb-actions :global(.st-saved:not(:has(*))) { min-width: 0; }
	.recording { color: var(--destructive); }

	.tb-context { position: relative; flex: 1 1 auto; align-self: stretch; min-width: 0; }
	.tb-chat { height: 100%; font-size: 17px; font-weight: 600; line-height: 21px; letter-spacing: -0.018em; }
	.tb-chat:not(.two) :global(.chev-trigger) { align-items: center; padding-block: 0; }
	.tb-sub { position: absolute; left: 4px; right: 4px; bottom: 7px; overflow: hidden; color: var(--muted-foreground); font-size: 13px; line-height: 17px; text-overflow: ellipsis; white-space: nowrap; pointer-events: none; }
	.tb-new { display: flex; align-items: center; height: 100%; min-width: 0; }
	.tb-new > :global(.project-names) { flex: 1 1 50%; }
	.tb-worker { flex: 0 1 auto; height: 100%; min-height: 44px; min-width: 0; max-width: 100%; padding: 0 4px; border: 0; background: none; color: var(--muted-foreground); font: inherit; font-size: 15px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
	.tb-title { margin: 0; overflow: hidden; font-size: 34px; line-height: 44px; font-weight: 600; letter-spacing: -0.032em; text-overflow: ellipsis; white-space: nowrap; }

	:focus-visible { outline: 2px solid var(--ring); outline-offset: -2px; }
	@media (prefers-reduced-motion: reduce) { .topbar { transition: none; } }
</style>
