<script lang="ts">
	/**
	 * ProfileSelector - Profile selection dropdown in the controls dock.
	 * Uses GroupedSelector for group-aware profile selection.
	 *
	 * In the Assistant's own conversation the agent is fixed, so the chip turns
	 * into the way to the Assistant's settings: its name and a gear.
	 * The conversation itself carries no header, so this chip (in the composer
	 * on desktop, in the controls sheet on the phone) is that door.
	 */
	import { onMount } from 'svelte';
	import { Lock } from 'lucide-svelte';
	import { activeSession } from '$lib/stores/active-session';
	import { profiles } from '$lib/stores/app-data.svelte';
	import { FIXED_AGENT_NOTE, fixedAgentChats } from '$lib/stores/subagent-chats';
	import GroupedSelector from '$lib/components/GroupedSelector.svelte';
	import { openHeaderDropdown, openDropdown, closeDropdown } from '$lib/stores/header-dropdowns';
	import { layout } from '$lib/stores/layout.svelte';
	import { floatingMenu } from '$lib/components/ui/floating-menu';
	import { menuHost } from '$lib/components/ui/menu-host';

	interface Props {
		sheetMode?: boolean;
		/**
		 * `card`: the new-session hero's agent name. The agent's name in the
		 * display face with a chevron; the same menu drops down centred under it.
		 */
		variant?: 'chip' | 'card';
		/** Show the open menu inside this element (the phone sheet's Agent page). */
		menuHost?: HTMLElement | null;
	}

	let { sheetMode = false, variant = 'chip', menuHost: menuHostEl = null }: Props = $props();

	let profileDropdownRef = $state<HTMLDivElement | null>(null);
	// The card's menu floats to <body> (floatingMenu): the hero is its own
	// stacking context, so an in-place menu painted under the composer below it.
	let cardNameRef = $state<HTMLButtonElement | null>(null);
	let dropdownRef = $state<HTMLDivElement | null>(null);
	const floating = $derived(variant === 'card' && !sheetMode);
	let groupedSelector = $state<ReturnType<typeof GroupedSelector> | null>(null);

	// The sheet uses a distinct shared id: its CSS-hidden composer counterpart
	// remains mounted on phones, so a plain `profile` id would render two menus.
	// Distinct ids still preserve single-open coordination with the branch row.
	const dropdownId = $derived(sheetMode ? 'sheet-profile' as const : 'profile' as const);
	const showProfileDropdown = $derived($openHeaderDropdown === dropdownId);

	// "No agents" and "none picked yet" look identical on the pill otherwise,
	// and only one of them is something the user can fix by opening the menu.
	const hasNoAgents = $derived($profiles.length === 0);
	// An opened chat whose own agent has not arrived yet (a hidden Task worker
	// or a deep link, #418): say so rather than show another chat's agent or
	// the amber "pick one" prompt. A send leaves the agent out until it lands.
	const profilePending = $derived(!!$activeSession.sessionId && !!$activeSession.bindingUnhydrated?.profile);
	const selectedProfileName = $derived(
		profilePending ? 'Loading agent…'
			: $profiles.find(p => p.id === $activeSession.profile)?.name
				|| (hasNoAgents ? 'No agents' : 'Agent')
	);
	const agentFixed = $derived($fixedAgentChats.has($activeSession.sessionId ?? ''));
	const profileUnset = $derived(!$activeSession.profile && !profilePending);

	function createAgent() {
		closeProfileDropdown();
		layout.openFeaturePage('profile');
	}

	function handleProfileClick(e: MouseEvent) {
		e.stopPropagation();
		if (showProfileDropdown) {
			closeProfileDropdown();
		} else {
			openDropdown(dropdownId);
			groupedSelector?.reset();
		}
	}

	function closeProfileDropdown() {
		closeDropdown(dropdownId);
	}

	function selectProfile(profileId: string) {
		activeSession.setProfile(profileId);
		closeProfileDropdown();
	}

	function handleClickOutside(e: MouseEvent) {
		const target = e.target as Node;
		if (showProfileDropdown && profileDropdownRef && !profileDropdownRef.contains(target) && !dropdownRef?.contains(target)) {
			closeProfileDropdown();
		}
	}

	function handleEscape(e: KeyboardEvent) {
		if (e.key === 'Escape' && showProfileDropdown) {
			e.preventDefault();
			closeProfileDropdown();
		}
	}

	onMount(() => {
		document.addEventListener('click', handleClickOutside);
		document.addEventListener('keydown', handleEscape);
		return () => {
			document.removeEventListener('click', handleClickOutside);
			document.removeEventListener('keydown', handleEscape);
			closeProfileDropdown();
		};
	});
