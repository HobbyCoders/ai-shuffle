<script lang="ts">
	/**
	 * The desktop popover behind the context ring. The answer comes first: what
	 * is left of the plan this chat runs on, under the provider's name, then its
	 * other accounts. The chat's own context is a separate part at the bottom,
	 * beside the ring that opened it, so it never reads as part of a provider's
	 * usage. Everything else is one or two panes in.
	 *
	 * Mounted while open, so it always opens on the main screen. ContextUsageBar
	 * owns the readings, the position and closing.
	 */
	import { tick } from 'svelte';
	import { ChevronLeft, ChevronRight, ExternalLink, Eye } from 'lucide-svelte';
	import { reducedMotion } from '$lib/motion/spring';
	import { formatTokenCount, isWindowKnown, type ContextBreakdown } from './context-usage';
	import { accountPlan as plan, slotName, usageFigure, type UsageAccount, type UsageSlot } from './usage-account';

	interface Props {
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
		shift: number;
		element?: HTMLDivElement | null;
		onHide: (id: string) => void;
		onShow: (id: string) => void;
	}

	let {
		accounts, current, unknown = null, hidden, context, nextWindow, modelLabel, shift,
		element = $bindable(null), onHide, onShow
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
		const from = element?.offsetHeight ?? 0;
		opened = next;
		await tick();
		if (!element || !paneEl) return;
		paneEl.scrollTop = 0;
		if (!reducedMotion() && typeof element.animate === 'function') {
			const to = element.offsetHeight;
			if (Math.abs(from - to) > 1) element.animate([{ height: `${from}px` }, { height: `${to}px` }], { duration: 300, easing: SPRING });
			paneEl.animate([{ opacity: 0, transform: `translateX(${direction * 22}px)` }, { opacity: 1, transform: 'none' }], { duration: 260, easing: SPRING });
		}
		paneEl.querySelector<HTMLElement>(focus)?.focus({ preventScroll: direction === 1 });
	}
	const opener = (id: string) => `[data-pane=${JSON.stringify(id)}]`;
	const open = (id: string) => go([...trail, id], 1, '.back');
	const back = () => go(trail.slice(0, -1), -1, opener(view));

	function hide(id: string) {
		onHide(id);
		void go(['all'], -1, '.back');
	}
	async function show(id: string) {
		onShow(id);
		await tick();
		paneEl?.querySelector<HTMLElement>(opener(id))?.focus();
	}

	// ── Main screen ───────────────────────────────────────────────────────
	const figure = $derived(current ? usageFigure(current) : null);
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

<div
	class="usage-popover"
	bind:this={element}
	style:transform="translateX({shift}px)"
	role="dialog"
	aria-label="Context and usage"
>
	<div class="pane" bind:this={paneEl}>
		{#if view === 'context'}
			{@render backTo('Context', null)}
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
			{@render backTo('All accounts', null)}
			{#each accounts as a, i (a.id)}
				{@const f = usageFigure(a)}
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
			{@render backTo(account.name, account)}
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
</div>

<style>
	/* Opens upward and inward from the ring. ContextUsageBar measures the room
	   the chat column leaves; a short window scrolls inside. */
	.usage-popover {
		--hover: color-mix(in oklab, var(--foreground) 6%, transparent);
		--track: color-mix(in oklab, var(--foreground) 13%, transparent);
		--edge: color-mix(in oklab, var(--foreground) 13%, transparent);
		/* The text colour's lightness with no hue, as the ring: a usage colour
		   appears only when it means something. */
		--neutral: color-mix(in oklch, var(--foreground) 80%, transparent);
		position: absolute;
		right: 0;
		bottom: calc(100% + 6px);
		z-index: 50;
		box-sizing: border-box;
		display: flex;
		flex-direction: column;
		width: min(308px, var(--usage-popover-room, calc(100vw - 24px)));
		max-height: min(var(--usage-popover-height, calc(100dvh - 24px)), calc(100dvh - 24px));
		overflow: hidden;
		border: 1px solid var(--edge);
		border-radius: var(--radius-card);
		background: var(--popover);
		color: var(--foreground);
		box-shadow: var(--shadow-l);
		font-size: 13px;
		line-height: 1.45;
		/* Position corrections must be immediate, not globally animated. */
		transition: none;
	}
	@supports (color: oklch(from red l 0 h / 0.8)) {
		.usage-popover { --neutral: oklch(from var(--foreground) l 0 h / 0.8); }
	}
	.pane {
		min-height: 0;
		max-height: 330px;
		padding: 6px;
		overflow: hidden auto;
		overscroll-behavior: contain;
		scrollbar-width: thin;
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
	.usage-popover :global(.usage-chev) { flex: none; color: var(--muted-foreground); }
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
	/* A finger on a tablet's browser, which gets this popover too. */
	@media (hover: none), (pointer: coarse) {
		:is(.line, .context-line, .back, .show) { min-height: 44px; }
		.meta :is(a, button) { min-height: 44px; }
	}
	@media (prefers-reduced-motion: reduce) {
		.bar i, .context-ring .fill { transition: none; }
	}
</style>
