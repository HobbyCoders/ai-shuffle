<script lang="ts">
	/**
	 * What the usage panel shows, in the desktop popover (UsagePopover) and in
	 * the phone's Usage sheet (`sheet`). The answer comes first: what is left of
	 * the plan this chat runs on, under the provider's name, then its other
	 * accounts. The chat's own context is a separate part at the bottom, so it
	 * never reads as part of a provider's usage. Everything else is one or two
	 * panes in.
	 *
	 * Mounted while open, so it always opens on the main screen. ContextUsageBar
	 * owns the readings. In a sheet the header, Back and Escape are the sheet's:
	 * it gets the open pane's name through `pane`.
	 */
	import { tick, untrack } from 'svelte';
	import { ChevronLeft, ChevronRight, ExternalLink, Eye } from 'lucide-svelte';
	import { reducedMotion } from '$lib/motion/spring';
	import { sheetLayers } from '$lib/components/ui/sheet-layers';
	import { shieldTaps } from '$lib/components/ui/tap-shield';
	import { formatTokenCount, isWindowKnown, type ContextBreakdown } from './context-usage';
	import { accountPlan as plan, slotName, usageFigure, type UsageAccount, type UsagePane, type UsageSlot } from './usage-account';

	export interface UsagePanelProps {
		/** Visible accounts, in list order. */
		accounts: UsageAccount[];
		/** The account whose plan or key this chat runs on. */
		current: UsageAccount | null;
		/** Said in its place when the account cannot be known here: whose choice it is, and why. */
		unknown?: { name: string; why: string } | null;
		hidden: { id: string; label: string }[];
		context: ContextBreakdown;
		/** Tokens the next turn's window holds, when it differs from this one's. */
		nextWindow: number | null;
		modelLabel: string;
		onHide: (id: string) => void;
		onShow: (id: string) => void;
	}
	interface Props extends UsagePanelProps {
		/** Drawn as a phone sheet's page. */
		sheet?: boolean;
		/** With `sheet`: the pane that is open, or null on the main screen. */
		pane?: UsagePane | null;
	}

	let {
		accounts, current, unknown = null, hidden, context, nextWindow, modelLabel, onHide, onShow,
		sheet = false, pane = $bindable(null)
	}: Props = $props();

	// ── Panes ─────────────────────────────────────────────────────────────
	/** The panes above the main screen: 'context', 'all' or an account id. */
	let opened = $state<string[]>([]);
	let paneEl = $state<HTMLDivElement | null>(null);
	const hasAccounts = $derived(accounts.length + hidden.length > 0);
	// An account can go (hidden elsewhere, signed out) while its pane is open.
	const trail = $derived(opened.filter((id) =>
		id === 'context' || (id === 'all' ? hasAccounts : accounts.some((a) => a.id === id))));
	const view = $derived(trail.at(-1) ?? 'home');
	const account = $derived(accounts.find((a) => a.id === view) ?? null);

	const SPRING = 'cubic-bezier(0.22, 1.04, 0.3, 1)';

	/** Show `next`, sliding from `direction`, and put focus on `focus`. */
	async function go(next: string[], direction: 1 | -1, focus: string) {
		const frame = paneEl?.closest<HTMLElement>('[role="dialog"]');
		const from = frame?.offsetHeight ?? 0;
		// The other pane is under the finger now: a double tap must not press it.
		shieldTaps();
		opened = next;
		await tick();
		if (!frame || !paneEl) return;
		(sheet ? paneEl.closest('.phone-sheet-body') ?? paneEl : paneEl).scrollTop = 0;
		if (!reducedMotion() && typeof paneEl.animate === 'function') {
			const to = frame.offsetHeight;
			// A sheet follows its content by itself (growsWithContent).
			if (!sheet && Math.abs(from - to) > 1) frame.animate([{ height: `${from}px` }, { height: `${to}px` }], { duration: 300, easing: SPRING });
			paneEl.animate([{ opacity: 0, transform: `translateX(${direction * 22}px)` }, { opacity: 1, transform: 'none' }], { duration: 260, easing: SPRING });
		}
		// The Back control is in the pane here, and in the header of a sheet.
		frame.querySelector<HTMLElement>(focus)?.focus({ preventScroll: direction === 1 });
	}
	const opener = (id: string) => `[data-pane=${JSON.stringify(id)}]`;
	const open = (id: string) => go([...trail, id], 1, '.back');
	const back = () => go(trail.slice(0, -1), -1, opener(view));

	function hide(id: string) {
		onHide(id);
		void go(['all'], -1, '.back');
	}
	async function show(id: string) {
		shieldTaps();
		onShow(id);
		await tick();
		paneEl?.querySelector<HTMLElement>(opener(id))?.focus();
	}

	const title = $derived(view === 'home' ? null : view === 'context' ? 'Context' : account?.name ?? 'All accounts');
	const subtitle = $derived(account ? plan(account) : null);
	$effect(() => { pane = sheet && title ? { title, subtitle, back } : null; });
	// Android Back and Escape close one pane at a time, then the sheet.
	const layers = sheetLayers();
	const depth = $derived(trail.length);
	$effect(() => depth ? untrack(() => layers?.add(back)) : undefined);

	// ── Main screen ───────────────────────────────────────────────────────
	/** The sheet leads with the quota the phone's status line warned about. */
	const figure = $derived(current ? usageFigure(current, sheet) : null);
	/** The other short window, on its own line under the large figure. */
	const second = $derived(figure?.slot ? current!.main.find((slot) => slot !== figure.slot) ?? null : null);
	const rest = $derived(accounts.filter((a) => a !== current).map((a) => ({ account: a, figure: usageFigure(a) })));
	const alarms = $derived(rest.filter((r) => r.figure.severity === 'danger'));
	const signIn = $derived(rest.find((r) => r.account.needsSignIn)?.account ?? null);

	// ── Context ───────────────────────────────────────────────────────────
	const known = $derived(isWindowKnown(context));
	const used = $derived(formatTokenCount(context.totalUsed));
	const percent = $derived(Math.round(context.totalPercent));
	const usedOf = $derived(known ? `${used} of ${formatTokenCount(context.contextMax)}` : 'window unknown');
	const fullness = $derived(!known ? `${used} used` : context.overLimit ? 'Over the limit' : `${percent}% full`);
	const nextText = $derived(nextWindow == null ? null
		: `This turn uses ${formatTokenCount(context.contextMax)}. The next turn gets ${formatTokenCount(nextWindow)}.`);
	const segments = $derived(context.rows.filter((row) => row.inBar && row.tokens > 0));

	const RADIUS = 6;
	const CIRCUMFERENCE = 2 * Math.PI * RADIUS;

	/** An account on the short "All accounts" line: more than its brand only when that names this chat's provider or a second account too. */
	const shortName = (a: UsageAccount) => a.twin || a.name === current?.name ? a.label.replace(' · ', ' ') : a.name;
	const capital = (text: string) => text.charAt(0).toUpperCase() + text.slice(1);
	/** Every percent of the whole keeps to its column. */
	const share = (pct: number) => pct >= 99.95 ? '100%' : `${pct.toFixed(1)}%`;
	/** "MCP tools (deferred)" already says what its note says. */
	const category = (label: string, note: string | null) =>
		note ? `${label.replace(` (${note})`, '')}, ${note.replace(' · ', ', ')}` : label;
