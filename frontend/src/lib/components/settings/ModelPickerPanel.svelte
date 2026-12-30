<script lang="ts">
	/**
	 * ModelPickerPanel — the T3 Code-style picker body shared by the profile /
	 * agent editor (`ModelPicker`), the chat composer dock (`ControlsDock`)
	 * and any other popover that needs to choose a model.
	 *
	 * Layout mirrors T3's `ModelPickerContent`:
	 *   ┌──────┬──────────────────────────────┐
	 *   │ ★    │ 🔍 Search models…            │
	 *   │ ──── ├──────────────────────────────┤
	 *   │ (C)  │ Fable                     ☆  │
	 *   │ (O)  │ (C) Claude · max             │
	 *   │ (G)  │ Opus                      ★  │
	 *   │      │ (C) Claude · max             │
	 *   └──────┴──────────────────────────────┘
	 * A narrow icon rail on the LEFT lists Favorites plus one brand glyph per
	 * provider group; the RIGHT column is a borderless search box over a flat
	 * list of two-line rows (model name / provider glyph + brand · auth). The
	 * rail is hidden while searching (results span every provider) and when
	 * there is only one group to choose from.
	 *
	 * CONTROLLED: renders from `value`, emits via `onSelect`. The panel has no
	 * trigger and no positioning — the parent owns the popover chrome and sizes
	 * the panel via `--mpp-height` / `--mpp-width`.
	 */
	import Slider from '$lib/components/ui/Slider.svelte';
	import { Check, Lock, Search, Star } from 'lucide-svelte';
	import { onDestroy, onMount, tick, untrack } from 'svelte';
	import ProviderGlyph from './ProviderGlyph.svelte';
	import type { PickerGroup, PickerOption } from '$lib/constants/model-picker';
	import { matchesPickerQuery } from '$lib/constants/model-picker';
	import {
		CONTEXT_CAP_STEP,
		CONTEXT_CAP_UNIT,
		clampStandardCap,
		formatContextTokens,
		getModelContextControl,
		standardCapPresets,
		type ContextWindowChoice
	} from '$lib/constants/model-context';
	import {
		getFavoriteModels,
		isFavoriteModel,
		toggleFavoriteModel
	} from '$lib/stores/modelFavorites.svelte';
	import {
		MODEL_WINDOW_MAX,
		MODEL_WINDOW_MIN,
		getModelWindowInfo,
		saveModelWindow
	} from '$lib/stores/model-window';
	import { canFocusModelSearch, keepFocusOnPanelPress, notePanelPointer } from './model-picker-focus';
	import { registryLoadState } from '$lib/constants/models';

	interface ExtraRow {
		value: string;
		label: string;
	}

	interface Props {
		groups: PickerGroup[];
		options: PickerOption[];
		value: string;
		onSelect: (value: string) => void;
		/** Rows pinned above the list in every view (e.g. "Unavailable as subagent"). */
		leadingRows?: ExtraRow[];
		/** Rows pinned below the list in every view (e.g. "Custom…"). */
		trailingRows?: ExtraRow[];
		/** One-line warning rendered above the list (e.g. a reroute explanation). */
		notice?: string;
		ariaLabel?: string;
		showFavorites?: boolean;
		/** Optional session context control. Omit both props on profile-only pickers. */
		contextChoice?: ContextWindowChoice;
		onContextChoiceSelect?: (choice: ContextWindowChoice) => void;
		/**
		 * The Standard cap in effect (tokens). With `onContextStandardChange` it
		 * makes Standard adjustable, from the family default up to just below the
		 * full window. Extended is always the model's full window and not editable.
		 */
		contextStandardTokens?: number | null;
		onContextStandardChange?: (tokens: number) => void | Promise<void>;
		/** Escape pressed inside the search box. */
		onRequestClose?: () => void;
		/**
		 * The panel was just opened by the owner (a popover, not an inline card):
		 * focus the search box so the arrow keys move the highlight at once.
		 * Skipped on touch-first devices, where it would raise the keyboard.
		 */
		focusSearchOnOpen?: boolean;
		/**
		 * The phone's Model sheet: the panel is part of one scrolling body
		 * (`scrollRoot`). Its height limit is lifted and its list does not scroll
		 * by itself: the body opens on the model in use. The search row holds to
		 * the top and carries a jump to Context limit, whose heading names the
		 * model; and the row Enter will choose is outlined while a search is typed.
		 */
		sheet?: boolean;
		/** With `sheet`: the element that scrolls the panel. */
		scrollRoot?: HTMLElement | null;
		/**
		 * The options come from the caller's own, already loaded catalog (a
		 * voice or media list), not the chat model registry, so the registry's
		 * loading or failed state says nothing about why the list is empty.
		 */
		catalogReady?: boolean;
	}

	let {
		groups,
		options,
		value,
		onSelect,
		leadingRows = [],
		trailingRows = [],
		notice,
		ariaLabel = 'Model',
		showFavorites = true,
		contextChoice,
		onContextChoiceSelect,
		contextStandardTokens = null,
		onContextStandardChange,
		onRequestClose,
		focusSearchOnOpen = false,
		sheet = false,
		scrollRoot = null,
		catalogReady = false
	}: Props = $props();

	let query = $state('');
	let searchEl = $state<HTMLInputElement | null>(null);
	let listEl = $state<HTMLDivElement | null>(null);
	// True while rows continue below the visible part of the list: the list
	// then fades its last 16px, so a row never looks cut off at the edge.
	let moreBelow = $state(false);
	function measureMoreBelow() {
		if (!listEl) return;
		moreBelow = listEl.scrollTop + listEl.clientHeight < listEl.scrollHeight - 1;
	}
	$effect(() => {
		const el = listEl;
		if (!el) return;
		measureMoreBelow();
		const ro = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(measureMoreBelow);
		ro?.observe(el);
		const mo = typeof MutationObserver === 'undefined' ? null : new MutationObserver(measureMoreBelow);
		mo?.observe(el, { childList: true, subtree: true });
		return () => { ro?.disconnect(); mo?.disconnect(); };
	});

	onMount(() => {
		if (focusSearchOnOpen && canFocusModelSearch()) searchEl?.focus({ preventScroll: true });
	});

	const isSearching = $derived(query.trim().length > 0);
	// An empty list before the catalog arrives is not an empty catalog.
	const catalogState = $derived(catalogReady ? 'ready' : registryLoadState());

	// Favorites that actually exist in this panel's catalog (a pin made in the
	// chat dock for a provider this scoped picker can't offer is simply skipped).
	const favoriteOptions = $derived(
		(showFavorites ? getFavoriteModels() : [])
			.map((v) => options.find((o) => o.value === v))
			.filter((o): o is PickerOption => o != null)
	);
	const groupsByKey = $derived(new Map(groups.map((group) => [group.key, group])));
	/** The host opted into the context section and the value is one of its models. */
	const contextHosted = $derived(
		onContextChoiceSelect != null && options.some(option => option.value === value)
	);
	const contextControl = $derived(
		contextHosted && contextChoice ? getModelContextControl(value) : null
	);
	/**
	 * Every other hosted model still gets the section: one known window, or an
	 * unknown one (never guessed). Its window is the provider entry's own
	 * `context_window`, which the owner can set from here.
	 */
	const modelWindow = $derived.by(() => {
		if (!contextHosted || contextControl) return null;
		const info = getModelWindowInfo(value);
		return info && info.kind !== 'choice' ? info : null;
	});

	// ---- visible rows ---------------------------------------------------------
	// One list: Favorites first, then each provider under a quiet text heading.
	// A favorite appears once, so the list never shows two checks for one model
	// and a name always finds exactly one row.
	interface Section {
		key: string;
		name: string;
		subtext?: string;
		options: PickerOption[];
	}

	const matching = $derived(isSearching ? options.filter((o) => matchesPickerQuery(o, query)) : options);
	const sections = $derived.by<Section[]>(() => {
		const favorites = new Set(favoriteOptions.map((o) => o.value));
		const out: Section[] = [];
		const pinned = favoriteOptions.filter((o) => matching.includes(o));
		if (pinned.length) out.push({ key: '__favorites__', name: 'Favorites', options: pinned });
		for (const g of groups) {
			const rows = matching.filter((o) => o.groupKey === g.key && !favorites.has(o.value));
			if (rows.length) out.push({ key: g.key, name: g.name, subtext: g.subtext ?? undefined, options: rows });
		}
		return out;
	});
	const visibleOptions = $derived(sections.flatMap((section) => section.options));
	const visibleLeading = $derived(isSearching ? [] : leadingRows);
	const visibleTrailing = $derived(isSearching ? [] : trailingRows);

	// The list opens on the current model, wherever it sits (a sheet: below).
	$effect(() => {
		if (!listEl || sheet) return;
		const row = listEl.querySelector<HTMLElement>('[aria-selected="true"]');
		if (!row) return;
		const list = listEl.getBoundingClientRect();
		const box = row.getBoundingClientRect();
		if (box.bottom > list.bottom) listEl.scrollTop += box.bottom - list.bottom + 32;
	});

	// ---- keyboard navigation --------------------------------------------------
	// Flat index across leading → options → trailing so ↑/↓ + Enter work from the
	// search box without moving focus off it (T3 behaviour).
	const rowValues = $derived<string[]>([
		...visibleLeading.map((r) => r.value),
		...visibleOptions.filter((o) => !o.disabled).map((o) => o.value),
		...visibleTrailing.map((r) => r.value)
	]);
	let highlighted = $state<string | null>(null);
	/** The arrow keys moved the cursor: only then does it draw an outline. */
	let keyboardCursor = $state(false);
	/**
	 * The outline is drawn: after an arrow key, and in a sheet from a search's
	 * first letter, so the row Enter will choose is always the outlined one.
	 */
	const cursorShown = $derived(keyboardCursor || (sheet && isSearching));
	const effectiveHighlighted = $derived(
		highlighted !== null && rowValues.includes(highlighted)
			? highlighted
			: rowValues.includes(value)
				? value
				: (rowValues[0] ?? null)
	);

	const rowId = (optionValue: string) => `${editorId}-row-${rowValues.indexOf(optionValue)}`;

	async function moveHighlight(delta: number) {
		if (rowValues.length === 0) return;
		const idx = effectiveHighlighted !== null ? rowValues.indexOf(effectiveHighlighted) : -1;
		const next = (idx + delta + rowValues.length) % rowValues.length;
		highlighted = rowValues[next];
		keyboardCursor = true;
		await revealHighlighted();
	}

	async function revealHighlighted() {
		await tick();
		[...(listEl?.querySelectorAll<HTMLElement>('[data-value]') ?? [])]
			.find((row) => row.dataset.value === effectiveHighlighted)
			?.scrollIntoView?.({ block: 'nearest' });
	}

	function onSearchKeydown(e: KeyboardEvent) {
		if (e.key === 'ArrowDown') {
			e.preventDefault();
			void moveHighlight(1);
		} else if (e.key === 'ArrowUp') {
			e.preventDefault();
			void moveHighlight(-1);
		} else if (e.key === 'Enter') {
			if (effectiveHighlighted !== null) {
				e.preventDefault();
				onSelect(effectiveHighlighted);
			}
		} else if (e.key === 'Escape') {
			if (query) {
				e.preventDefault();
				e.stopPropagation();
				query = '';
			} else if (onRequestClose) {
				e.preventDefault();
				e.stopPropagation();
				onRequestClose();
			}
		}
	}

	// ---- sheet mode -----------------------------------------------------------
	let panelEl = $state<HTMLDivElement | null>(null);
	let contextEl = $state<HTMLDivElement | null>(null);
	/** The model in use, named by the Context limit heading and the jump. */
	const currentLabel = $derived(options.find((o) => o.value === value)?.label ?? 'this model');
	/** The picker shows a Context limit section (the markup's own condition). */
	const contextShown = $derived(!!(contextControl && contextChoice && onContextChoiceSelect) || !!modelWindow);

	/** Height of the search row that holds to the top, where the rows go under it. */
	const stuckHeight = () => panelEl?.querySelector<HTMLElement>('.mpp-search')?.offsetHeight ?? 0;

	/**
	 * The sheet opens on the model in use: out of view, it is brought to the
	 * middle. Once, as soon as the catalog has it; a star or a pick never moves
	 * the list afterwards. A search does, only to show the row Enter will choose.
	 */
	let openedOnModel = false;
	$effect(() => {
		if (!sheet || openedOnModel || !scrollRoot || !listEl || !visibleOptions.length) return;
		openedOnModel = true;
		const row = listEl.querySelector<HTMLElement>('[aria-selected="true"]');
		if (!row) return;
		const body = scrollRoot.getBoundingClientRect();
		const box = row.getBoundingClientRect();
		const top = body.top + stuckHeight();
		if (box.top >= top && box.bottom <= body.bottom) return;
		scrollRoot.scrollTop += (box.top + box.bottom) / 2 - (top + body.bottom) / 2;
	});

	$effect(() => {
		if (sheet && query.trim()) void untrack(revealHighlighted);
	});

	// Large text puts the jump on a line of its own: what is scrolled to still
	// lands below the search row, whatever its height.
	$effect(() => {
		const search = sheet ? panelEl?.querySelector('.mpp-search') : null;
		if (!search || typeof ResizeObserver === 'undefined') return;
		const observer = new ResizeObserver(() => panelEl?.style.setProperty('--mpp-stuck', `${stuckHeight()}px`));
		observer.observe(search);
		return () => observer.disconnect();
	});

	/** A tap on the search box brings it to the top of the sheet, results under it. */
	function bringSearchToTop() {
		if (!sheet || !scrollRoot || !panelEl) return;
		const gap = panelEl.getBoundingClientRect().top - scrollRoot.getBoundingClientRect().top;
		if (gap > 0) scrollRoot.scrollTop += gap;
	}

	/**
	 * The search row's jump: scroll the sheet to Context limit and put focus
	 * there. On the chosen limit, else the editor's button, else the section.
	 */
	function jumpToContext() {
		const section = contextEl;
		if (!section) return;
		const calm = typeof matchMedia === 'function' && matchMedia('(prefers-reduced-motion: reduce)').matches;
		section.scrollIntoView?.({ block: 'start', behavior: calm ? 'auto' : 'smooth' });
		(section.querySelector<HTMLElement>('[role="radio"][aria-checked="true"], .mpp-cap-adjust') ?? section).focus({ preventScroll: true });
	}

	/**
	 * In a sheet the keyboard takes room from below the scrolling body: keep a
	 * focused limit field in view, now and as the keyboard comes up.
	 */
	function keepFieldInView(e: FocusEvent) {
		if (!sheet) return;
		const field = e.currentTarget as HTMLElement;
		const show = () => requestAnimationFrame(() => {
			if (document.activeElement === field) field.scrollIntoView?.({ block: 'nearest' });
		});
		show();
		const viewport = window.visualViewport;
		if (!viewport) return;
		stopKeepingInView?.();
		viewport.addEventListener('resize', show);
		const stop = () => {
			viewport.removeEventListener('resize', show);
			field.removeEventListener('blur', stop);
			if (stopKeepingInView === stop) stopKeepingInView = null;
		};
		stopKeepingInView = stop;
		field.addEventListener('blur', stop);
	}
	/** Set while a limit field has focus. A sheet closed with the field focused removes it without a blur. */
	let stopKeepingInView: (() => void) | null = null;
	onDestroy(() => stopKeepingInView?.());

	async function toggleFavorite(e: MouseEvent, optionValue: string) {
		e.stopPropagation();
		toggleFavoriteModel(optionValue);
		// The row moves in or out of Favorites, so the pressed star is a new
		// element: keep focus on its star instead of dropping it on the page.
		await tick();
		[...(listEl?.querySelectorAll<HTMLElement>('[data-value]') ?? [])]
			.find((row) => row.dataset.value === optionValue)
			?.querySelector<HTMLButtonElement>('.mpp-fav')
			?.focus();
	}

	function onContextKeydown(e: KeyboardEvent) {
		if (!['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown', 'Home', 'End'].includes(e.key)) return;
		e.preventDefault();
		e.stopPropagation();
		// A group of one: arrows keep focus on the only radio and change nothing.
		if (!contextControl) return;
		const next: ContextWindowChoice = e.key === 'Home' ? 'standard'
			: e.key === 'End' ? '1m'
			: contextChoice === 'standard' ? '1m' : 'standard';
		onContextChoiceSelect?.(next);
		(e.currentTarget as HTMLElement)
			.querySelector<HTMLButtonElement>(`[data-context-choice="${next}"]`)?.focus();
	}

	// ---- Standard cap editor --------------------------------------------------
	// Standard is a cap the owner can raise: the slider snaps to a 10K grid,
	// the field takes any whole-K value in range, and Extended stays the full
	// window. A local draft keeps the control responsive while the chat's
	// run-settings save is in flight; it drops back to the prop once saved.
	const editorId = $props.id();
	/** Arrow keys arrive in bursts; save the settled value, not every step. */
	const KEY_COMMIT_DELAY_MS = 300;
	const PAGE_STEP = 100_000;

	const capEditable = $derived(
		contextControl != null && onContextStandardChange != null
			&& contextControl.standardMaxTokens > contextControl.standardTokens
	);
	const savedCap = $derived(
		contextControl ? clampStandardCap(contextControl, contextStandardTokens ?? contextControl.standardTokens) : 0
	);
	let capDraft = $state<number | null>(null);
	const shownCap = $derived(contextControl ? (capDraft ?? savedCap) : 0);
	const capRaised = $derived(contextControl != null && shownCap > contextControl.standardTokens);
	const capPresets = $derived(contextControl ? standardCapPresets(contextControl) : []);

	let capEditorOpen = $state(false);
	let capText = $state('');
	let capTextFocused = $state(false);
	let capError = $state<string | null>(null);
	let capTimer: ReturnType<typeof setTimeout> | null = null;
	let pendingCap: number | null = null;

	// The field mirrors the cap in effect unless the owner is typing in it.
	$effect(() => {
		const whole = String(Math.round(shownCap / CONTEXT_CAP_UNIT));
		if (!capTextFocused) capText = whole;
	});

	async function commitCap(tokens: number) {
		if (!contextControl || !onContextStandardChange) return;
		const next = clampStandardCap(contextControl, tokens);
		// A direct pick supersedes any arrow-key burst still waiting to save.
		if (capTimer) clearTimeout(capTimer);
		capTimer = null;
		pendingCap = null;
		capDraft = next;
		capError = null;
		try {
			await onContextStandardChange(next);
		} finally {
			// A newer drag may have started meanwhile; only clear our own draft.
			if (capDraft === next) capDraft = null;
		}
	}

	function flushCapCommit() {
		if (capTimer) clearTimeout(capTimer);
		capTimer = null;
		const tokens = pendingCap;
		pendingCap = null;
		if (tokens != null) void commitCap(tokens);
	}

	function scheduleCapCommit(tokens: number) {
		capDraft = tokens;
		pendingCap = tokens;
		if (capTimer) clearTimeout(capTimer);
		capTimer = setTimeout(flushCapCommit, KEY_COMMIT_DELAY_MS);
	}

	onDestroy(flushCapCommit);

	/** Pointer positions snap to the 10K grid; the range ends stay reachable. */
	function snapCap(tokens: number): number {
		if (!contextControl) return tokens;
		const { standardTokens: min, standardMaxTokens: max } = contextControl;
		if (tokens <= min) return min;
		if (tokens >= max) return max;
		return clampStandardCap(contextControl, Math.round(tokens / CONTEXT_CAP_STEP) * CONTEXT_CAP_STEP);
	}

	/** One grid step up or down from `from`, landing on the grid (272K → 280K). */
	function stepCap(from: number, direction: 1 | -1, size: number): number {
		if (!contextControl) return from;
		const target = direction > 0
			? Math.floor(from / size) * size + size
			: Math.ceil(from / size) * size - size;
		return clampStandardCap(contextControl, target);
	}

	function onCapSliderKeydown(e: KeyboardEvent) {
		if (!contextControl) return;
		let next: number | null = null;
		if (e.key === 'ArrowRight' || e.key === 'ArrowUp') next = stepCap(shownCap, 1, CONTEXT_CAP_STEP);
		else if (e.key === 'ArrowLeft' || e.key === 'ArrowDown') next = stepCap(shownCap, -1, CONTEXT_CAP_STEP);
		else if (e.key === 'PageUp') next = stepCap(shownCap, 1, PAGE_STEP);
		else if (e.key === 'PageDown') next = stepCap(shownCap, -1, PAGE_STEP);
		else if (e.key === 'Home') next = contextControl.standardTokens;
		else if (e.key === 'End') next = contextControl.standardMaxTokens;
		if (next == null) return;
		e.preventDefault();
		e.stopPropagation();
		if (next !== shownCap) scheduleCapCommit(next);
	}

	function onCapSliderChange(e: Event) {
		void commitCap(snapCap(Number((e.currentTarget as HTMLInputElement).value)));
	}

	/**
	 * Free entry in K tokens: `450`, `450k`, `0.5m`, `1.2M`. A bare number of
	 * 10,000 or more is read as raw tokens, so pasting `450000` works too.
	 */
	function parseCapText(text: string): number | null {
		const match = text.trim().toLowerCase().replace(/[,_\s]/g, '')
			.match(/^(\d+(?:\.\d+)?)(k|m)?(?:tokens?)?$/);
		if (!match) return null;
		const amount = Number(match[1]);
		const tokens = match[2] === 'm' ? amount * 1_000_000
			: match[2] === 'k' || amount < 10_000 ? amount * CONTEXT_CAP_UNIT
			: amount;
		return Number.isFinite(tokens) && tokens > 0 ? Math.round(tokens) : null;
	}

	function capProblem(tokens: number | null): string | null {
		if (!contextControl) return null;
		if (tokens == null) return 'Enter a size in K tokens, like 450.';
		if (tokens < contextControl.standardTokens) {
			return `Standard can't go below ${contextControl.standardLabel}.`;
		}
		if (tokens > contextControl.standardMaxTokens) {
			return `Up to ${formatContextTokens(contextControl.standardMaxTokens)}. `
				+ `For the full ${contextControl.extendedLabel}, choose Extended.`;
		}
		return null;
	}

	function onCapTextInput() {
		capError = capText.trim() ? capProblem(parseCapText(capText)) : null;
	}

	function submitCapText(): boolean {
		const tokens = parseCapText(capText);
		const problem = capProblem(tokens);
		capError = problem;
		if (problem || tokens == null) return false;
		if (!contextControl) return false;
		const next = clampStandardCap(contextControl, tokens);
		if (next !== shownCap) void commitCap(next);
		capText = String(Math.round(next / CONTEXT_CAP_UNIT));
		return true;
	}

	function onCapTextKeydown(e: KeyboardEvent) {
		if (e.key === 'Enter') {
			e.preventDefault();
			e.stopPropagation();
			submitCapText();
		} else if (e.key === 'Escape' && (capError || capText !== String(Math.round(shownCap / CONTEXT_CAP_UNIT)))) {
			// Revert the field first; a second Escape closes the popover as usual.
			e.preventDefault();
			e.stopPropagation();
			capText = String(Math.round(shownCap / CONTEXT_CAP_UNIT));
			capError = null;
		}
	}

	function onCapTextBlur() {
		capTextFocused = false;
		// An invalid entry is dropped on blur: the field shows the cap in effect.
		if (!submitCapText()) {
			capError = null;
			capText = String(Math.round(shownCap / CONTEXT_CAP_UNIT));
		}
	}

	function pickCapPreset(tokens: number) {
		capError = null;
		if (tokens !== shownCap) void commitCap(tokens);
	}

	// ---- Model limit editor (one known window, or none) ------------------------
	// The window is the provider entry's own `context_window`: the turn runs and
	// compacts against it, the usage meter divides by it. Saving writes that
	// entry (as Settings → Providers does) and re-reads the registry.
	let winEditorOpen = $state(false);
	let winText = $state('');
	let winTextFocused = $state(false);
	/** True once the owner typed in the field since it last showed the saved window. */
	let winDirty = $state(false);
	let winError = $state<string | null>(null);
	let winSaving = $state(false);
	let winDraft = $state<number | null>(null);
	const shownWindow = $derived(winDraft ?? modelWindow?.window ?? null);
	/** Hosts that let Standard be adjusted let a single window be set too. */
	const winEditable = $derived(!!modelWindow?.editable && onContextStandardChange != null);
	const winPresets = $derived.by(() => {
		const sizes = [64_000, 128_000, 200_000, 256_000, 400_000, 1_000_000, 2_000_000];
		const current = modelWindow?.window;
		if (!current) return [128_000, 200_000, 256_000, 1_000_000];
		return [...sizes.filter((size) => size < current).slice(-3), current];
	});

	// A different model starts with the editor closed and no stale draft.
	let winModel = '';
	$effect(() => {
		if (value === winModel) return;
		winModel = value;
		winEditorOpen = false;
		winError = null;
		winDraft = null;
		winDirty = false;
	});

	$effect(() => {
		const whole = shownWindow ? String(Math.round(shownWindow / CONTEXT_CAP_UNIT)) : '';
		if (!winTextFocused) winText = whole;
	});

	function windowProblem(tokens: number | null): string | null {
		if (tokens == null) return 'Enter a size in K tokens, like 128.';
		if (tokens < MODEL_WINDOW_MIN) return `At least ${formatContextTokens(MODEL_WINDOW_MIN)}.`;
		if (tokens > MODEL_WINDOW_MAX) return `Up to ${formatContextTokens(MODEL_WINDOW_MAX)}.`;
		return null;
	}

	/**
	 * Save `tokens` exactly as given: a quick size keeps its exact value and
	 * the field's whole-K entry is already whole. The window in effect is a
	 * no-op, so re-picking 1.05M never rewrites 1,048,576 as 1,049,000.
	 */
	async function commitWindow(tokens: number) {
		const info = modelWindow;
		if (!winEditable || !info?.providerId) return;
		const next = Math.round(tokens);
		if (next === (winDraft ?? info.window)) return;
		winDraft = next;
		winError = null;
		winSaving = true;
		try {
			await saveModelWindow(info.providerId, info.modelId, next);
		} catch (error) {
			winError = `Could not save: ${error instanceof Error ? error.message : String(error)}`;
		} finally {
			winSaving = false;
			if (winDraft === next) winDraft = null;
		}
	}

	function submitWinText(): boolean {
		// Only an edit is saved: an untouched field (1049 shown for 1,048,576)
		// must never be written back as a rounded, slightly different window.
		if (!winDirty) {
			winError = null;
			return true;
		}
		if (!winText.trim()) return false;
		const tokens = parseCapText(winText);
		const problem = windowProblem(tokens);
		winError = problem;
		if (problem || tokens == null) return false;
		winDirty = false;
		void commitWindow(tokens);
		return true;
	}

	function onWinTextInput() {
		winDirty = true;
		winError = winText.trim() ? windowProblem(parseCapText(winText)) : null;
	}

	function onWinTextKeydown(e: KeyboardEvent) {
		const whole = shownWindow ? String(Math.round(shownWindow / CONTEXT_CAP_UNIT)) : '';
		if (e.key === 'Enter') {
			e.preventDefault();
			e.stopPropagation();
			submitWinText();
		} else if (e.key === 'Escape' && (winError || winText !== whole)) {
			e.preventDefault();
			e.stopPropagation();
			winText = whole;
			winError = null;
			winDirty = false;
		}
	}

	function onWinTextBlur() {
		winTextFocused = false;
		if (!submitWinText()) {
			if (!winError?.startsWith('Could not save')) winError = null;
			winText = shownWindow ? String(Math.round(shownWindow / CONTEXT_CAP_UNIT)) : '';
			winDirty = false;
		}
	}

