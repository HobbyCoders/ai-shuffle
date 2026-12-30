<script lang="ts" module>
	import { sanitizeHtml as sanitizeFinishedHtml } from '$lib/utils/sanitize';
	import { renderChatMarkdown as parseFinishedMarkdown } from '$lib/utils/chat-markdown';
	import { highlightGenerationFor as finishedHighlightGeneration } from '$lib/utils/shiki';
	import { lookupCommandBlock as cachedCommandBlock } from '$lib/terminal/commands';
	import { lookupTable as cachedTable } from '$lib/utils/table-export';

	// Only immutable, unscoped HTML strings survive a row unmount. No elements,
	// component instances, session actions or streaming prefixes are retained.
	const FINISHED_CACHE_BYTES = 8 * 1024 * 1024;
	const FINISHED_CACHE_ENTRIES = 160;
	const finishedBodies = new Map<string, { html: string; bytes: number; highlightGen: number }>();
	let finishedBytes = 0;
	export const finishedMessageCache = {
		clear() { finishedBodies.clear(); finishedBytes = 0; },
		stats() { return { entries: finishedBodies.size, bytes: finishedBytes }; }
	};
	// The renderer registers table sources and trusted terminal commands.
	// Those registries have their own lifetime; an evicted id must be
	// regenerated, never trusted merely because its HTML was kept.
	function idsRegistered(html: string): boolean {
		return [...html.matchAll(/data-(cb|table)-id="([^"]+)"/g)]
			.every(([, kind, id]) => kind === 'cb' ? cachedCommandBlock(id) : cachedTable(id));
	}
	// `hide`: the hrefs a turn's gallery already shows (galleryHiddenEmbeds).
	// `streamed`: the same markup, when the stream has already rendered it.
	function finishedMarkdown(source: string, hide: readonly string[] = [], streamed?: string): string {
		const enabled = import.meta.env.VITE_PERF_FINISHED_MARKDOWN_CACHE !== '0';
		const key = `${hide.length ? JSON.stringify(hide) : ''}\0${source}`;
		const hit = enabled ? finishedBodies.get(key) : undefined;
		if (hit) {
			if (hit.highlightGen === finishedHighlightGeneration(hit.html) && idsRegistered(hit.html)) { finishedBodies.delete(key); finishedBodies.set(key, hit); return hit.html; }
			finishedBodies.delete(key); finishedBytes -= hit.bytes;
		}
		const html = streamed ?? sanitizeFinishedHtml(parseFinishedMarkdown(source, true, { hide: new Set(hide) }));
		const bytes = (key.length + html.length) * 2 + 64;
		if (enabled && bytes <= FINISHED_CACHE_BYTES) {
			finishedBodies.set(key, { html, bytes, highlightGen: finishedHighlightGeneration(html) }); finishedBytes += bytes;
			while (finishedBodies.size > FINISHED_CACHE_ENTRIES || finishedBytes > FINISHED_CACHE_BYTES) {
				const oldest = finishedBodies.keys().next().value!;
				finishedBytes -= finishedBodies.get(oldest)!.bytes;
				finishedBodies.delete(oldest);
			}
		}
		return html;
	}
</script>