</script>

{#snippet bar(pct: number, severity: string)}
	<span class="bar" aria-hidden="true"><i class={severity} style:width="{pct}%"></i></span>
{/snippet}

{#snippet who(a: UsageAccount)}
	<span class="name" title={plan(a) ? `${a.name} ${plan(a)}` : a.name}>{a.name}{#if plan(a)}{' '}<span class="quiet">{plan(a)}</span>{/if}</span>
{/snippet}

{#snippet go_on()}<ChevronRight class="usage-chev" size={12} aria-hidden="true" />{/snippet}

{#snippet backTo(title: string, a: UsageAccount | null)}
	<button type="button" class="back" onclick={back}>
		<ChevronLeft size={14} aria-hidden="true" />
		<span class="sr-only">Back from </span>
		{#if a}
			{@render who(a)}
			{#if a.inChat}<span class="tag">In this chat</span>{/if}
		{:else}
			<span class="name">{title}</span>
			{#if view === 'context'}
				<span class="tag num">{known ? usedOf : `${fullness}, ${usedOf}`}</span>
				{#if known}<span class="num {context.severity}">{context.overLimit ? 'over' : `${percent}%`}</span>{/if}
			{/if}
		{/if}
	</button>
{/snippet}

{#snippet windowRow(slot: UsageSlot, suffix: string)}
	<div class="limit">
		<span class="limit-name">{slot.label}</span>
		<span class="num"><span class="quiet">{slot.resetText}</span>{' '}{#if slot.pct == null}<span class="quiet">—</span>{:else}<b class={slot.severity}>{slot.pct}%{suffix}</b>{/if}</span>
		<span
			class="bar"
			role="meter"
			aria-label={slot.label}
			aria-valuemin="0"
			aria-valuemax="100"
			aria-valuenow={slot.pct ?? 0}
			aria-valuetext={slot.pct == null ? slot.resetText : `${slot.pct}%${suffix}, ${slot.resetText}`}
		><i class={slot.severity} style:width="{slot.pct ?? 0}%"></i></span>
	</div>
{/snippet}

{#snippet contextRing()}
	<svg class="context-ring {context.severity}" class:unknown={!known} viewBox="0 0 16 16" aria-hidden="true">
		<circle class="track" cx="8" cy="8" r={RADIUS} />
		{#if known && context.totalPercent > 0}
			<circle class="fill" cx="8" cy="8" r={RADIUS} stroke-dasharray={CIRCUMFERENCE} stroke-dashoffset={CIRCUMFERENCE * (1 - context.totalPercent / 100)} />
		{/if}
	</svg>
{/snippet}

{#snippet allAccounts()}
	<button type="button" class="line account" data-pane="all" onclick={() => open('all')}>
		<span class="name">All accounts</span>
		<span class="num state">
			{#if alarms.length > 0}
				<span class="name danger" title={shortName(alarms[0].account)}>{shortName(alarms[0].account)}</span><span class="danger">{' '}{alarms[0].figure.text}</span>{#if alarms.length > 1}<span class="quiet">, +{alarms.length - 1} more</span>{/if}
			{:else if signIn}
				<span class="name quiet" title={shortName(signIn)}>{shortName(signIn)}</span><span class="quiet">{' '}needs sign-in</span>
			{:else}
				<span class="quiet">{accounts.length || `${hidden.length} hidden`}</span>
			{/if}
		</span>
		{@render go_on()}
	</button>
{/snippet}

<div class="pane" class:sheet bind:this={paneEl}>
	{#if view === 'context'}
		{#if sheet}
			<div class="hero">
				<span class="big num"><span class={context.severity}>{fullness}</span></span>
				<span class="quiet">This chat, {usedOf}</span>
			</div>
		{:else}{@render backTo('Context', null)}{/if}
		<div class="details context-details">
			{#if !known}<p>This model has no advertised context length, so there is no percentage. Set one in Settings, Providers, the model entry.</p>{/if}
			{#if nextText}<p>{nextText}</p>{/if}
			{#if known}
				<span class="bar" role="meter" aria-label="Context used" aria-valuemin="0" aria-valuemax="100" aria-valuenow={percent} aria-valuetext="{fullness}, {usedOf}">
					{#each segments as row (row.key)}<i style:width="{row.barPercent}%" style:background={row.color}></i>{/each}
				</span>
			{/if}
			{#each context.rows as row (row.key)}
				<div class="category" class:quiet={row.muted || row.empty}>
					<s style:background={row.color}></s>
					<span class="name" title={category(row.label, row.subline)}>{category(row.label, row.subline)}</span>
					<span class="num">{row.empty ? '—' : formatTokenCount(row.tokens)}</span>
					{#if known && !row.empty}<span class="num share">{row.showPercent ? share(row.barPercent) : '—'}</span>{/if}
				</div>
			{/each}
			<div class="category quiet"><s></s><span class="name">Model</span><span class="model">{modelLabel}</span></div>
		</div>
	{:else if view === 'all'}
		{#if !sheet}{@render backTo('All accounts', null)}{/if}
		{#each accounts as a, i (a.id)}
			{@const f = a === current && figure ? figure : usageFigure(a)}
			{#if i > 0 && accounts[i - 1].subscription !== a.subscription}<hr />{/if}
			<button type="button" class="line account" data-pane={a.id} onclick={() => open(a.id)}>
				<span class="who">{@render who(a)}{#if a.inChat}{' '}<span class="tag">In this chat</span>{/if}</span>
				<span class="num {f.kind === 'none' ? 'quiet' : f.severity}">{f.text}{f.suffix}</span>
				{@render go_on()}
			</button>
		{/each}
		{#if hidden.length > 0}
			{#if accounts.length > 0}<hr />{/if}
			{#each hidden as h (h.id)}
				<button type="button" class="show" aria-label="Show {h.label} usage" onclick={() => show(h.id)}>
					<Eye size={13} aria-hidden="true" /><span class="name">Show {h.label}</span>
				</button>
			{/each}
		{/if}
	{:else if account}
		{#if !sheet}{@render backTo(account.name, account)}{/if}
		<div class="details">
			{#each account.slots as slot (slot.type)}{@render windowRow(slot, account.suffix)}{/each}
			{#if account.balance}
				<div class="limit">
					<span class="limit-name">{account.balance.onKey ? 'Left on this key' : 'Balance left'}</span>
					<b class="num" class:danger={account.balance.danger}>{account.balance.amount}</b>
				</div>
			{:else if account.credits}
				<p>{account.credits}</p>
			{/if}
			<div class="meta">
				<span class="meta-text" class:guidance={account.meta.guidance} title={account.meta.title}>{account.meta.text}</span>
				{#if account.link}
					<a href={account.link.href} target="_blank" rel="noopener noreferrer" aria-label={account.link.label} title={account.link.label}>{account.link.text}<ExternalLink size={10} aria-hidden="true" /></a>
				{/if}
				<button type="button" aria-label="Hide {account.label} usage" onclick={() => hide(account.id)}>Hide</button>
			</div>
		</div>
	{:else}
		{#if (current && figure) || unknown}
			<section aria-label="Plan usage">
				{#if current && figure}
				<button type="button" class="hero" data-pane={current.id} onclick={() => open(current.id)}>
					<span class="who">{@render who(current)}</span>
					<span class="big num">
						<span class={figure.severity}>{figure.kind === 'none' && !current.note ? 'No reading yet' : `${figure.text}${figure.suffix}`}</span>
						{@render go_on()}
					</span>
					{#if figure.slot}
						<span class="quiet">{slotName(figure.slot, false)}, {figure.slot.resetText}</span>
						{@render bar(figure.slot.pct ?? 0, figure.severity)}
					{:else if figure.kind === 'balance'}
						<span class="quiet">{current.balance?.onKey ? 'On this key' : 'Account balance'}</span>
					{:else}
						<span class="quiet">{current.pending}</span>
					{/if}
				</button>
				{#if second}
					<button type="button" class="line" title={capital(second.resetText)} onclick={() => open(current.id)}>
						<span class="name quiet">{slotName(second, true)}</span>
						{@render bar(second.pct ?? 0, second.severity)}
						<span class="num {second.pct == null ? 'quiet' : second.severity}">{second.pct == null ? '—' : `${second.pct}%${current.suffix}`}</span>
						{@render go_on()}
					</button>
				{/if}
				{:else if unknown}
				<div class="hero">
					<span class="who"><span class="name" title={unknown.name}>{unknown.name}</span></span>
					<span class="big num">Not reported</span>
					<span class="quiet">{unknown.why}</span>
				</div>
				{/if}
				{#if hasAccounts}{@render allAccounts()}{/if}
			</section>
			<section class="foot" aria-label="This chat">
				<button type="button" class="context-line" data-pane="context" onclick={() => open('context')}>
					{@render contextRing()}
					<span class="context-name"><span>Context</span>{' '}<span class="quiet num">This chat, {usedOf}</span></span>
					<span class="num {context.severity}">{known && context.overLimit ? 'Over' : fullness}</span>
					{@render go_on()}
				</button>
				{#if nextText}<p class="next">{nextText}</p>{/if}
			</section>
		{:else}
			<section aria-label="This chat">
				<button type="button" class="hero" data-pane="context" onclick={() => open('context')}>
					<span class="big num"><span class={context.severity}>{fullness}</span>{@render go_on()}</span>
					<span class="quiet">{known ? `Context window, ${usedOf}` : 'Context window size unknown'}</span>
					{#if known}{@render bar(context.totalPercent, context.severity)}{/if}
				</button>
				{#if nextText}<p class="next lead">{nextText}</p>{/if}
			</section>
			{#if hasAccounts}<section class="foot" aria-label="Plan usage">{@render allAccounts()}</section>{/if}
		{/if}
	{/if}
</div>

<style>
	.pane {
		--hover: color-mix(in oklab, var(--foreground) 6%, transparent);
		--track: color-mix(in oklab, var(--foreground) 13%, transparent);
		--edge: color-mix(in oklab, var(--foreground) 13%, transparent);
		/* The text colour's lightness with no hue, as the ring: a usage colour
		   appears only when it means something. */
		--neutral: color-mix(in oklch, var(--foreground) 80%, transparent);
		min-height: 0;
		max-height: 330px;
		padding: 6px;
		overflow: hidden auto;
		overscroll-behavior: contain;
		scrollbar-width: thin;
		color: var(--foreground);
		font-size: 13px;
		line-height: 1.45;
	}
	@supports (color: oklch(from red l 0 h / 0.8)) {
		.pane { --neutral: oklch(from var(--foreground) l 0 h / 0.8); }
	}

	button {
		margin: 0;
		border: 0;
		border-radius: 6px;
		background: none;
		color: inherit;
		font: inherit;
		text-align: left;
		cursor: pointer;
	}
	:is(button, a):focus-visible { outline: 2px solid var(--ring); outline-offset: -1px; }
	:is(button.hero, .line, .context-line, .back, .show):hover { background: var(--hover); }

	.quiet { color: var(--muted-foreground); font-weight: 400; }
	.warning { color: var(--warning); }
	.danger { color: var(--destructive); }
	.num { font-variant-numeric: tabular-nums; white-space: nowrap; }
	.name { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
	.tag { flex: none; color: var(--muted-foreground); font-size: 11px; font-weight: 400; }
	.pane :global(.usage-chev) { flex: none; color: var(--muted-foreground); }
	p { margin: 0; color: var(--muted-foreground); font-size: 12px; }
	hr { margin: 5px 10px; border: 0; border-top: 1px solid var(--border); }

	.bar { display: flex; height: 3px; border-radius: 999px; background: var(--track); overflow: hidden; }
	.bar i { flex: none; height: 100%; background: var(--neutral); transition: width 420ms var(--spring-move); }
	.bar i.warning { background: var(--warning); }
	.bar i.danger { background: var(--destructive); }

	/* The answer */
	.hero { display: block; width: 100%; padding: 8px 10px 11px; }
	.hero > .quiet { display: block; }
	.hero .who { margin-bottom: 3px; font-weight: 600; line-height: 18px; }
	.hero .bar { height: 5px; margin-top: 9px; }
	.who { display: flex; align-items: baseline; gap: 6px; min-width: 0; }
	.big {
		display: flex;
		align-items: center;
		justify-content: space-between;
		font-size: 20px;
		font-weight: 600;
		line-height: 26px;
		letter-spacing: -0.015em;
	}
	.line {
		display: grid;
		grid-template-columns: 62px minmax(0, 1fr) auto 12px;
		align-items: center;
		gap: 10px;
		width: 100%;
		padding: 6px 10px;
	}
	.line .num { font-weight: 500; }
	.line .num.quiet, .line .num .quiet { font-weight: 400; }
	.line.account { grid-template-columns: minmax(0, 1fr) auto 12px; }
	.line.account[data-pane='all'] { grid-template-columns: auto minmax(0, 1fr) 12px; }
	/* A long name gives way, never the figure after it. */
	.state { display: flex; justify-content: flex-end; min-width: 0; }
	.state > :not(.name) { flex: none; white-space: pre; }

	/* The other part: its own surface, so it never reads as one more row above. */
	.foot { margin: 6px -6px -6px; padding: 6px; border-top: 1px solid var(--edge); background: var(--hover); }
	.context-line {
		display: grid;
		grid-template-columns: 20px minmax(0, 1fr) auto 12px;
		align-items: center;
		gap: 0 10px;
		width: 100%;
		padding: 6px 10px;
		font-weight: 500;
	}
	.context-name, .context-name > span { display: block; min-width: 0; overflow: hidden; text-overflow: ellipsis; }
	.context-name .quiet { font-size: 12px; line-height: 16px; }
	.next { padding: 0 10px 6px 40px; }
	.next.lead { padding: 0 10px 4px; }
	.context-ring { width: 20px; height: 20px; transform: rotate(-90deg); fill: none; stroke-width: 2.4; stroke-linecap: round; }
	.context-ring .track { stroke: color-mix(in oklab, var(--foreground) 28%, transparent); }
	.context-ring.unknown .track { stroke-dasharray: 2.4 2.31; stroke-linecap: butt; }
	.context-ring .fill { stroke: var(--neutral); transition: stroke-dashoffset 300ms var(--spring-move); }
	.context-ring.warning .fill { stroke: var(--warning); }
	.context-ring.danger .fill { stroke: var(--destructive); }

	/* Panes */
	.back { display: flex; align-items: center; gap: 6px; width: 100%; padding: 6px 8px; font-weight: 600; }
	.back :global(svg) { flex: none; color: var(--muted-foreground); }
	.back .tag { margin-left: auto; font-size: 12px; }
	.back .tag.num { font-size: 13px; }
	.show { display: flex; align-items: center; gap: 8px; width: 100%; padding: 4px 8px; color: var(--muted-foreground); font-size: 12px; }
	.show :global(svg) { flex: none; }
	.show:hover { color: var(--foreground); }
	.details { display: grid; grid-template-columns: minmax(0, 1fr); gap: 9px; padding: 5px 10px 8px; }
	.context-details { gap: 6px; }
	.context-details .bar { height: 4px; }
	/* When a name and its reset do not fit one line, the reset and figure take
	   the next one together. */
	.limit { display: flex; flex-wrap: wrap; justify-content: space-between; gap: 0 10px; font-size: 12px; }
	.limit-name { max-width: 100%; overflow-wrap: anywhere; }
	.limit > .num { margin-left: auto; }
	.limit .num > .quiet { margin-right: 4px; }
	.limit b { font-weight: 600; }
	.limit .bar { flex-basis: 100%; margin-top: 4px; }
	.meta { display: flex; align-items: center; gap: 12px; min-height: 20px; color: var(--muted-foreground); font-size: 12px; }
	/* Often the only explanation of a missing figure, so it wraps, never cuts. */
	.meta .meta-text { flex: 1; min-width: 0; overflow-wrap: anywhere; line-height: 16px; }
	.meta .guidance { color: var(--foreground); }
	.meta :is(a, button) { display: inline-flex; align-items: center; gap: 4px; padding: 0; border-radius: 6px; color: inherit; white-space: nowrap; }
	.meta :is(a, button):hover { color: var(--foreground); }
	.category { display: flex; align-items: center; gap: 8px; color: var(--muted-foreground); font-size: 12px; }
	.category s { flex: none; width: 7px; height: 7px; border-radius: 2px; }
	.category .name { flex: 1; }
	.category .share { flex: none; width: 40px; color: var(--foreground); text-align: right; }
	.category.quiet .share { color: inherit; }
	.category .model { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

	.sr-only {
		position: absolute;
		width: 1px;
		height: 1px;
		overflow: hidden;
		clip-path: inset(50%);
		white-space: nowrap;
	}

	/* ── In a phone sheet: its type, its edges, no box and no hover ─────── */
	.sheet { max-height: none; padding: 0; overflow: visible; font-size: 17px; }
	.sheet button { transition: opacity var(--dur-quick) ease; -webkit-tap-highlight-color: transparent; }
	.sheet :is(button.hero, .line, .context-line, .show):hover { background: none; }
	.sheet button:active { opacity: 0.45; transition: none; }
	.sheet :is(button, a):focus-visible { outline-offset: 2px; border-radius: 10px; }
	.sheet :global(.usage-chev) { width: 16px; height: 16px; }
	.sheet :is(.hero > .quiet, .line .quiet, .tag, p, .show, .category, .limit .num, .meta, .context-name .quiet) { font-size: 15px; line-height: 1.4; }
	/* No tooltip under a finger: a name wraps instead of being cut. */
	.sheet :is(.who, .category, .show, .limit) .name, .sheet .category .model { overflow: visible; overflow-wrap: anywhere; white-space: normal; }
	.sheet .who { flex-wrap: wrap; gap: 0 8px; }
	.sheet .hero { padding: 0 0 14px; text-wrap: pretty; }
	.sheet .hero .who { line-height: 24px; }
	.sheet .big { font-size: 28px; line-height: 1.25; letter-spacing: -0.022em; overflow-wrap: anywhere; white-space: normal; }
	.sheet .hero .bar { height: 6px; margin-top: 12px; }
	.sheet .line { grid-template-columns: auto minmax(0, 1fr) auto 16px; gap: 16px; min-height: 52px; padding: 8px 0; }
	.sheet .line.account { grid-template-columns: minmax(40%, 1fr) auto 16px; }
	.sheet .line.account[data-pane='all'] { grid-template-columns: fit-content(45%) minmax(0, 1fr) 16px; }
	/* With large text a name and its figure wrap; neither is cut or covered. */
	.sheet .line.account > .name, .sheet .context-name > span { overflow: visible; white-space: normal; }
	.sheet :is(.line.account, .context-line) > .num { white-space: normal; text-align: right; }
	.sheet .state { flex-wrap: wrap; align-items: baseline; }
	.sheet .state > .name { flex: 1 1 4em; }
	.sheet .line > .bar { height: 4px; }
	/* A menu of plain rows has no lines: a gap parts plans from keys. */
	.sheet hr { margin: 12px 0 0; border: 0; }
	/* The bottom of the sheet, from edge to edge. */
	.sheet .foot { margin: 10px -24px -16px; padding: 8px 24px 12px; }
	.sheet .context-line { grid-template-columns: 24px minmax(min-content, 1fr) auto 16px; gap: 0 16px; min-height: 60px; padding: 8px 0; }
	.sheet .context-ring { width: 24px; height: 24px; }
	/* The tokens have the row's width to themselves, under the name and its figure. */
	.sheet .context-name { display: contents; }
	.sheet .context-name .quiet { grid-area: 2 / 2 / auto / 4; }
	.sheet .context-line :is(.context-ring, :global(.usage-chev)) { grid-row: 1 / 3; }
	.sheet .context-line :global(.usage-chev) { grid-column: 4; }
	.sheet .next { padding: 0 0 8px 40px; }
	.sheet .next.lead { padding-left: 0; }
	.sheet .show { gap: 12px; min-height: 52px; padding: 8px 0; }
	.sheet .show :global(svg) { width: 18px; height: 18px; }
	.sheet .details { gap: 16px; padding: 0; }
	.sheet .context-details { gap: 10px; }
	.sheet .context-details .bar { height: 6px; margin-bottom: 4px; }
	/* The name and its figure on one line, the reset under them. */
	.sheet .limit { align-items: baseline; font-size: 17px; }
	.sheet .limit-name { flex: 1; min-width: 60%; text-wrap: balance; }
	.sheet .limit span.num { display: contents; }
	.sheet .limit .num > .quiet:first-child { order: 1; flex-basis: 100%; white-space: normal; }
	.sheet .limit .num > .quiet:first-child::first-letter { text-transform: uppercase; }
	.sheet .limit .bar { order: 2; height: 4px; margin-top: 8px; }
	/* When it was checked, then the link and Hide on a row of their own. */
	.sheet .meta { flex-wrap: wrap; }
	.sheet .meta .meta-text { flex: 1 0 100%; line-height: 1.4; }
	.sheet .meta :is(a, button) { min-height: 44px; }
	.sheet .meta button { justify-content: flex-end; min-width: 44px; margin-left: auto; }
	.sheet .category { gap: 10px; }
	.sheet .category s { width: 9px; height: 9px; }
	.sheet .category .share { width: auto; min-width: 3.4em; }

	/* A finger, on the phone or in a tablet's browser. */
	@media (hover: none), (pointer: coarse) {
		:is(.line, .context-line, .back, .show) { min-height: 44px; }
		.meta :is(a, button) { min-height: 44px; }
	}
	@media (prefers-reduced-motion: reduce) {
		.bar i, .context-ring .fill { transition: none; }
	}
</style>