</script>

<div class="selector-wrapper" class:sheet-mode={sheetMode} class:card-variant={variant === 'card'} bind:this={profileDropdownRef}>
	{#if variant === 'card'}
	<button
		bind:this={cardNameRef}
		type="button"
		class="sentence-tok card-name"
		class:unset={profileUnset}
		class:open={showProfileDropdown}
		class:pending={profilePending}
		aria-busy={profilePending || undefined}
		onclick={handleProfileClick}
		title="Change agent"
		aria-label="Agent: {selectedProfileName}"
		aria-haspopup="menu"
		aria-expanded={showProfileDropdown}
	>
		<svg fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true">
			<path stroke-linecap="round" stroke-linejoin="round" stroke-width="1.75" d="M16 7a4 4 0 11-8 0 4 4 0 018 0zM12 14a7 7 0 00-7 7h14a7 7 0 00-7-7z" />
		</svg>
		<span class="sentence-tok-label card-name-text">{$activeSession.profile || hasNoAgents || profilePending ? selectedProfileName : 'Pick an agent'}</span>
	</button>
	{:else}
	<button
		type="button"
		class="ctx-chip context-selector-btn {profileUnset ? 'unset' : ''}"
		class:readonly={agentFixed}
		class:open={showProfileDropdown}
		class:pending={profilePending}
		aria-busy={profilePending || undefined}
		onclick={handleProfileClick}
		disabled={agentFixed}
		title={agentFixed ? FIXED_AGENT_NOTE : 'Change agent'}
		aria-label="Agent: {selectedProfileName}"
		aria-haspopup="menu"
		aria-expanded={showProfileDropdown}
	>
		<svg class="selector-icon" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true">
			<path stroke-linecap="round" stroke-linejoin="round" stroke-width="1.6" d="M16 7a4 4 0 11-8 0 4 4 0 018 0zM12 14a7 7 0 00-7 7h14a7 7 0 00-7-7z" />
		</svg>
		<span class="ctx-chip-label selector-text">{selectedProfileName}</span>
		{#if agentFixed}
			<Lock size={14} strokeWidth={1.6} aria-hidden="true" />
		{:else}
			<svg class="ctx-chip-chev" fill="none" stroke="currentColor" stroke-width="1.5" viewBox="0 0 24 24" aria-hidden="true">
				<path stroke-linecap="round" stroke-linejoin="round" d="m6 9 6 6 6-6" />
			</svg>
		{/if}
	</button>
	{/if}

	{#if showProfileDropdown}
		<div
			class="selector-dropdown"
			class:card-menu={variant === 'card'}
			role="menu"
			aria-label="Agent selection"
			bind:this={dropdownRef}
			use:floatingMenu={{ anchor: cardNameRef, align: 'start', enabled: floating }}
			use:menuHost={menuHostEl}
		>
			<GroupedSelector
				bind:this={groupedSelector}
				items={$profiles}
				entityType="profiles"
				selectedId={$activeSession.profile}
				onSelect={selectProfile}
				addLabel="Create agent"
				onAdd={createAgent}
				emptyMessage="No agents yet — create one to start chatting"
				showDescriptions={!!menuHostEl}
			/>
		</div>
	{/if}
</div>

<style>
	/* ===== SELECTORS (Profile) ===== */
	.selector-wrapper {
		position: relative;
		flex-shrink: 0;
	}

	/* The new-chat row's agent word: it may shrink in its row, and the whole
	   chip stops at the branch word's cap (ExecutionModeBar's --branch-slot-max)
	   so a long unbroken name ends in an ellipsis instead of widening the row. */
	.selector-wrapper.card-variant {
		flex-shrink: 1;
		min-width: 0;
		max-width: min(100%, 232px);
	}

	.selector-wrapper.sheet-mode {
		position: relative;
		width: 100%;
		flex-shrink: 0;
	}

	.selector-wrapper.sheet-mode:has(.selector-dropdown) {
		grid-column: 1 / -1;
	}

	.sheet-mode .context-selector-btn {
		width: 100%;
		height: 44px;
		padding: 0 12px;
		border-color: var(--border-subtle);
		border-radius: var(--composer-control-radius, 12px);
		background: var(--composer-control-bg, color-mix(in oklch, var(--muted) 55%, var(--card)));
	}

	.sheet-mode .selector-text {
		flex: 1;
		max-width: none;
		text-align: left;
		font-size: 0.8rem;
		font-weight: 600;
	}

	.sheet-mode .selector-dropdown {
		position: static;
		width: 100%;
		min-width: 0;
		max-width: none;
		/* The shared list owns touch scrolling. A second clipped scrollbar
		   around it made the lower agents unreachable on phones. */
		max-height: none;
		overflow: visible;
		--selector-scroll-height: min(180px, calc(var(--app-viewport-height, 100dvh) * 0.24));
		margin-top: 6px;
	}

	.sheet-mode :global(.menu-item) {
		min-height: 44px;
	}

	/* No agent picked (or none exist): amber so the missing choice is visible. */
	.context-selector-btn.unset {
		color: var(--warning);
	}

	.context-selector-btn.unset:hover {
		color: var(--warning);
	}

	/* The chat's own agent is on its way (#418): quiet and breathing, not amber. */
	.context-selector-btn.pending,
	.card-name.pending {
		color: var(--muted-foreground);
	}
	.context-selector-btn.pending .selector-text,
	.card-name.pending .card-name-text {
		animation: agent-pending 1.4s ease-in-out infinite;
	}
	@keyframes agent-pending {
		0%, 100% { opacity: 0.5; }
		50% { opacity: 1; }
	}

	.context-selector-btn.unset .selector-icon,
	.context-selector-btn.unset .ctx-chip-chev {
		color: var(--warning);
	}

	.selector-text {
		max-width: 80px;
	}

	/* Desktop shell: allow wider name */
	:global(html[data-platform='desktop']) .selector-text {
		max-width: 160px;
	}

	/* ===== DROPDOWN MENU ===== */
	/* Lives in the context pill bar just above the chat input, so it opens
	   UPWARD (anchored to the pill's bottom edge) and left-aligns under the
	   button. */
	.selector-dropdown {
		position: absolute;
		bottom: calc(100% + 4px);
		left: 0;
		min-width: 200px;
		max-width: min(280px, calc(100vw - 24px));
		max-height: 60vh;
		overflow-y: auto;
		background: var(--popover);
		border: 1px solid var(--menu-border);
		border-radius: var(--menu-radius);
		box-shadow: var(--menu-shadow);
		z-index: 50;
		padding: 6px;
		animation: dropdown-fade-in 0.15s ease;
	}

	@keyframes dropdown-fade-in {
		from {
			opacity: 0;
			transform: translateY(4px);
		}
		to {
			opacity: 1;
			transform: translateY(0);
		}
	}

	/* Scrollbar styling for dropdown */
	/* ===== CARD VARIANT (new-session hero) ===== */
	/* The agent reads as the row's subject; no agent is amber. */
	.card-name.unset,
	.card-name.unset:hover:not(:disabled) { color: var(--warning); }
	/* The card sits above the composer: its menu floats to <body>
	   (floatingMenu owns its position) and opens downward, or upward when it
	   flips. Styled by its own class — once moved it is no longer inside
	   .card-variant. */
	.selector-dropdown.card-menu {
		animation-name: dropdown-fade-down;
	}
	.selector-dropdown.card-menu:global([data-placement='top']) {
		animation-name: dropdown-fade-in;
	}
	@keyframes dropdown-fade-down {
		from { opacity: 0; transform: translateY(-4px); }
		to { opacity: 1; transform: translateY(0); }
	}
	@media (prefers-reduced-motion: reduce) {
		.context-selector-btn.pending .selector-text,
		.card-name.pending .card-name-text { animation: none; }
		.selector-dropdown { animation: none; }
	}

	.selector-dropdown::-webkit-scrollbar {
		width: 6px;
	}

	.selector-dropdown::-webkit-scrollbar-track {
		background: transparent;
	}

	.selector-dropdown::-webkit-scrollbar-thumb {
		background: var(--scrollbar-thumb);
		border-radius: calc(var(--radius, 0.75rem) * 0.25);
	}

	.selector-dropdown::-webkit-scrollbar-thumb:hover {
		background: var(--scrollbar-thumb-hover);
	}

</style>