<script lang="ts">
	import { copyText, COPY_ERROR_MESSAGE } from '$lib/utils/clipboard';
	/**
	 * AssistantMessage - Assistant message with markdown rendering and hover-only action buttons
	 */
	import { mount, onDestroy, unmount, untrack } from 'svelte';
	import TableCopyMenu from './TableCopyMenu.svelte';
	import { apiBase, withAuth } from '$lib/api/runtime';
	import { sanitizeHtml } from '$lib/utils/sanitize';
	import { clampRevealToMediaBoundary, collapseRawBase64, retryImages } from '$lib/utils/media';
	import { renderChatMarkdown, streamingStarts } from '$lib/utils/chat-markdown';
	import { routeChatFiles } from '$lib/utils/chat-files';
	import { galleryHiddenEmbeds } from '$lib/utils/media-gallery';
	import { highlightGeneration, highlightGenerationFor, onHighlighterReady } from '$lib/utils/shiki';
	import { Typewriter } from '$lib/utils/typewriter';
	import MessageActions from './MessageActions.svelte';
	import HtmlPreview from './HtmlPreview.svelte';
	import { extractHtmlPreviews, placeHtmlPreviews, streamingPreviewName, HTML_PREVIEW_INITIAL_HEIGHT, type HtmlPreviewSegment } from '$lib/utils/htmlPreview';
	import UsageEstimatedBadge from '$lib/components/UsageEstimatedBadge.svelte';
	import { formatMessageTime, formatMessageTimeFull, messageTimeISO } from '$lib/utils/message-time';
	import TurnSpeaker from './TurnSpeaker.svelte';
	import { taskChecks, taskMessageKey, type TaskChecks } from '$lib/stores/task-checks';
	import { terminals } from '$lib/stores/terminals.svelte';
	import { lookupCommandBlock } from '$lib/terminal/commands';
	import { blockAccess, blockTarget, cwdProblem, folderPieces, printableFolder, targetLine, type BlockTarget } from '$lib/terminal/gating';

	interface Props {
		content: string;
		gallerySources?: ReadonlySet<string>;
		timestamp?: Date | string;
		messageUuid?: string | null;  // UUID from JSONL for direct rewind
		sessionId?: string | null;
		rowId?: string | null;  // The transcript row's own id (its dialogs' Back and Forward steps name it)
		streaming?: boolean;
		hasPartialMessages?: boolean;
		metadata?: Record<string, unknown>;
		onRewindComplete?: () => void;
		/** Profile name to display in header (defaults to "Assistant") */
		profileName?: string;
		/** Model display name for this specific message, when the turn reported one. */
		modelLabel?: string | null;
		/** The transcript already shows this turn's name above its activity row. */
		nameAbove?: boolean;
	}

	let {
		content,
		gallerySources,
		timestamp,
		messageUuid = null,  // UUID from JSONL for direct rewind
		sessionId,
		rowId = null,
		streaming = false,
		hasPartialMessages = true,
		metadata,
		onRewindComplete,
		profileName = 'Assistant',
		modelLabel = null,
		nameAbove = false
	}: Props = $props();

	/** The name line's text: the model that produced this message when we know
	 *  it, otherwise the profile that was active. */
	const speakerName = $derived(modelLabel || profileName);

	// Determine if this is a final message with cost/duration metadata (query completion)
	const hasFinalMetadata = $derived(Boolean(
		metadata && (metadata.total_cost_usd || metadata.cost_usd || metadata.cost_unpriced || metadata.duration_ms)
	));

	// Show Read button only on final messages with content
	const canRead = $derived(Boolean(!streaming && content && content.length > 0 && hasFinalMetadata));

	// Copy is offered on every settled text block, not only the turn's final
	// one: each block is what the reader sees as one message, and commentary
	// between tool calls is worth copying too. Hidden while streaming so a
	// press never copies a half-written reply.
	const canCopy = $derived(Boolean(!streaming && content?.trim()));
	const showFooter = $derived(Boolean(!streaming && (metadata || canCopy)));

	let isHovered = $state(false);
	let isTouchDevice = $state(false);
	let showActionsOnMobile = $state(false);
	let isReading = $state(false);
	let currentAudio = $state<HTMLAudioElement | null>(null);

	function handleTouchStart() {
		isTouchDevice = true;
	}

	function handleMessageClick(e: MouseEvent) {
		// Don't toggle if clicking on interactive elements (links, buttons, code blocks, etc.)
		const target = e.target as HTMLElement;
		if (target.closest('a, button, pre, code, video, .media-overlay-buttons')) {
			return;
		}
		// Only toggle on touch devices - desktop uses hover
		if (isTouchDevice) {
			showActionsOnMobile = !showActionsOnMobile;
		}
	}

	// Show actions if hovered (desktop) or tapped (mobile)
	const showActions = $derived(isHovered || showActionsOnMobile);

	function formatCost(cost: number | undefined): string {
		if (cost === undefined) return '';
		return `$${cost.toFixed(4)}`;
	}

	// ── Typewriter animation ───────────────────────────────────────────────
	// Smoothly reveals streaming content char-by-char via rAF instead of
	// showing chunky 150ms poll bursts. Purely presentational — does not
	// modify the data pipeline, WS buffer, or single-writer pattern.
	let _twLength = $state(0);
	const _tw = new Typewriter((len) => { _twLength = len; });

	const _twBestContent = $derived(content || '');

	$effect(() => { _tw.setTarget(_twBestContent, streaming); });

	/** Content fed to the markdown renderer — smoothed during streaming. The
	 * reveal length is clamped so a media markdown token is never shown
	 * half-typed; it pops in whole once the cursor passes its end. */
	const displayContent = $derived(
		streaming && _twLength < _twBestContent.length
			? _twBestContent.slice(0, clampRevealToMediaBoundary(_twBestContent, _twLength))
			: _twBestContent
	);

	// ── Incremental markdown rendering ──────────────────────────────────────
	// During streaming, content is only appended. Settled blocks are rendered
	// once and kept; only the tail (the last block) is parsed on each update.

	// Streaming cursor HTML to inject inline with text
	// A streaming reply renders media players and hides nothing: the gallery
	// only takes a settled turn.
	const STREAM_MEDIA = {};
	const STREAMING_CURSOR = '<span class="streaming-cursor inline-block w-2 h-4 ml-0.5 bg-primary animate-pulse align-middle"></span>';

	/** A settled piece of the reply: SANITIZED markup for the source up to `end`. */
	interface SettledBlock { html: string; end: number; hide: readonly string[]; highlightGen: number }
	interface RenderedReply { blocks: SettledBlock[]; tail: string }

	// Use a plain object to avoid Svelte 5 compiling these as reactive signals.
	// Mutating reactive `let` vars inside `$derived` corrupts the effect linked list.
	// `result` holds SANITIZED markup. Sanitization is folded into the render
	// functions so that during streaming DOMPurify only runs over the growing
	// tail, and over each settled block once.
	const _cache = {
		content: '',
		wasStreaming: false,
		grammars: 0,
		result: { blocks: [], tail: '' } as RenderedReply
	};

	// Rendered output is an append-only list of settled BLOCKS and a TAIL (the
	// still-growing last block). Each block has its own {@html}, keyed by the
	// block object, so its DOM lives as long as the object does: a settled
	// paragraph, image or player is not torn down when later text settles.
	// Shiki loads its core and each grammar lazily, so a settled message can
	// render with plain-text code blocks and then have its grammar arrive. The
	// generation counters are plain module state; this reactive epoch is what
	// makes the $derived re-run, and each block's `highlightGen` is what tells
	// that its plain-text HTML is stale. A block with no code has generation 0
	// forever and is never invalidated.
	let highlightEpoch = $state(0);
	const _stopHighlightWatch = onHighlighterReady(() => { highlightEpoch += 1; });
	onDestroy(_stopHighlightWatch);

	const galleryHidden = $derived(gallerySources?.size && !streaming
		? galleryHiddenEmbeds(displayContent, gallerySources, sessionId) : []);
	const reply = $derived(renderMarkdownMemoized(displayContent, streaming, galleryHidden, highlightEpoch));
	const latestRendered = $derived({ ...reply, sessionId });

	// A selection inside a streaming reply (#870). Each delta replaces the tail
	// {@html} block, which detaches the selected text nodes and drops the reader's selection. While a
	// non-collapsed selection touches this reply, the markup on screen is held
	// as it was; the newest text appears as soon as the selection is cleared.
	// The hold ends with the stream: a finished reply always shows its settled
	// markup, even if that drops a selection still inside it.
	// selectionchange is queued: a stream flush can run before that event. Check
	// the native selection at the rendering boundary, retaining the LAST SHOWN
	// markup (not latestRendered, which may already include the incoming delta).
	// Like _cache, this is nonreactive bookkeeping inside a derived calculation.
	const selectionRender = { shown: null as typeof latestRendered | null };
	let selectionEpoch = $state(0);
	const rendered = $derived.by(() => {
		selectionEpoch;
		const latest = latestRendered;
		if (streaming && selectionRender.shown && selectionTouchesReply()) return selectionRender.shown;
		selectionRender.shown = latest;
		return latest;
	});
	function selectionTouchesReply(): boolean {
		const selection = proseEl?.ownerDocument.getSelection();
		if (!proseEl || !selection || selection.isCollapsed || !selection.rangeCount) return false;
		return selection.getRangeAt(0).intersectsNode(proseEl);
	}
	$effect(() => {
		if (!streaming) return;
		const doc = proseEl?.ownerDocument;
		if (!doc) return;
		// Clearing a selection must release the newest markup even if no more
		// deltas arrive. The event invalidates the read; it never captures HTML.
		const changed = () => { selectionEpoch += 1; };
		doc.addEventListener('selectionchange', changed);
		return () => doc.removeEventListener('selectionchange', changed);
	});

	// HTML artifacts render inside the reply, right after the top-level block
	// that links to them. Only a settled reply is split: while it streams the
	// blocks and tail stay as they are and a quiet placeholder holds a place.
	const htmlPreviews = $derived(extractHtmlPreviews(content, !streaming));
	// Only the block that links to an artifact is split; the others stay as drawn.
	const pieces = $derived.by((): (SettledBlock | HtmlPreviewSegment)[] => {
		if (!htmlPreviews.length || rendered.tail) return rendered.blocks;
		const placed: (SettledBlock | HtmlPreviewSegment)[] = [];
		let waiting = htmlPreviews;
		for (const block of rendered.blocks) {
			const parts = waiting.length && block.html.includes('by-path') ? placeHtmlPreviews(block.html, waiting, sanitizeHtml, false) : [];
			const found = parts.flatMap((part) => part.kind === 'preview' ? [part.preview] : []);
			if (!found.length) { placed.push(block); continue; }
			for (const part of parts) placed.push(part.kind === 'html' ? { ...part, key: `${block.end}:${part.key}` } : part);
			waiting = waiting.filter((preview) => !found.includes(preview));
		}
		return waiting.length ? [...placed, ...placeHtmlPreviews('', waiting, sanitizeHtml)] : placed;
	});
	const pendingPreview = $derived(streaming ? streamingPreviewName(displayContent) : null);

	// Task-list checkboxes (#1813). The markdown renders them disabled; a
	// settled message enables them and lays the owner's ticks, kept as account
	// data, over what the text says. A still-streaming message stays read-only:
	// its text, and so its key, is not final yet.
	let proseEl = $state<HTMLElement | null>(null);
	let taskState = $state.raw<TaskChecks>(taskChecks.store.current);
	$effect(() => taskChecks.store.subscribe((value) => { taskState = value; }));
	const taskKey = $derived(!streaming && sessionId && content ? taskMessageKey(sessionId, content) : null);

	function taskBoxes(): HTMLInputElement[] {
		return proseEl ? Array.from(proseEl.querySelectorAll<HTMLInputElement>('input[type="checkbox"]')) : [];
	}

	$effect(() => {
		void rendered; // the {@html} blocks replaced the boxes; re-apply
		const key = taskKey;
		const ticks = key ? taskState[key] : undefined;
		taskBoxes().forEach((box, index) => {
			box.disabled = !key;
			const tick = ticks?.[String(index)];
			if (tick !== undefined) box.checked = tick;
		});
	});

	// Shell blocks in a settled reply get Open terminal and Open and paste
	// (#1945). The command comes from the registry by the block's id, never
	// from the page, and the buttons only appear for a viewer the worker
	// lets open terminals. Nothing runs until the owner presses Enter.
	const RUN_ICON = '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m7 11 2-2-2-2"/><path d="M11 13h4"/><rect width="18" height="18" x="3" y="3" rx="2"/></svg>';
	const PASTE_ICON = '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M15 2H9a1 1 0 0 0-1 1v2c0 .6.4 1 1 1h6c.6 0 1-.4 1-1V3c0-.6-.4-1-1-1Z"/><path d="M8 4H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2M16 4h2a2 2 0 0 1 2 2v2M11 14h10"/><path d="m17 10 4 4-4 4"/></svg>';

	function runButton(act: 'open' | 'paste', reason: string | null, target: string): HTMLButtonElement {
		const button = document.createElement('button');
		button.type = 'button';
		button.className = 'code-run-btn';
		button.dataset.act = act;
		const label = act === 'open' ? 'Open terminal' : 'Open and paste';
		button.innerHTML = (act === 'open' ? RUN_ICON : PASTE_ICON) + `<span class="cb-run-label"></span>`;
		(button.lastElementChild as HTMLElement).textContent = label;
		button.setAttribute('aria-label', label);
		if (reason) {
			button.setAttribute('aria-disabled', 'true');
			button.title = reason;
		} else {
			button.title = act === 'open'
				? `Open a terminal here${target ? ` (${target})` : ''}`
				: `Type this command at the prompt${target ? ` (${target})` : ''}. It runs only when you press Enter.`;
		}
		return button;
	}

	$effect(() => {
		void rendered; // {@html} replaced the blocks; re-decorate
		const root = proseEl;
		const sid = sessionId;
		if (!root || streaming || !sid) return;
		const blocks = Array.from(root.querySelectorAll<HTMLElement>('.codeblock[data-cb-id]'));
		if (!blocks.length) return;
		const probe = terminals.probeFor(sid);
		if (probe.status === 'idle') untrack(() => void terminals.ensureProbe(sid));
		for (const node of blocks) {
			const head = node.querySelector('.codehead');
			const copy = head?.querySelector('.code-copy-btn');
			head?.querySelectorAll('.code-run-btn, .cb-target').forEach((el) => el.remove());
			node.querySelectorAll(':scope > .cb-where').forEach((el) => el.remove());
			const block = lookupCommandBlock(node.dataset.cbId);
			if (!head || !copy || !block) continue;
			const access = blockAccess(block, probe);
			if (access.kind === 'hidden') continue;
			const reason = access.kind === 'disabled' ? access.reason : null;
			const target = targetLine(block, probe);
			const where = blockTarget(block, probe);
			const folderRefused = block.cwd ? cwdProblem(block.cwd) : null;
			if (folderRefused) {
				// Never echo a refused folder: its characters may display as
				// something else. Say why the buttons are off instead.
				head.after(whereRow(null, folderRefused));
			} else if (where?.fromFence && !reason) {
				head.after(whereRow(where, null));
			} else if (where && !reason) {
				head.insertBefore(targetStrip(where), copy);
			}
			head.insertBefore(runButton('open', reason, target), copy);
			head.insertBefore(runButton('paste', reason, target), copy);
		}
	});

	// Tables in a settled reply get a small Copy menu (Markdown or CSV). The
	// wrapper comes from chat-markdown.ts; the menu is mounted here, after
	// sanitising, so the sanitiser never has to admit a button for it. A
	// re-render replaces the wrappers, so the menus go with them.
	$effect(() => {
		void rendered;
		const root = proseEl;
		if (!root || streaming) return;
		const menus = Array.from(root.querySelectorAll<HTMLElement>('.md-table'))
			.filter((wrapper) => wrapper.querySelector(':scope > table'))
			.map((wrapper) => {
				wrapper.querySelectorAll(':scope > .md-table-bar').forEach((el) => el.remove());
				const bar = document.createElement('div');
				bar.className = 'md-table-bar';
				wrapper.prepend(bar);
				return mount(TableCopyMenu, { target: bar, props: { wrapper } });
			});
		return () => menus.forEach((menu) => void unmount(menu));
	});

	function span(className: string, text: string): HTMLSpanElement {
		const el = document.createElement('span');
		el.className = className;
		el.textContent = text;
		return el;
	}

	/** "Unraid · app · bash" in the head. The folder shrinks first, so the worker stays whole. */
	function targetStrip(where: BlockTarget): HTMLSpanElement {
		const strip = span('cb-target', '');
		strip.title = [where.worker, where.path, where.shell].filter(Boolean).join(' · ');
		strip.append(span('cb-t-worker', where.worker));
		if (where.folder) strip.append(span('cb-t-sep', ' · '), span('cb-t-folder', where.folder));
		if (where.shell) strip.append(span('cb-t-sep', ' · '), span('cb-t-shell', where.shell));
		return strip;
	}

	/**
	 * A folder the fence asked for gets its own row on every screen size: the
	 * whole path, wrapped and never cut, the worker and shell, and a flag when
	 * it is not this chat's folder or has characters that need a second look
	 * (those show as code points). Or, for a refused folder, the reason.
	 */
	function whereRow(where: BlockTarget | null, refused: string | null): HTMLDivElement {
		const row = document.createElement('div');
		row.className = 'cb-where';
		if (refused || !where) {
			row.classList.add('refused');
			row.setAttribute('role', 'note');
			row.append(span('cb-where-flag', "Can't open"), span('cb-where-reason', refused ?? ''));
			return row;
		}
		if (where.outside) row.classList.add('outside');
		if (where.unusual) row.classList.add('unusual');
		row.append(span('cb-where-label', 'Opens in'));
		const path = span('cb-where-path', '');
		path.title = printableFolder(where.path);
		for (const piece of folderPieces(where.path)) {
			if (piece.kind === 'text') {
				path.append(piece.text);
				continue;
			}
			const chip = span('cb-where-cp', piece.code);
			chip.title = `Character ${piece.code}`;
			path.append(chip);
		}
		row.append(path, span('cb-where-meta', [where.worker, where.shell].filter(Boolean).join(' · ')));
		if (where.unusual) row.append(span('cb-where-flag', 'Unusual characters in this folder name'));
		if (where.outside) row.append(span('cb-where-flag', "Outside this chat's folder"));
		return row;
	}

	function handleTaskChange(e: Event) {
		const box = e.target as HTMLInputElement | null;
		if (!taskKey || box?.type !== 'checkbox') return;
		const index = taskBoxes().indexOf(box);
		if (index >= 0) taskChecks.setChecked(taskKey, index, box.checked);
	}

	/**
	 * Render the reply, keeping every settled block that still stands. While
	 * the text is the same, only a block whose own markup changes is replaced,
	 * whatever the reason: a grammar loaded, the gallery took its picture, the
	 * stream ended.
	 *
	 * Marked's lexer says where the reply's top-level blocks start, so the
	 * pieces together match the full render (#1619): the last block (an
	 * unclosed fence, <pre> or comment, a list) is never cut at a blank line
	 * inside it.
	 *
	 * `_epoch` is unused by the body: it exists so the $derived above tracks the
	 * highlighter-readiness signal as a dependency.
	 */
	function renderMarkdownMemoized(
		source: string,
		isStreaming: boolean,
		hide: readonly string[],
		_epoch: number = 0
	): RenderedReply {
		// As the renderer will see it: a raw base64 blob can reach across blocks.
		const text = collapseRawBase64(source);
		const { content, wasStreaming, result } = _cache;
		const hiding = hide.length > 0;
		// Media the gallery takes later can leave pieces that no longer stand alone.
		const whole = hiding && result.blocks.length > 1 && !streamingStarts(text, true, hiding).length;
		let next: RenderedReply;
		if (text === content && isStreaming === wasStreaming && !whole) {
			const blocks = refreshed(text, result.blocks, hide, isStreaming);
			next = blocks === result.blocks ? result : { blocks, tail: result.tail };
		} else if (isStreaming || wasStreaming) {
			const starts = streamingStarts(text, true, hiding);
			const kept = refreshed(text, standing(text, starts), hide, isStreaming);
			const end = isStreaming ? starts.at(-1) ?? 0 : text.length;
			const blocks = [...kept];
			let at = kept.at(-1)?.end ?? 0;
			for (const cut of [...starts, end]) if (cut > at) {
				blocks.push(renderSettled(text, at, cut, hide));
				at = cut;
			}
			next = {
				blocks,
				// The only DOMPurify pass that runs every delta: the last block, not
				// the whole message. Highlighting is off here: the fence may not be
				// closed yet, and tokenising per delta would be the most expensive
				// thing in the stream loop.
				tail: isStreaming ? sanitizeHtml(injectStreamingCursor(renderChatMarkdown(text.slice(end), false, STREAM_MEDIA))) : ''
			};
		} else {
			const block = renderSettled(text, 0, text.length, hide);
			const [only, more] = result.blocks;
			// The same markup from a text that differs in nothing shown: keep the DOM.
			if (only && !more && only.html === block.html) Object.assign(only, block);
			next = only && !more && only.html === block.html ? result : { blocks: [block], tail: '' };
		}
		if (!isStreaming && next !== result && next.blocks.length > 1) {
			finishedMarkdown(text, hide, next.blocks.map((block) => block.html).join(''));
		}
		_cache.content = text;
		_cache.wasStreaming = isStreaming;
		_cache.grammars = highlightGeneration();
		return (_cache.result = next);
	}

	/**
	 * The blocks of the last streaming render that still stand in `text`: up to
	 * the first one whose text was rewritten or whose end is no longer where a
	 * block starts (a setext underline or a link definition changed what came
	 * before it). None for a reply that had finished: its blocks carry its
	 * buttons and ticks.
	 */
	function standing(text: string, starts: number[]): SettledBlock[] {
		const { content, wasStreaming, result } = _cache;
		if (!wasStreaming) return [];
		let same = text.startsWith(content) ? content.length : 0;
		if (!same) while (same < text.length && text[same] === content[same]) same += 1;
		const safe = new Set(starts);
		const end = result.blocks.findIndex((block) => block.end > same || !safe.has(block.end));
		return end < 0 ? result.blocks : result.blocks.slice(0, end);
	}

	/** `blocks`, with those rendered again whose markup is out of date. The same list when none changed. */
	function refreshed(text: string, blocks: SettledBlock[], hide: readonly string[], isStreaming: boolean): SettledBlock[] {
		// Per delta: nothing can be out of date until a grammar loads.
		if (isStreaming && _cache.grammars === highlightGeneration()) return blocks;
		let start = 0;
		let changed = false;
		const next = blocks.map((block) => {
			const from = start;
			start = block.end;
			// What the sanitiser left does not say whether a block had hidden media: render each again.
			if (block.hide.join('\n') === hide.join('\n') && block.highlightGen === highlightGenerationFor(block.html) && idsRegistered(block.html)) return block;
			const again = renderSettled(text, from, block.end, hide);
			if (again.html === block.html) return Object.assign(block, again);
			changed = true;
			return again;
		});
		return changed ? next : blocks;
	}

	function renderSettled(text: string, from: number, end: number, hide: readonly string[]): SettledBlock {
		const html = from === 0 && end === text.length
			? finishedMarkdown(text, hide)
			: sanitizeHtml(renderChatMarkdown(text.slice(from, end), true, { hide: new Set(hide) }));
		return { html, end, hide, highlightGen: highlightGenerationFor(html) };
	}

	/**
	 * Inject the streaming cursor inside the last text-containing element
	 * so it appears inline with the text instead of below block elements.
	 */
	function injectStreamingCursor(html: string): string {
		const inlineClosingTags = ['</p>', '</li>', '</td>', '</th>', '</span>', '</strong>', '</em>', '</a>', '</code>'];

		let lastIndex = -1;
		for (const tag of inlineClosingTags) {
			const idx = html.lastIndexOf(tag);
			if (idx > lastIndex) {
				lastIndex = idx;
			}
		}

		if (lastIndex !== -1) {
			return html.slice(0, lastIndex) + STREAMING_CURSOR + html.slice(lastIndex);
		}
		return html + STREAMING_CURSOR;
	}

	// ── Code-block copy ────────────────────────────────────────────────────
	// Delegated rather than inline: the markup comes out of {@html}, so there is
	// no component instance to bind to, and an inline onclick would have to
	// survive DOMPurify. Reading the code back out of the rendered <pre> also
	// means the button always copies exactly what is on screen.
	let copyError = $state('');
	const _copyTimers = new Set<ReturnType<typeof setTimeout>>();

	async function handleProseClick(e: MouseEvent) {
		const target = e.target as HTMLElement | null;
		const run = target?.closest?.('.code-run-btn') as HTMLElement | null;
		if (run) {
			e.preventDefault();
			e.stopPropagation();
			if (run.getAttribute('aria-disabled') === 'true' || !sessionId) return;
			const block = lookupCommandBlock(run.closest<HTMLElement>('.codeblock')?.dataset.cbId);
			if (block) terminals.request(sessionId, run.dataset.act === 'paste' ? 'paste' : 'open', block, run);
			return;
		}
		const btn = target?.closest?.('.code-copy-btn') as HTMLElement | null;
		if (!btn) return;
		e.preventDefault();
		e.stopPropagation();
		const code = btn.closest('.codeblock')?.querySelector('pre code')?.textContent ?? '';
		if (!code) return;
		copyError = '';
		try {
			await copyText(code);
		} catch {
			btn.classList.remove('is-copied');
			btn.title = COPY_ERROR_MESSAGE;
			copyError = COPY_ERROR_MESSAGE;
			return;
		}
		btn.removeAttribute('title');
		btn.classList.add('is-copied');
		const timer = setTimeout(() => {
			btn.classList.remove('is-copied');
			_copyTimers.delete(timer);
		}, 1200);
		_copyTimers.add(timer);
	}

	/**
	 * Strip markdown/HTML and prepare text for TTS
	 */
	function prepareTextForTTS(text: string): string {
		// Remove code blocks
		let cleaned = text.replace(/```[\s\S]*?```/g, ' code block ');
		// Remove inline code
		cleaned = cleaned.replace(/`[^`]+`/g, ' code ');
		// Remove image markdown
		cleaned = cleaned.replace(/!\[[^\]]*\]\([^)]+\)/g, '');
		// Remove link markdown but keep text
		cleaned = cleaned.replace(/\[([^\]]+)\]\([^)]+\)/g, '$1');
		// Remove bold markers (** or __) but keep text - use non-greedy match
		cleaned = cleaned.replace(/\*\*(.*?)\*\*/g, '$1');
		cleaned = cleaned.replace(/__(.*?)__/g, '$1');
		// Remove italic markers (* or _) but keep text - use non-greedy match
		cleaned = cleaned.replace(/\*(.*?)\*/g, '$1');
		cleaned = cleaned.replace(/_(.*?)_/g, '$1');
		// Remove headers
		cleaned = cleaned.replace(/^#{1,6}\s+/gm, '');
		// Remove horizontal rules
		cleaned = cleaned.replace(/^[-*_]{3,}$/gm, '');
		// Remove numbered list markers (e.g., "1. ", "2. ", "10. ")
		cleaned = cleaned.replace(/^\d+\.\s+/gm, '');
		// Remove bullet list markers (e.g., "- ", "* ", "+ ")
		cleaned = cleaned.replace(/^[-*+]\s+/gm, '');
		// Remove blockquotes
		cleaned = cleaned.replace(/^>\s*/gm, '');
		// Remove table formatting (pipes and alignment markers)
		cleaned = cleaned.replace(/\|/g, ' ');
		cleaned = cleaned.replace(/^[\s\-:]+$/gm, '');

		// Remove emojis (surrogate pairs for emoji ranges)
		cleaned = cleaned.replace(/[\uD83C-\uDBFF][\uDC00-\uDFFF]/g, '');

		// Remove specific unicode symbol ranges that cause TTS issues:
		// - Misc symbols (U+2600-U+26FF) - weather, zodiac, chess, etc.
		// - Dingbats (U+2700-U+27BF) - ornaments, arrows, etc.
		// - Arrows (U+2190-U+21FF)
		// - Mathematical operators (U+2200-U+22FF)
		// - Box drawing (U+2500-U+257F)
		// - Geometric shapes (U+25A0-U+25FF)
		// - Variation selectors (U+FE00-U+FE0F)
		// - Zero-width characters (U+200B-U+200D, U+FEFF)
		cleaned = cleaned.replace(/[\u2600-\u26FF\u2700-\u27BF\u2190-\u21FF\u2200-\u22FF\u2500-\u257F\u25A0-\u25FF\uFE00-\uFE0F\u200B-\u200D\uFEFF]/g, '');

		// Remove common decorative symbols that might appear in text
		cleaned = cleaned.replace(/[•◦▪▫●○◆◇★☆✓✔✗✘✕✖]/g, '');

		// Clean up extra whitespace
		cleaned = cleaned.replace(/\s+/g, ' ').trim();
		// Limit length for TTS (4000 chars max)
		if (cleaned.length > 4000) {
			cleaned = cleaned.substring(0, 4000) + '...';
		}
		return cleaned;
	}

	/**
	 * Handle reading the message with TTS
	 */
	async function handleRead() {
		// If already reading, stop
		if (isReading && currentAudio) {
			currentAudio.pause();
			currentAudio.currentTime = 0;
			currentAudio = null;
			isReading = false;
			return;
		}

		const ttsText = prepareTextForTTS(content);
		if (!ttsText) return;

		isReading = true;
		let audioUrl: string | null = null;

		try {
			const response = await fetch(`${apiBase()}/settings/tts/stream`, withAuth({
				method: 'POST',
				headers: { 'Content-Type': 'application/json' },
				body: JSON.stringify({
					text: ttsText,
					output_format: 'mp3'
				})
			}));

			if (!response.ok) {
				throw new Error(`TTS request failed: ${response.status}`);
			}

			const audioBlob = await response.blob();
			audioUrl = URL.createObjectURL(audioBlob);

			const audio = new Audio(audioUrl);
			currentAudio = audio;

			audio.onended = () => {
				isReading = false;
				currentAudio = null;
				if (audioUrl) URL.revokeObjectURL(audioUrl);
			};

			audio.onerror = () => {
				console.error('Audio playback error');
				isReading = false;
				currentAudio = null;
				if (audioUrl) URL.revokeObjectURL(audioUrl);
			};

			await audio.play();
		} catch (e) {
			console.error('Failed to generate TTS:', e);
			isReading = false;
			currentAudio = null;
			if (audioUrl) URL.revokeObjectURL(audioUrl);
		}
	}

	// Cleanup on component destroy
	onDestroy(() => {
		if (currentAudio) {
			currentAudio.pause();
			currentAudio = null;
		}
		for (const timer of _copyTimers) clearTimeout(timer);
		_copyTimers.clear();
		_tw.destroy();
	});
</script>

{#if copyError}<p role="alert" class="text-sm text-destructive">{copyError}</p>{/if}

<div
	class="w-full overflow-hidden message-container"
	class:has-footer={showFooter}
	onmouseenter={() => isHovered = true}
	onmouseleave={() => { isHovered = false; showActionsOnMobile = false; }}
	ontouchstart={handleTouchStart}
	ontouchend={(e) => { const target = e.target; if (target instanceof HTMLElement && !target.closest('a, button, pre, code, video, .media-overlay-buttons')) { showActionsOnMobile = !showActionsOnMobile; } }}
	role="article"
>
	<div class="min-w-0 max-w-full">
		{#if !nameAbove}
			<TurnSpeaker name={speakerName} {timestamp} {streaming} />
		{/if}
		<div class="overflow-hidden max-w-full">
			<!-- svelte-ignore a11y_click_events_have_key_events -->
			<!-- svelte-ignore a11y_no_static_element_interactions -->
			<div
				class="prose prose-sm abody max-w-none wrap-break-word"
				style="overflow-wrap: anywhere; word-break: break-word;"
				onclick={handleProseClick}
				onchange={handleTaskChange}
				bind:this={proseEl}
				use:retryImages
			>
				<!-- use:retryImages — a reply image can 404 for a few seconds when the
				     chat is viewed through another worker than the one running it. -->
				{#if content}
					<!-- Settled blocks (each stays mounted), artifacts at their links, streaming tail -->
					{#each pieces as piece ('key' in piece ? piece.key : piece)}{#if 'preview' in piece}<HtmlPreview href={piece.preview.href} filename={piece.preview.filename} {sessionId} />{:else}{@html routeChatFiles(piece.html, rendered.sessionId)}{/if}{/each}{@html routeChatFiles(rendered.tail, rendered.sessionId)}
					{#if pendingPreview}
						<div class="html-artifact-pending not-prose" style:height={`${HTML_PREVIEW_INITIAL_HEIGHT}px`} aria-hidden="true">
							<span class="pending-label">{pendingPreview}</span>
						</div>
					{/if}
				{:else if streaming && !hasPartialMessages}
					<!-- Only show placeholder dots when partial messages is disabled -->
					<div class="flex gap-1 py-2">
						<span class="w-2 h-2 bg-muted-foreground rounded-full animate-pulse"></span>
						<span class="w-2 h-2 bg-muted-foreground rounded-full animate-pulse" style="animation-delay: 200ms"></span>
						<span class="w-2 h-2 bg-muted-foreground rounded-full animate-pulse" style="animation-delay: 400ms"></span>
					</div>
				{/if}
			</div>
		</div>
		{#if showFooter}
			<div class="ameta" class:is-actions-only={!metadata}>
				{#if metadata && timestamp}<time class="ameta-time" datetime={messageTimeISO(timestamp)} title={formatMessageTimeFull(timestamp)}>{formatMessageTime(timestamp)}</time>{/if}
				{#if metadata?.stopped}
					<!-- The user stopped the turn while this reply was being written.
					     A mark beside the reply, never part of its text, so Copy
					     takes only what the model wrote. -->
					<span class="stopped-badge" title="You stopped this reply before it finished" data-testid="reply-stopped">Stopped</span>
				{/if}
				{#if metadata?.usage_estimated}
					<!-- The turn's token counts (and so its cost) were estimated by
					     the harness: the provider reported no usage, or the reply
					     was stopped before it arrived. -->
					<UsageEstimatedBadge />
				{/if}
				{#if metadata?.total_cost_usd}
					<span>{formatCost(metadata.total_cost_usd as number)}</span>
				{:else if metadata?.cost_usd}
					<span>{formatCost(metadata.cost_usd as number)}</span>
				{/if}
				{#if metadata?.cost_unpriced}
					<span title="No price was available for at least one call. Any amount shown excludes unpriced calls.">{metadata.total_cost_usd || metadata.cost_usd ? 'Partial cost' : 'Unpriced'}</span>
				{/if}
				{#if metadata?.duration_ms}
					<span>{((metadata.duration_ms as number) / 1000).toFixed(1)}s</span>
				{/if}
				{#if metadata?.tokens_out && metadata?.duration_ms && (metadata.duration_ms as number) > 0}
					<span>{((metadata.tokens_out as number) / ((metadata.duration_ms as number) / 1000)).toFixed(1)} t/s</span>
				{/if}
				{#if canCopy}
					<div class="assistant-actions" class:is-visible={showActions}>
						<!-- A block with no stats row (mid-turn, or a reply without
						     metadata) has no visible time; show it with the actions on
						     hover, as the user bubble does. -->
						{#if timestamp && !metadata}<time class="assistant-time" datetime={messageTimeISO(timestamp)} title={formatMessageTimeFull(timestamp)}>{formatMessageTime(timestamp)}</time>{/if}
						<MessageActions
							{sessionId}
							messageContent={content}
							messageRole="assistant"
							copyAs="markdown"
							{rowId}
							{messageUuid}
							{canRead}
							isStreaming={streaming}
							onRead={handleRead}
							{isReading}
							{onRewindComplete}
						/>
					</div>
				{/if}
			</div>
		{/if}
	</div>
</div>

<style>
	/* Holds the place of an HTML artifact the streaming reply links to; the
	   settled reply puts the page itself at its link. Matches HtmlPreview's
	   loading surface so the hand-off does not flash. */
	.html-artifact-pending {
		position: relative;
		margin: 14px 0 4px;
		overflow: hidden;
		border-radius: calc(var(--radius) + 2px);
		background: color-mix(in oklch, var(--muted) 42%, transparent);
	}
	.html-artifact-pending::before {
		content: '';
		position: absolute;
		inset: 0;
		background: linear-gradient(100deg, transparent 20%, color-mix(in oklch, var(--foreground) 5%, transparent) 50%, transparent 80%);
		transform: translateX(-100%);
		animation: artifact-sweep 1.8s cubic-bezier(.4, 0, .2, 1) infinite;
	}
	.pending-label {
		position: absolute;
		left: 14px;
		bottom: 12px;
		font-size: var(--fs-caption);
		line-height: 1;
		color: var(--subtle-foreground);
	}
	@keyframes artifact-sweep { to { transform: translateX(100%); } }
	@media (prefers-reduced-motion: reduce) { .html-artifact-pending::before { animation: none; } }
	/* On touch the settled page has its row of controls below it. */
	@media (pointer: coarse) { .html-artifact-pending { margin-bottom: 42px; } }

	/* A task item shows its checkbox in place of the list bullet (#1813). */
	.abody :global(li:has(> input[type='checkbox'])),
	.abody :global(li:has(> p > input[type='checkbox'])) {
		list-style: none;
	}
	.abody :global(li input[type='checkbox']) {
		margin: 0 0.45em 0 0;
		vertical-align: -0.1em;
	}
	.abody :global(li input[type='checkbox']:not(:disabled)) {
		cursor: pointer;
	}
	.message-container {
		position: relative;
	}

	.ameta {
		margin-top: 10px;
		display: flex;
		align-items: center;
		gap: 12px;
		font-size: var(--fs-label);
		font-variant-numeric: tabular-nums;
		color: var(--subtle-foreground);
	}

	/* A mid-turn block has no stats, only the copy button: sit it closer to
	   the prose it belongs to, as the user bubble's actions do. */
	.ameta.is-actions-only {
		margin-top: 4px;
	}

	/* Space is always reserved so revealing the controls on hover never
	   reflows the transcript — only opacity changes. Keyboard focus reveals
	   them too, so tabbing onto the button never lands on something invisible. */
	/* Left-aligned with the reply it belongs to, after any stats: the reply
	   starts at the left edge, so its actions do too. */
	.assistant-actions {
		display: flex;
		align-items: center;
		gap: 8px;
		opacity: 0;
		pointer-events: none;
		transition: opacity 0.12s ease;
	}

	.assistant-time {
		font-size: var(--fs-label);
		font-variant-numeric: tabular-nums;
		color: var(--subtle-foreground);
		white-space: nowrap;
	}

	.ameta-time {
		white-space: nowrap;
	}

	/* Same chip as the usage-estimated marker (UsageEstimatedBadge). */
	.stopped-badge {
		display: inline-flex;
		align-items: center;
		padding: 0 5px;
		border-radius: 4px;
		border: 1px solid color-mix(in srgb, var(--muted-foreground) 45%, transparent);
		color: var(--muted-foreground);
		font-size: 0.85em;
		font-weight: 600;
		line-height: 1.5;
		white-space: nowrap;
		user-select: none;
	}

	.assistant-actions.is-visible,
	.assistant-actions:focus-within {
		opacity: 1;
		pointer-events: auto;
	}

	/* Touch: the controls stay visible, and the row is a full 44px with the
	   button inset 6px from the edge. The message container clips overflow,
	   so this is what leaves room for the button's invisible 44px hit area
	   (MessageActions) instead of cutting it off at the right and bottom. */
	@media (max-width: 639px) {
		.ameta {
			min-height: 44px;
			gap: 9px;
		}

		.assistant-actions {
			opacity: 1;
			pointer-events: auto;
			margin-right: 6px;
		}
	}

	@media (prefers-reduced-motion: reduce) {
		.assistant-actions { transition: none; }
	}

	/* ── Tables: a quiet Copy menu above the right edge (TableCopyMenu) ── */
	/* The wrapper scrolls sideways instead of the table, so the table keeps
	   real table layout: the global prose rule splits thead and tbody into
	   two separate tables whose columns do not line up. */
	.abody :global(.md-table) {
		margin: 0.5rem 0 1rem;
		min-width: 0;
		overflow-x: auto;
		-webkit-overflow-scrolling: touch;
	}
	.abody :global(.md-table > table) {
		display: table;
		width: 100%;
		margin-top: 0;
		margin-bottom: 0;
		overflow: visible;
	}
	/* No Copy bar yet (still streaming): hold its height (24px button + 4px),
	   so a finished reply does not push down everything below each table. */
	.abody :global(.md-table > table:first-child) {
		margin-top: 28px;
	}
	.abody :global(.md-table > table > thead) {
		display: table-header-group;
	}
	.abody :global(.md-table > table > tbody) {
		display: table-row-group;
	}
	/* Break between words only: the prose's break-word let a cell shrink to
	   one letter per line. */
	.abody :global(.md-table :is(th, td)) {
		overflow-wrap: normal;
		word-break: normal;
	}
	.abody :global(.md-table) {
		container-type: inline-size;
	}
	/* Narrow column (phone, split pane): columns take their natural width up
	   to 20rem and the table scrolls sideways, instead of squeezing every
	   column to its longest word. */
	@container (max-width: 600px) {
		.abody :global(.md-table > table) {
			width: max-content;
			min-width: 100%;
		}
		.abody :global(.md-table :is(th, td)) {
			max-width: 20rem;
		}
	}
	/* Stays put while a wide table scrolls under it. */
	.abody :global(.md-table-bar) {
		position: sticky;
		left: 0;
		display: flex;
		justify-content: flex-end;
		/* Room for the button's larger touch area, so it never makes the
		   wrapper scroll. */
		padding-right: 6px;
		margin-bottom: 4px;
	}

	/* ── Code block chrome (markup produced by $lib/utils/chat-markdown) ── */
	.abody :global(.codeblock) {
		margin: 0 0 14px;
		border-radius: var(--radius-card);
		border: 1px solid var(--border);
		background: var(--code-bg);
		overflow: hidden;
	}

	.abody :global(.codehead) {
		display: flex;
		align-items: center;
		gap: 7px;
		padding: 6px 6px 0 14px;
	}

	/* No filename: the language leads the row. */
	.abody :global(.codehead .fname:empty) {
		display: none;
	}
	.abody :global(.codehead .fname:empty + .lang) {
		margin-right: auto;
	}

	.abody :global(.codehead .fname) {
		font-family: var(--font-mono);
		font-size: var(--fs-label);
		color: var(--muted-foreground);
		margin-right: auto;
		min-width: 0;
		overflow: hidden;
		text-overflow: ellipsis;
		white-space: nowrap;
	}

	.abody :global(.codehead .lang) {
		font-size: var(--fs-label);
		color: var(--muted-foreground);
		flex: none;
	}

	.abody :global(.code-copy-btn) {
		width: 24px;
		height: 24px;
		flex: none;
		border: none;
		background: transparent;
		border-radius: 6px;
		display: grid;
		place-items: center;
		cursor: pointer;
		color: var(--subtle-foreground);
		transition: background-color 0.13s ease, color 0.13s ease;
	}

	.abody :global(.code-copy-btn:hover) {
		background: var(--accent);
		color: var(--foreground);
	}

	/* Terminal buttons on shell blocks (#1945): text chips before Copy. */
	.abody :global(.codehead .cb-target) {
		display: inline-flex;
		font-family: var(--font-mono);
		font-size: 10.5px;
		color: var(--subtle-foreground);
		white-space: nowrap;
		min-width: 0;
		max-width: 40ch;
		flex: 0 1 auto;
	}

	/* The worker and shell stay whole; only the folder name gives way. */
	.abody :global(.cb-target .cb-t-worker),
	.abody :global(.cb-target .cb-t-shell),
	.abody :global(.cb-target .cb-t-sep) {
		flex: none;
		white-space: pre;
	}

	.abody :global(.cb-target .cb-t-folder) {
		min-width: 2ch;
		overflow: hidden;
		text-overflow: ellipsis;
	}

	/* A folder named by the fence: its own row, full path, every screen size. */
	.abody :global(.cb-where) {
		display: flex;
		flex-wrap: wrap;
		align-items: baseline;
		gap: 2px 8px;
		padding: 5px 11px;
		border-bottom: 1px solid var(--border);
		background: color-mix(in oklch, var(--muted) 25%, transparent);
		font: 11px/1.45 var(--font-mono);
		color: var(--muted-foreground);
	}

	.abody :global(.cb-where-label) {
		font-family: var(--font-sans);
		color: var(--subtle-foreground);
	}

	.abody :global(.cb-where-path) {
		color: var(--foreground);
		overflow-wrap: anywhere;
	}

	/* A character that could hide or pass for ASCII, shown as its code point. */
	.abody :global(.cb-where-cp) {
		display: inline-block;
		margin: 0 1px;
		padding: 0 3px;
		border: 1px solid color-mix(in oklch, var(--warning) 55%, transparent);
		border-radius: 3px;
		background: color-mix(in oklch, var(--warning) 14%, transparent);
		color: var(--warning);
		font-size: 10px;
		line-height: 1.35;
		vertical-align: 1px;
	}

	.abody :global(.cb-where-meta) {
		color: var(--subtle-foreground);
	}

	.abody :global(.cb-where-flag) {
		margin-left: auto;
		padding: 0 6px;
		border: 1px solid color-mix(in oklch, var(--warning) 45%, transparent);
		border-radius: 4px;
		background: color-mix(in oklch, var(--warning) 12%, transparent);
		color: var(--warning);
		font: 600 10.5px/1.6 var(--font-sans);
		white-space: nowrap;
	}

	.abody :global(.cb-where.outside),
	.abody :global(.cb-where.unusual) {
		background: color-mix(in oklch, var(--warning) 7%, transparent);
		box-shadow: inset 2px 0 0 var(--warning);
	}

	.abody :global(.cb-where.refused) {
		font-family: var(--font-sans);
		box-shadow: inset 2px 0 0 var(--warning);
	}

	.abody :global(.cb-where-flag + .cb-where-flag),
	.abody :global(.cb-where.refused .cb-where-flag) {
		margin-left: 0;
	}

	.abody :global(.cb-where-reason) {
		color: var(--foreground);
	}

	.abody :global(.code-run-btn) {
		display: inline-flex;
		align-items: center;
		gap: 5px;
		height: 24px;
		padding: 0 8px;
		flex: none;
		border: 1px solid var(--border);
		border-radius: 6px;
		background: transparent;
		color: var(--muted-foreground);
		font: 500 11.5px var(--font-sans);
		cursor: pointer;
		transition: background-color 0.13s ease, color 0.13s ease, border-color 0.13s ease;
	}

	.abody :global(.code-run-btn:hover:not([aria-disabled='true'])) {
		border-color: color-mix(in oklab, var(--primary) 45%, var(--border));
		background: color-mix(in oklch, var(--primary) 10%, transparent);
		color: var(--foreground);
	}

	.abody :global(.code-run-btn:active:not([aria-disabled='true'])) {
		transform: translateY(1px);
	}

	.abody :global(.code-run-btn:focus-visible),
	.abody :global(.code-copy-btn:focus-visible) {
		outline: 2px solid var(--ring);
		outline-offset: 1px;
	}

	.abody :global(.code-run-btn[aria-disabled='true']) {
		opacity: 0.45;
		cursor: not-allowed;
	}

	.abody :global(.code-run-btn svg) {
		color: var(--primary);
		flex: none;
	}

	@media (max-width: 700px) {
		.abody :global(.codehead .cb-target) { display: none; }
		.abody :global(.code-run-btn) { height: 32px; padding: 0 9px; }
		.abody :global(.code-run-btn[data-act='open'] .cb-run-label) { display: none; }
		.abody :global(.code-copy-btn) { width: 32px; height: 32px; }
	}

	.abody :global(.code-copy-btn .cb-check) {
		display: none;
	}

	.abody :global(.code-copy-btn.is-copied) {
		color: var(--emerald);
	}

	.abody :global(.code-copy-btn.is-copied .cb-copy) {
		display: none;
	}

	.abody :global(.code-copy-btn.is-copied .cb-check) {
		display: block;
	}

	.abody :global(.codeblock .cb-pre) {
		margin: 0;
		padding: 4px 14px 14px;
		overflow-x: auto;
		background: transparent;
		border: 0;
		border-radius: 0;
		font-family: var(--font-mono);
		font-size: var(--fs-small);
		line-height: 1.6;
		color: var(--muted-foreground);
	}

	.abody :global(.codeblock .cb-pre code) {
		font-size: inherit;
		line-height: inherit;
		background: transparent;
		padding: 0;
		border: none;
	}

	/* Shiki emits both palettes as custom properties on every span, so one
	   highlighted string serves both themes and a theme switch never
	   invalidates the highlight cache. */
	.abody :global(.codeblock .cb-pre span) {
		color: var(--shiki-light, inherit);
	}

	:global(html.dark) .abody :global(.codeblock .cb-pre span) {
		color: var(--shiki-dark, inherit);
	}
</style>