</script>

<!-- svelte-ignore a11y_no_static_element_interactions -->
<div class="mpp" class:sheet bind:this={panelEl} data-model-picker-panel onpointerdown={notePanelPointer} onmousedown={keepFocusOnPanelPress}>
	<div class="mpp-body">
	<div class="mpp-main">
		<div class="mpp-search">
			<Search size={15} class="mpp-search-icon" />
			<input
				bind:this={searchEl}
				bind:value={query}
				type="text"
				size={sheet ? 8 : undefined}
				class="mpp-search-inp"
				placeholder="Search models"
				aria-label="Search models"
				aria-controls="{editorId}-list"
				aria-activedescendant={cursorShown && effectiveHighlighted !== null ? rowId(effectiveHighlighted) : undefined}
				spellcheck="false"
				autocapitalize="off"
				autocomplete="off"
				onkeydown={onSearchKeydown}
				onfocus={bringSearchToTop}
			/>
			{#if sheet && contextShown}
				<button type="button" class="mpp-jump" data-context-jump aria-label={`Go to Context limit for ${currentLabel}`} onclick={jumpToContext}>
					Context limit
				</button>
			{/if}
		</div>

		{#if notice}
			<div class="mpp-notice">{notice}</div>
		{/if}

		<div id="{editorId}-list" class="mpp-list" class:more-below={moreBelow} role="listbox" aria-label={ariaLabel} bind:this={listEl} onscroll={measureMoreBelow}>
			{#each visibleLeading as r (r.value)}
				{@render plainRow(r)}
			{/each}

			{#each sections as section (section.key)}
				<div class="mpp-section" class:own-provider={section.key !== '__favorites__'} role="group" aria-labelledby={`${editorId}-${section.key}`}>
					<div class="mpp-group-name" id={`${editorId}-${section.key}`} data-provider-heading>
						<span>{section.name}</span>{#if section.subtext}<small>{section.subtext}</small>{/if}
					</div>
					{#each section.options as o, index (o.value)}
						{@const fav = showFavorites && isFavoriteModel(o.value)}
						{@const glyph = groupsByKey.get(o.groupKey)?.glyph ?? 'custom'}
						{@const providerId = `${editorId}-${section.key}-${index}-provider`}
						{@const provider = [o.group || 'Unknown provider', o.groupSubtext].filter(Boolean).join(' · ')}
						<!-- svelte-ignore a11y_click_events_have_key_events -->
						<div
							class="mpp-row"
							class:selected={value === o.value}
							class:highlighted={cursorShown && effectiveHighlighted === o.value}
							role="option"
							aria-selected={value === o.value}
							aria-disabled={o.disabled || undefined}
							aria-label={o.label}
							aria-describedby={providerId}
							tabindex={o.disabled ? undefined : -1}
							id={o.disabled ? undefined : rowId(o.value)}
							data-value={o.value}
							title={o.description}
							onclick={() => { if (!o.disabled) onSelect(o.value); }}
							onmouseenter={() => { if (!o.disabled) highlighted = o.value; keyboardCursor = false; }}
						>
							<div class="mpp-row-copy">
								<div class="mpp-row-label model-identity">
									<ProviderGlyph kind={glyph} size={16} />
									<span class="model-name">{o.label}{#if sheet && value === o.value}{@render nameCheck()}{/if}</span>
									<span class="model-provider" id={providerId}>{provider}</span>
								</div>
							</div>
							{#if showFavorites && !o.disabled}
							<button
								type="button"
								class="mpp-fav"
								class:on={fav}
								aria-label={fav ? `Remove ${o.label} from favorites` : `Add ${o.label} to favorites`}
								title={fav ? 'Remove from favorites' : 'Add to favorites'}
								onclick={(e) => toggleFavorite(e, o.value)}
							>
								<Star size={16} strokeWidth={1.75} />
							</button>
							{/if}
							{#if !sheet}<span class="mpp-check" aria-hidden="true">{#if value === o.value}<Check size={16} />{/if}</span>{/if}
						</div>
					{/each}
				</div>
			{/each}

			{#if visibleOptions.length === 0 && visibleLeading.length === 0}
				<div class="mpp-empty" role="status">{catalogState === 'loading' ? 'Loading models…'
					: catalogState === 'unavailable' ? 'Models could not be loaded'
					: isSearching ? 'No models found' : 'No models available'}</div>
			{/if}

			{#each visibleTrailing as r (r.value)}
				{@render plainRow(r)}
			{/each}
		</div>
	</div>
	</div>

	{#if contextControl && contextChoice && onContextChoiceSelect}
		<div class="mpp-context" data-model-context-control bind:this={contextEl}>
			<div class="mpp-context-copy">
				<span>{sheet ? `Context limit for ${currentLabel}` : 'Context limit'}</span>
			</div>
			<div
				class="mpp-context-toggle"
				role="radiogroup"
				aria-label="Context window"
				tabindex="-1"
				onkeydown={onContextKeydown}
			>
				<button
					type="button"
					role="radio"
					aria-checked={contextChoice === 'standard'}
					aria-label="{formatContextTokens(shownCap)} · Standard{sheet && capRaised ? ' · raised' : ''}"
					tabindex={contextChoice === 'standard' ? 0 : -1}
					data-context-choice="standard"
					class:on={contextChoice === 'standard'}
					onclick={() => onContextChoiceSelect('standard')}
				>
					<span class="mpp-context-option-copy">
						<span class="mpp-context-value">{formatContextTokens(shownCap)}</span>
						<span class="mpp-context-caption">
							Standard{#if capRaised}<span class="mpp-context-raised">{' · raised'}</span>{/if}
						</span>
					</span>
					<Check size={14} class="mpp-context-check" aria-hidden="true" />
				</button>
				<button
					type="button"
					role="radio"
					aria-checked={contextChoice === '1m'}
					aria-label="{contextControl.extendedLabel} · Extended"
					title="The model's full window. Not adjustable."
					tabindex={contextChoice === '1m' ? 0 : -1}
					data-context-choice="1m"
					class:on={contextChoice === '1m'}
					onclick={() => onContextChoiceSelect('1m')}
				>
					<span class="mpp-context-option-copy">
						<span class="mpp-context-value">{contextControl.extendedLabel}</span>
						<span class="mpp-context-caption">
							<Lock size={9} class="mpp-context-lock" aria-hidden="true" />Extended · full
						</span>
					</span>
					<Check size={14} class="mpp-context-check" aria-hidden="true" />
				</button>
			</div>

			<div class="mpp-cap-summary" data-context-summary>
				<p aria-live="polite">
					{#if sheet}
						{contextChoice === '1m' ? `Compacts near the full ${contextControl.extendedLabel}`
							: `Compacts near ${formatContextTokens(shownCap)}${capRaised ? ` · was ${contextControl.standardLabel}` : ''}`}
					{:else if contextChoice === '1m'}
						Uses the full <strong>{contextControl.extendedLabel}</strong> window before compacting
					{:else}
						Compacts near <strong>~{formatContextTokens(shownCap)}</strong> tokens{#if capRaised}<span class="mpp-cap-default">{` · default ${contextControl.standardLabel}`}</span>{/if}
					{/if}
				</p>
				{#if capEditable && contextChoice === 'standard'}
					<button
						type="button"
						class="mpp-cap-adjust"
						class:open={capEditorOpen}
						aria-expanded={capEditorOpen}
						aria-controls="{editorId}-cap"
						onclick={() => (capEditorOpen = !capEditorOpen)}
					>
						{capEditorOpen ? 'Done' : 'Adjust'}
					</button>
				{/if}
			</div>

			{#if capEditable && contextChoice === 'standard' && capEditorOpen}
				<div
					class="mpp-cap"
					id="{editorId}-cap"
					role="group"
					aria-label="Standard context cap"
					data-context-cap-editor
				>
					<div class="mpp-cap-track">
						<Slider
							min={contextControl.standardTokens}
							max={contextControl.standardMaxTokens}
							step={CONTEXT_CAP_UNIT}
							value={shownCap}
							text={formatContextTokens(shownCap)}
							aria-label="Standard context cap"
							aria-valuetext="{formatContextTokens(shownCap)} tokens"
							oninput={(tokens) => (capDraft = snapCap(tokens))}
							onchange={onCapSliderChange}
							onrelease={(cancelled) => { if (cancelled) capDraft = null; }}
							onkeydown={onCapSliderKeydown}
						/>
						<span
							class="mpp-cap-locked"
							title="{contextControl.extendedLabel} is Extended, the model's full window"
							aria-hidden="true"
						>
							<Lock size={9} />{contextControl.extendedLabel}
						</span>
						<div class="mpp-cap-scale" aria-hidden="true">
							<span>{contextControl.standardLabel}</span>
							<span>{formatContextTokens(contextControl.standardMaxTokens)}</span>
						</div>
					</div>

					<div class="mpp-cap-row">
						<div class="mpp-cap-presets" role="group" aria-label="Quick sizes">
							{#each capPresets as preset (preset)}
								<button
									type="button"
									class="mpp-cap-chip"
									class:on={preset === shownCap}
									aria-pressed={preset === shownCap}
									aria-label={preset === contextControl.standardTokens
										? `${formatContextTokens(preset)}, default`
										: formatContextTokens(preset)}
									onclick={() => pickCapPreset(preset)}
								>
									{formatContextTokens(preset)}
								</button>
							{/each}
						</div>
						<label class="mpp-cap-field" class:invalid={capError}>
							<span class="sr-only">Custom Standard cap in K tokens</span>
							<input
								type="text"
								inputmode="decimal"
								autocomplete="off"
								spellcheck="false"
								bind:value={capText}
								aria-invalid={capError ? 'true' : undefined}
								aria-describedby={capError ? `${editorId}-cap-error` : undefined}
								onfocus={(e) => { capTextFocused = true; keepFieldInView(e); }}
								oninput={onCapTextInput}
								onkeydown={onCapTextKeydown}
								onblur={onCapTextBlur}
							/>
							<span class="mpp-cap-unit" aria-hidden="true">K</span>
						</label>
					</div>
					{#if capError}
						<p class="mpp-cap-error" id="{editorId}-cap-error" role="alert">{capError}</p>
					{/if}
				</div>
			{/if}
		</div>
	{:else if modelWindow}
		{@const known = shownWindow != null}
		{@const windowText = shownWindow != null ? formatContextTokens(shownWindow) : 'Unknown'}
		<!-- svelte-ignore a11y_no_noninteractive_tabindex (-1: the sheet's "Context limit" link sends focus here) -->
		<div class="mpp-context" data-model-context-control data-context-kind={modelWindow.kind} bind:this={contextEl} tabindex={sheet ? -1 : undefined}
			aria-label={sheet ? `Context limit for ${currentLabel}` : undefined} role={sheet ? 'group' : undefined}>
			{#if sheet}<div class="mpp-context-copy"><span>Context limit for {currentLabel}</span></div>{/if}
			<div class="mpp-cap-summary" data-context-summary>
				<p aria-live="polite">
					{#if sheet && known}
						<span class:saving={winSaving}>Compacts near {windowText}</span>{#if !winEditable}{'. Change it in Settings → Providers.'}{/if}
					{:else if known}
						Context limit <strong class:saving={winSaving}>{windowText}</strong><span class="mpp-cap-default">{'. The chat compacts near this limit.'}</span>{#if !winEditable}<span class="mpp-win-pointer">{' Change it in Settings → Providers.'}</span>{/if}
					{:else}
						{sheet && winEditable ? 'No known limit, so no usage percentage' : 'No known limit, so no usage percentage.'}{#if !winEditable}{' Set one in Settings → Providers.'}{/if}
					{/if}
				</p>
				{#if winEditable}
					<button
						type="button"
						class="mpp-cap-adjust"
						class:open={winEditorOpen}
						aria-expanded={winEditorOpen}
						aria-controls="{editorId}-win"
						onclick={() => (winEditorOpen = !winEditorOpen)}
					>
						{winEditorOpen ? 'Done' : known ? 'Adjust' : 'Set limit'}
					</button>
				{/if}
			</div>

			{#if winEditable && winEditorOpen}
				<div
					class="mpp-cap"
					id="{editorId}-win"
					role="group"
					aria-label="Model context limit"
					aria-busy={winSaving}
					data-model-window-editor
				>
					<p class="mpp-win-note">
						{known ? 'Lower it to compact sooner.' : 'Set the size this model accepts.'}
						Saved on the model in Settings → Providers, so every chat on it uses this.
					</p>
					<div class="mpp-cap-row">
						<div class="mpp-cap-presets" role="group" aria-label="Quick sizes">
							{#each winPresets as preset (preset)}
								<button
									type="button"
									class="mpp-cap-chip"
									class:on={preset === shownWindow}
									aria-pressed={preset === shownWindow}
									disabled={winSaving}
									onclick={() => { winError = null; void commitWindow(preset); }}
								>
									{formatContextTokens(preset)}
								</button>
							{/each}
						</div>
						<label class="mpp-cap-field" class:invalid={winError}>
							<span class="sr-only">Model context limit in K tokens</span>
							<input
								type="text"
								inputmode="decimal"
								autocomplete="off"
								spellcheck="false"
								placeholder="—"
								bind:value={winText}
								disabled={winSaving}
								aria-invalid={winError ? 'true' : undefined}
								aria-describedby={winError ? `${editorId}-win-error` : undefined}
								onfocus={(e) => { winTextFocused = true; keepFieldInView(e); }}
								oninput={onWinTextInput}
								onkeydown={onWinTextKeydown}
								onblur={onWinTextBlur}
							/>
							<span class="mpp-cap-unit" aria-hidden="true">K</span>
						</label>
					</div>
					{#if winError}
						<p class="mpp-cap-error" id="{editorId}-win-error" role="alert">{winError}</p>
					{/if}
				</div>
			{/if}
		</div>
	{/if}
</div>

{#snippet plainRow(r: ExtraRow)}
	<!-- svelte-ignore a11y_click_events_have_key_events -->
	<div
		id={rowId(r.value)}
		class="mpp-row mpp-row-plain"
		class:selected={value === r.value}
		class:highlighted={cursorShown && effectiveHighlighted === r.value}
		role="option"
		aria-selected={value === r.value}
		tabindex="-1"
		data-value={r.value}
		onclick={() => onSelect(r.value)}
		onmouseenter={() => { highlighted = r.value; keyboardCursor = false; }}
	>
		<div class="mpp-row-copy">
			<div class="mpp-row-label">{r.label}{#if sheet && value === r.value}{@render nameCheck()}{/if}</div>
		</div>
		{#if !sheet}<span class="mpp-check" aria-hidden="true">{#if value === r.value}<Check size={16} />{/if}</span>{/if}
	</div>
{/snippet}

<!-- A sheet's check follows the name, so the stars keep the right edge to themselves. -->
{#snippet nameCheck()}<span class="mpp-name-check" aria-hidden="true"><Check size={18} strokeWidth={2} /></span>{/snippet}

<style>
	.mpp {
		--mpp-hover: color-mix(in srgb, var(--popover) 90%, var(--foreground));
		/* A model row under the pointer: half the chosen row's tint step. */
		--mpp-row-hover: color-mix(in srgb, var(--popover) 95%, var(--foreground));
		display: flex;
		flex-direction: column;
		width: var(--mpp-width, 360px);
		max-width: 100%;
		/* The list decides the height, up to what the host allows. */
		max-height: var(--mpp-height, 346px);
		min-height: 0;
		overflow: hidden;
		background: var(--popover);
		color: var(--popover-foreground);
		font-size: 12.5px;
	}

	/* ---- sheet mode: one scrolling body, owned by the host -------------------- */
	.mpp.sheet { max-height: none; overflow: visible; background: transparent; font-size: 13px; }
	.mpp.sheet .mpp-body { overflow: visible; flex: none; }
	.mpp.sheet .mpp-list { flex: none; overflow: visible; padding: 0 0 6px; mask-image: none; }
	/* The search row holds to the top once the list is scrolled under it. With
	   large text the jump goes on a line of its own, and the box keeps its words. */
	.mpp.sheet .mpp-search {
		position: sticky;
		top: 0;
		z-index: 2;
		flex-wrap: wrap;
		margin: 0 -8px;
		padding: 8px;
		border: 0;
		background: var(--popover);
	}
	/* Rows fade out under it instead of being cut through a line of text. */
	.mpp.sheet .mpp-search::after { content: ''; position: absolute; inset: 100% 0 auto; height: 10px; background: linear-gradient(var(--popover), transparent); pointer-events: none; }
	.mpp.sheet .mpp-search-inp { flex: 1 1 auto; height: auto; min-height: 28px; font-size: 16px; }
	.mpp.sheet .mpp-notice { margin-inline: 0; font-size: 12.5px; }
	/* What is scrolled to lands below the search row, never under it. */
	.mpp.sheet :is(.mpp-row, .mpp-context) { scroll-margin-top: calc(var(--mpp-stuck, 44px) + 8px); }
	.mpp.sheet .mpp-cap-field input { scroll-margin-block: calc(var(--mpp-stuck, 44px) + 16px) 24px; }
	/* The row Enter will choose: the app's focus ring, not the 1px desktop outline. */
	.mpp.sheet .mpp-row.highlighted { outline: 2px solid var(--ring); outline-offset: -2px; }
	.mpp.sheet .mpp-context { margin-inline: 0; outline: none; }
	.mpp.sheet .mpp-context:focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; border-radius: 6px; }
	/* A heading stands 24px under the group above and 10px over its own models. */
	.mpp.sheet .mpp-group-name { flex-wrap: wrap; padding: 14px 0 0; font-size: 15px; font-weight: 400; line-height: 1.35; }
	.mpp.sheet .mpp-section:first-child .mpp-group-name { padding-top: 8px; }
	.mpp.sheet .mpp-group-name small { font-size: 15px; }
	/* The ring stands 10px off the words; the words keep the sheet's own edge. */
	.mpp.sheet .mpp-row { width: auto; min-height: 44px; margin-inline: -10px; padding: 4px 10px; border-radius: 10px; }
	.mpp.sheet .mpp-row.selected { background: none; }
	.mpp.sheet .mpp-row-label { font-size: 17px; line-height: 1.4; }
	.mpp.sheet :is(.mpp-row-label, .model-name) { overflow: visible; white-space: normal; overflow-wrap: anywhere; }
	.mpp.sheet .mpp-row.selected :is(.mpp-row-label, .model-name) { font-weight: 600; }
	/* One name per row: the heading above already says whose model it is. */
	.mpp.sheet .own-provider .model-identity { display: block; }
	.mpp.sheet .own-provider .model-identity :global(.provider-glyph) { display: none; }
	.mpp.sheet .own-provider .model-provider { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); }
	.mpp.sheet .model-provider { font-size: 15px; font-weight: 400; line-height: 1.35; }
	/* The word joiner keeps the check on the line of the name's last word. */
	.mpp-name-check::before { content: '\2060'; }
	.mpp-name-check :global(svg) { display: inline-block; width: 1.06em; height: 1.06em; margin-left: 0.45em; vertical-align: -0.16em; }
	/* 44px to tap, with the star itself on the sheet's right edge. */
	.mpp.sheet .mpp-fav { width: 44px; height: 44px; margin: -4px -15px -4px 0; }
	.mpp.sheet .mpp-empty { padding: 12px 0; font-size: 15px; text-align: left; }

	.mpp.sheet .mpp-context { gap: 8px; padding: 14px 0 0; border: 0; }
	.mpp.sheet .mpp-context[data-context-kind] { gap: 0; }
	.mpp.sheet .mpp-context-copy > span { flex-shrink: 1; min-width: 0; overflow-wrap: anywhere; }
	.mpp.sheet :is(.mpp-context-copy, .mpp-context-caption, .mpp-context-toggle button, .mpp-cap-summary p, .mpp-cap-adjust, .mpp-win-note, .mpp-cap-chip, .mpp-cap-scale) { font-size: 15px; line-height: 1.4; }
	/* Side by side while the words fit, else one above the other. */
	.mpp.sheet .mpp-context-toggle { display: flex; flex-wrap: wrap; }
	.mpp.sheet .mpp-context-toggle button { display: grid; flex: 1 1 calc(50% - 2px); grid-template-columns: auto auto; align-content: center; gap: 2px 8px; min-width: min-content; min-height: 60px; padding: 8px 12px; border-radius: 12px; }
	/* The check shares the size's line; the words have the whole card under it. */
	.mpp.sheet .mpp-context-option-copy { display: contents; }
	.mpp.sheet .mpp-context-caption { grid-area: 2 / 1 / auto / -1; }
	.mpp.sheet .mpp-context-value { font-size: 17px; line-height: 1.3; }
	.mpp.sheet .mpp-context-toggle :global(.mpp-context-check) { grid-area: 1 / 2; justify-self: end; width: 18px; height: 18px; color: var(--foreground); }
	.mpp.sheet .mpp-context-caption :global(.mpp-context-lock) { display: none; }
	.mpp.sheet .mpp-context-raised { color: inherit; font-weight: inherit; }
	/* A tap must not leave the other card lit as if both were chosen. */
	@media (hover: none) {
		.mpp.sheet .mpp-context-toggle button:not(.on):hover { background: transparent; color: var(--muted-foreground); }
	}
	.mpp.sheet .mpp-cap-summary { min-height: 44px; }
	.mpp.sheet .mpp-cap-summary p { padding-block: 4px; text-wrap: balance; }
	.mpp.sheet .mpp-cap-adjust { height: auto; min-width: 44px; min-height: 44px; padding: 0; border: 0; background: none; font-weight: 400; color: var(--muted-foreground); text-align: right; }
	.mpp.sheet .mpp-cap { padding: 0 0 4px; border: 0; }
	.mpp.sheet .mpp-cap-scale { margin-top: 2px; }
	/* One line while the sizes fit, else as many as large text needs. */
	.mpp.sheet .mpp-cap-presets { flex-wrap: wrap; }
	.mpp.sheet .mpp-cap-chip { min-width: min-content; height: 44px; border-radius: 12px; }
	.mpp.sheet .mpp-cap-field { height: 44px; border-radius: 12px; }
	.mpp-jump {
		flex: none;
		display: inline-flex;
		align-items: center;
		gap: 3px;
		min-height: 44px;
		margin: -8px -6px -8px auto;
		padding: 0 6px;
		border: 0;
		border-radius: 8px;
		background: none;
		color: var(--muted-foreground);
		font: inherit;
		font-size: 15px;
		white-space: nowrap;
		cursor: pointer;
	}
	.mpp-jump:focus-visible { outline: 2px solid var(--ring); outline-offset: -2px; }

	/* Rail + list scroll together; the context footer is a sibling so it cannot
	   be clipped by this overflow box (the desktop composer popover is short). */
	.mpp-body {
		display: flex;
		flex-direction: row;
		flex: 1 1 auto;
		min-width: 0;
		min-height: 0;
		overflow: hidden;
	}

	/* ---- rail ------------------------------------------------------------- */
	.mpp-main {
		display: flex;
		flex: 1;
		flex-direction: column;
		min-width: 0;
		min-height: 0;
	}

	.mpp-search {
		display: flex;
		align-items: center;
		gap: 8px;
		margin: 8px 8px 0;
		padding: 0 8px 10px;
		border-bottom: 1px solid var(--border-subtle);
		color: var(--muted-foreground);
		flex-shrink: 0;
		transition: border-color 0.12s ease;
	}
	.mpp-search:focus-within {
		border-bottom-color: var(--ring);
	}
	.mpp-search :global(.mpp-search-icon) {
		flex-shrink: 0;
		opacity: 0.7;
	}
	.mpp-search-inp {
		flex: 1;
		min-width: 0;
		height: 26px;
		background: none;
		border: none;
		outline: none;
		color: var(--foreground);
		font: inherit;
		font-size: 13px;
	}
	/* The underline above marks focus; keep a host's focus ring (Settings) off it. */
	.mpp-search-inp:focus-visible {
		outline: none;
	}
	.mpp-search-inp::placeholder {
		color: var(--muted-foreground);
	}

	.mpp-notice {
		margin: 8px 8px 0;
		padding: 6px 8px;
		font-size: 11px;
		line-height: 1.3;
		font-weight: 500;
		color: var(--warning);
		background: color-mix(in oklch, var(--warning) 12%, transparent);
		border: 1px solid color-mix(in oklch, var(--warning) 40%, transparent);
		border-radius: 6px;
		flex-shrink: 0;
	}

	.mpp-list {
		flex: 1;
		min-height: 0;
		overflow-y: auto;
		overscroll-behavior: contain;
		/* 8px both sides: a reserved scrollbar gutter would push the pill off centre. */
		padding: 6px 8px;
		display: flex;
		flex-direction: column;
		gap: 2px;
		scrollbar-width: none;
	}
	.mpp-list.more-below {
		mask-image: linear-gradient(to bottom, #000 calc(100% - 16px), transparent);
	}

	.mpp-group-name {
		display: flex;
		align-items: baseline;
		gap: 6px;
		padding: 12px 8px 4px;
		font-size: 12px;
		font-weight: 500;
		color: var(--muted-foreground);
	}
	/* The list's own 6px top padding completes the 12px above the first header. */
	.mpp-section:first-child .mpp-group-name { padding-top: 6px; }
	.mpp-group-name small {
		font-size: 12px;
		font-weight: 400;
		opacity: 0.8;
	}

	/* ---- rows ------------------------------------------------------------ */
	.mpp-row {
		display: flex;
		align-items: center;
		gap: 4px;
		width: 100%;
		min-height: var(--menu-row);
		padding: 5px 8px;
		border-radius: var(--menu-row-radius);
		cursor: pointer;
		user-select: none;
		transition: background-color 0.1s ease;
	}
	/* The chosen row keeps its check and the stronger fill (10% foreground); the
	   row under the pointer gets the lighter step (5%), so the two never read as
	   the same state. A hover fill needs a real pointer, so a tap on a phone
	   never leaves a second row lit; the arrow keys draw a thin outline instead. */
	.mpp-row.selected { background: var(--mpp-hover); }
	@media (hover: hover) {
		.mpp-row:not(.selected, [aria-disabled="true"]):hover { background: var(--mpp-row-hover); }
	}
	.mpp-row.highlighted { outline: 1px solid var(--ring); outline-offset: -1px; }
	.mpp-row.selected .mpp-row-label { font-weight: 500; }
	/* A fixed slot, so the star never shifts when the check appears. */
	.mpp-check {
		display: grid;
		place-items: center;
		flex: none;
		width: 20px;
		color: var(--foreground);
	}
	.mpp-row-plain {
		color: var(--muted-foreground);
	}
	.mpp-row-plain.selected {
		color: var(--foreground);
	}
	.mpp-row-copy {
		flex: 1;
		min-width: 0;
		text-align: left;
	}
	.mpp-row-label {
		font-size: 13px;
		font-weight: 400;
		line-height: 1.35;
		overflow: hidden;
		text-overflow: ellipsis;
		white-space: nowrap;
	}
	.model-identity {
		display: grid;
		grid-template-columns: 16px minmax(0, 1fr);
		column-gap: 6px;
		align-items: center;
		overflow: visible;
		white-space: normal;
	}
	.model-identity :global(.provider-glyph) {
		grid-row: 1 / span 2;
	}
	.model-name {
		overflow: hidden;
		text-overflow: ellipsis;
		white-space: nowrap;
	}
	.model-provider {
		grid-column: 2;
		font-size: 12px;
		color: var(--muted-foreground);
		overflow-wrap: anywhere;
	}
	.mpp-fav {
		display: inline-flex;
		align-items: center;
		justify-content: center;
		flex-shrink: 0;
		width: 28px;
		height: 28px;
		margin: -2px -4px -2px 0;
		padding: 0;
		border: 0;
		border-radius: 6px;
		background: transparent;
		/* A 16px star at 40% foreground: present on hover, quieter than the label. */
		color: color-mix(in oklab, var(--foreground) 40%, transparent);
		opacity: 0;
		cursor: pointer;
		transition: opacity 0.12s ease, color 0.12s ease;
	}
	.mpp-row.highlighted .mpp-fav { opacity: 1; }
	@media (hover: hover) {
		.mpp-row:hover .mpp-fav { opacity: 1; }
	}
	.mpp-fav:hover {
		color: var(--foreground);
		background: var(--mpp-hover);
	}
	.mpp-fav:focus-visible {
		opacity: 1;
		color: var(--foreground);
		outline: 2px solid var(--ring);
		outline-offset: -2px;
	}
	/* A favourite: the accent, filled, on every row. */
	.mpp-fav.on,
	.mpp-fav.on:hover {
		opacity: 1;
		color: var(--primary);
	}
	/* No hover on a touch screen, and a tap on the row selects the model: the star
	   stays on every row as a quiet outline, and thumb-sized. */
	@media (hover: none) {
		.mpp-row { min-height: 48px; padding: 2px 8px; gap: 0; }
		.mpp-row-label { font-size: 15px; font-weight: 400; }
		.mpp-fav { width: 44px; height: 44px; margin: 0 4px 0 0; opacity: 1; }
	}
	.mpp-fav.on :global(svg) {
		fill: currentColor;
	}

	/* Context selector is pinned below the independently scrolling model list. */
	.mpp-context {
		display: flex;
		flex-direction: column;
		gap: 6px;
		margin: 0 8px;
		padding: 8px 8px 6px;
		border-top: 1px solid var(--border-subtle);
		flex-shrink: 0;
	}
	.mpp-context-copy {
		display: flex;
		align-items: baseline;
		justify-content: space-between;
		min-width: 0;
		gap: 12px;
		color: var(--muted-foreground);
		font-size: 12px;
		font-weight: 400;
		line-height: 1.4;
	}
	.mpp-context-copy > span {
		flex-shrink: 0;
	}
	.mpp-context-toggle {
		display: grid;
		grid-template-columns: repeat(2, minmax(0, 1fr));
		gap: 4px;
	}
	.mpp-context-toggle button {
		display: inline-flex;
		align-items: center;
		justify-content: space-between;
		gap: 8px;
		min-width: 0;
		min-height: 40px;
		padding: 4px 8px;
		border: 1px solid transparent;
		border-radius: var(--menu-row-radius);
		background: transparent;
		color: var(--muted-foreground);
		font: inherit;
		font-size: 12px;
		font-weight: 600;
		text-align: left;
		cursor: pointer;
		transition: background-color 0.12s ease, border-color 0.12s ease, color 0.12s ease;
	}
	.mpp-context-option-copy {
		display: flex;
		flex-direction: column;
		gap: 2px;
		line-height: 1.2;
	}
	.mpp-context-value {
		font-size: 13px;
		font-variant-numeric: tabular-nums;
	}
	.mpp-context-caption {
		color: var(--muted-foreground);
		font-size: 11px;
		font-weight: 400;
	}
	.mpp-context-toggle :global(.mpp-context-check) {
		flex-shrink: 0;
		color: var(--primary);
		opacity: 0;
	}
	.mpp-context-toggle button:hover {
		background: var(--mpp-hover);
		color: var(--foreground);
	}
	.mpp-context-toggle button.on {
		background: color-mix(in srgb, var(--foreground) 8%, transparent);
		color: var(--foreground);
	}
	.mpp-context-toggle button.on :global(.mpp-context-check) {
		opacity: 1;
	}
	.mpp-context-toggle button:focus-visible {
		outline: 2px solid var(--ring);
		outline-offset: 1px;
	}
	.mpp-context-caption {
		display: inline-flex;
		align-items: center;
		gap: 3px;
		white-space: nowrap;
	}
	.mpp-context-raised {
		color: var(--primary);
		font-weight: 500;
	}
	.mpp-context-caption :global(.mpp-context-lock) {
		flex-shrink: 0;
		opacity: 0.75;
	}

	.mpp-cap-summary .saving {
		animation: mpp-win-saving 0.9s ease-in-out infinite alternate;
	}
	@keyframes mpp-win-saving {
		to {
			opacity: 0.45;
		}
	}
	.mpp-win-note {
		margin: 0;
		color: var(--muted-foreground);
		font-size: 11px;
		line-height: 1.4;
	}
	.mpp-cap-chip:disabled,
	.mpp-cap-field input:disabled {
		opacity: 0.55;
		cursor: progress;
	}

	/* ---- Standard cap: summary line + inline editor ---------------------- */
	.mpp-cap-summary {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 10px;
		min-height: 24px;
		padding: 0;
	}
	.mpp-cap-summary p {
		min-width: 0;
		margin: 0;
		color: var(--muted-foreground);
		font-size: 12px;
		line-height: 1.35;
	}
	.mpp-cap-summary strong {
		color: var(--foreground);
		font-weight: 500;
		font-variant-numeric: tabular-nums;
	}
	.mpp-cap-default {
		white-space: nowrap;
	}
	.mpp-cap-adjust {
		flex-shrink: 0;
		height: 26px;
		padding: 0 9px;
		border: 1px solid var(--border);
		border-radius: var(--menu-row-radius);
		background: var(--popover);
		color: var(--foreground);
		font: inherit;
		font-size: 11px;
		font-weight: 600;
		cursor: pointer;
		transition: background-color 0.12s ease, border-color 0.12s ease, color 0.12s ease;
	}
	.mpp-cap-adjust:hover {
		background: var(--mpp-hover);
	}
	.mpp-cap-adjust.open {
		border-color: color-mix(in srgb, var(--primary) 45%, var(--border));
		color: var(--primary);
	}
	.mpp-cap-adjust:focus-visible {
		outline: 2px solid var(--ring);
		outline-offset: 1px;
	}

	.mpp-cap {
		display: flex;
		flex-direction: column;
		gap: 6px;
		padding: 10px 10px 8px;
		border: 1px solid color-mix(in srgb, var(--border) 85%, transparent);
		border-radius: 10px;
		background: var(--popover);
		animation: mpp-cap-in 0.16s ease-out;
		container: mpp-cap / inline-size;
	}
	@keyframes mpp-cap-in {
		from {
			opacity: 0;
			transform: translateY(-3px);
		}
	}

	/* The slider covers Standard's range; the hatched stub after it is the
	   Extended window — visibly past the end and locked. */
	.mpp-cap-track {
		display: grid;
		grid-template-columns: minmax(0, 1fr) auto;
		align-items: center;
		column-gap: 8px;
	}
		.mpp-cap-locked {
		display: inline-flex;
		flex-shrink: 0;
		align-items: center;
		gap: 3px;
		height: 18px;
		padding: 0 6px;
		border: 1px dashed color-mix(in srgb, var(--muted-foreground) 45%, transparent);
		border-radius: 999px;
		background: repeating-linear-gradient(
			-45deg,
			transparent 0 3px,
			color-mix(in srgb, var(--muted-foreground) 14%, transparent) 3px 5px
		);
		color: var(--muted-foreground);
		font-size: 11px;
		font-weight: 600;
		font-variant-numeric: tabular-nums;
	}
	.mpp-cap-scale {
		display: flex;
		justify-content: space-between;
		/* Under the slider column only, not under the locked stub. */
		grid-column: 1;
		margin-top: -3px;
		padding: 0 2px;
		color: var(--muted-foreground);
		font-size: 11px;
		font-variant-numeric: tabular-nums;
	}

	.mpp-cap-row {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 8px;
		margin-top: 2px;
	}
	.mpp-cap-presets {
		display: flex;
		flex-wrap: wrap;
		gap: 4px;
		min-width: 0;
	}
	.mpp-cap-chip {
		min-width: 44px;
		height: 26px;
		padding: 0 8px;
		border: 1px solid var(--border);
		border-radius: 7px;
		background: transparent;
		color: var(--muted-foreground);
		font: inherit;
		font-size: 11.5px;
		font-weight: 600;
		font-variant-numeric: tabular-nums;
		cursor: pointer;
		transition: background-color 0.12s ease, border-color 0.12s ease, color 0.12s ease;
	}
	.mpp-cap-chip:hover {
		background: var(--mpp-hover);
		color: var(--foreground);
	}
	.mpp-cap-chip.on {
		border-color: color-mix(in srgb, var(--primary) 50%, var(--border));
		background: color-mix(in srgb, var(--primary) 12%, var(--popover));
		color: var(--foreground);
	}
	.mpp-cap-chip:focus-visible {
		outline: 2px solid var(--ring);
		outline-offset: 1px;
	}
	/* Too narrow for chips and the field on one line (phones): the chips share
	   a full line evenly and the field sits under them at the right. */
	@container mpp-cap (max-width: 330px) {
		.mpp-cap-row {
			flex-wrap: wrap;
		}
		.mpp-cap-presets {
			flex: 1 1 100%;
			flex-wrap: nowrap;
		}
		.mpp-cap-chip {
			flex: 1 1 0;
			min-width: 0;
		}
		.mpp-cap-field {
			margin-left: auto;
		}
	}

	.mpp-cap-field {
		display: inline-flex;
		flex-shrink: 0;
		align-items: center;
		height: 26px;
		padding: 0 8px 0 2px;
		border: 1px solid var(--border);
		border-radius: 7px;
		background: color-mix(in srgb, var(--muted) 35%, transparent);
		cursor: text;
		transition: border-color 0.12s ease, box-shadow 0.12s ease;
	}
	.mpp-cap-field:focus-within {
		border-color: var(--ring);
		box-shadow: 0 0 0 2px color-mix(in srgb, var(--ring) 30%, transparent);
	}
	.mpp-cap-field.invalid {
		border-color: var(--destructive);
		box-shadow: 0 0 0 2px color-mix(in srgb, var(--destructive) 22%, transparent);
	}
	.mpp-cap-field input {
		width: 5ch;
		height: 100%;
		padding: 0 2px 0 6px;
		border: 0;
		outline: none;
		background: transparent;
		color: var(--foreground);
		font: inherit;
		font-size: 12.5px;
		font-weight: 600;
		font-variant-numeric: tabular-nums;
		text-align: right;
	}
	.mpp-cap-unit {
		color: var(--muted-foreground);
		font-size: 11.5px;
		font-weight: 600;
	}
	.mpp-cap-error {
		margin: 0;
		color: var(--destructive);
		font-size: 11px;
		line-height: 1.35;
	}

	/* Touch: full-size targets on phones and tablets. */
	@media (pointer: coarse) {
		.mpp-cap-adjust {
			height: 32px;
			padding: 0 12px;
		}
		.mpp-cap-track {
			--slider-height: 34px;
		}
		.mpp-cap-chip,
		.mpp-cap-field {
			height: 40px;
		}
		.mpp-cap-field input {
			font-size: 16px; /* no iOS zoom on focus */
		}
	}

	@media (prefers-reduced-motion: reduce) {
		.mpp-cap {
			animation: none;
		}
	}

	.mpp-empty {
		padding: 24px 8px;
		text-align: center;
		font-size: 12px;
		color: var(--muted-foreground);
	}
</style>
