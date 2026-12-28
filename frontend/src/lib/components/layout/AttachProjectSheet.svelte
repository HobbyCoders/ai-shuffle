<script lang="ts">
	/**
	 * AttachProjectSheet — give a running no-project session its project
	 * (#371 step 4). A centred sheet on desktop, a bottom sheet on the phone
	 * (mobile/src/mobile.css) that a downward drag or flick dismisses.
	 *
	 * Lists the projects the worker that runs the session has a checkout of
	 * (this worker, or the other worker for a session it runs; others show
	 * which worker has them, greyed), says what appears once attached, and
	 * states plainly that it is one-way before the confirm. The backend holds
	 * the same rule (POST /sessions/{id}/attach-project refuses a second
	 * attach, and relays one for a session another worker runs).
	 */
	import { ChevronLeft, ChevronRight, FolderClosed, GitBranch, Lock, ShieldCheck, SquareTerminal, X, Check, Loader2 } from 'lucide-svelte';
	import { clusterProjects, projects } from '$lib/stores/app-data.svelte';
	import { activeSession } from '$lib/stores/active-session';
	import { attachProject } from '$lib/api/sessions';
	import { getErrorMessage } from '$lib/api/client';
	import { attachRefusals, beginAttach } from '$lib/stores/session/attach-refusals';
	import { notify } from '$lib/stores/notifications';
	import { focusTrap } from '$lib/components/ui/focus-trap';
	import { portal } from '$lib/components/ui/portal';
	import {
		canStartSheetDrag,
		moveSheetDrag,
		sheetDragDismisses,
		startSheetDrag,
		type DragPoint,
		type SheetDrag
	} from '$lib/components/ui/sheet-drag';
	import { platform } from '$lib/stores/platform.svelte';
	import PhoneMenu from '$lib/components/ui/PhoneMenu.svelte';
	import { obscuresTranscript } from '$lib/components/chat/transcript-reading-area';
	import { buildWorkspacePickerItems, pickerGroupIds } from './workspace-catalog';
	import { groups, organizeByGroups } from '$lib/stores/groups.svelte';
	import { tick } from 'svelte';
	import { ATTACH_GAINS, attachChoice, attachWarning, type AttachOwner } from '$lib/components/chat/session-scope';
	import { closeOnPhoneBack } from '$lib/navigation/close-on-back.svelte';

	interface Props {
		open: boolean;
		sessionId: string;
		agentName: string | null;
		/** Why attaching is not possible right now (busy, owner offline), or null. */
		blockedReason: string | null;
		/** The worker that runs the session when it is not this one, else null. */
		owner?: AttachOwner | null;
		onClose: () => void;
	}

	let { open, sessionId, agentName, blockedReason, owner = null, onClose }: Props = $props();

	/** How long a relayed attach waits for this worker's mirrored row before
	 *  closing with a notice (the row is applied here within seconds). */
	const ATTACH_ROW_WAIT_MS = 15_000;

	let picked = $state<string | null>(null);
	let attaching = $state(false);
	let error = $state<string | null>(null);

	const items = $derived(
		buildWorkspacePickerItems($projects, $clusterProjects).map((item) => ({
			...item,
			...attachChoice(item, $clusterProjects, owner)
		}))
	);
	const pickedItem = $derived(items.find((i) => i.id === picked) ?? null);
	// The user's project groups are folders: a group row opens its projects,
	// Back returns. The rows listed are the radios the arrow keys move through.
	let openGroupName = $state<string | null>(null);
	const organized = $derived(organizeByGroups(items, 'projects', $groups, pickerGroupIds));
	const groupRows = $derived(
		organized.groupOrder
			.map((g) => ({ name: g.name, items: organized.grouped.get(g.name) ?? [] }))
			.filter((g) => g.items.length > 0)
	);
	const openGroup = $derived(groupRows.find((g) => g.name === openGroupName) ?? null);
	const listed = $derived(openGroup ? openGroup.items : groupRows.length ? organized.ungrouped : items);
	let listRef = $state<HTMLDivElement | null>(null);
	async function enterGroup(name: string | null) {
		const from = openGroupName;
		openGroupName = name;
		await tick();
		// Keep the keyboard in the list: into the group's first stop, or back
		// onto the group row that opened it.
		const target = name
			? listRef?.querySelector<HTMLElement>('[role="radio"][tabindex="0"], .group-back')
			: listRef?.querySelector<HTMLElement>(`[data-group="${CSS.escape(from ?? '')}"]`);
		target?.focus({ preventScroll: true });
	}
	const warning = $derived(attachWarning(agentName, pickedItem?.name));
	const canAttach = $derived(!!pickedItem && pickedItem.pickable && !blockedReason && !attaching);

	$effect(() => {
		if (!open) { picked = null; openGroupName = null; error = null; attaching = false; dragY = 0; dragging = false; leaving = false; gesture = null; }
	});

	// ── Phone: drag the sheet down to dismiss it ──────────────────────
	// Touch Events decide before the browser pans, so a pull from the handle,
	// the header or a list already at its top moves the sheet, while a list
	// scrolled down keeps scrolling. A mouse drives the same gesture through
	// Pointer Events. Nothing moves while the attach is in flight.
	const LEAVE_MS = 220;
	let sheetRef = $state<HTMLDivElement | null>(null);
	let dragY = $state(0);
	let dragging = $state(false);
	let leaving = $state(false);
	let gesture: SheetDrag | null = null;
	let mouseId: number | null = null;
	const scrimOpacity = $derived(
		dragY > 0 && sheetRef ? Math.max(0, 1 - dragY / Math.max(1, sheetRef.offsetHeight)) : undefined
	);

	function reducedMotion(): boolean {
		return typeof matchMedia === 'function' && matchMedia('(prefers-reduced-motion: reduce)').matches;
	}

	function beginDrag(target: EventTarget | null, point: DragPoint): boolean {
		gesture = null;
		if (!platform.isMobile || attaching || leaving || !sheetRef) return false;
		gesture = startSheetDrag(point, canStartSheetDrag(target, sheetRef));
		return true;
	}

	/** True when the move belongs to the sheet and the page must not scroll. */
	function moveDrag(point: DragPoint): boolean {
		if (!gesture) return false;
		if (attaching) { cancelDrag(); return false; }
		const mode = moveSheetDrag(gesture, point);
		if (mode === 'scroll') { gesture = null; return false; }
		if (mode === 'drag') {
			dragging = true;
			dragY = gesture.offset;
			return true;
		}
		// Inside the slop nothing is cancelled: on Android a cancelled first
		// move can keep the list from scrolling for the rest of the touch, so a
		// small downward wobble before an upward swipe must stay the list's.
		return false;
	}

	function endDrag(releaseTime: number) {
		const done = gesture;
		gesture = null;
		if (!done || done.mode !== 'drag') return;
		dragging = false;
		swallowNextClick();
		if (sheetDragDismisses(done, releaseTime) && !attaching) {
			if (reducedMotion()) { onClose(); return; }
			// Finish the slide from where the finger let go, then close.
			leaving = true;
			dragY = (sheetRef?.offsetHeight ?? 600) + 24;
			setTimeout(onClose, LEAVE_MS);
		} else {
			dragY = 0;
		}
	}

	function cancelDrag() {
		gesture = null;
		dragging = false;
		dragY = 0;
	}

	// The release that ends a drag must not also pick the row under it.
	function swallowNextClick() {
		const node = sheetRef;
		if (!node) return;
		const swallow = (ev: Event) => { ev.stopPropagation(); ev.preventDefault(); };
		node.addEventListener('click', swallow, { capture: true, once: true });
		setTimeout(() => node.removeEventListener('click', swallow, { capture: true }), 0);
	}

	const at = (t: { clientX: number; clientY: number }, time: number): DragPoint => ({ x: t.clientX, y: t.clientY, time });

	$effect(() => {
		const node = sheetRef;
		if (!node) return;
		const onTouchStart = (e: TouchEvent) => {
			if (e.touches.length !== 1) { cancelDrag(); return; }
			beginDrag(e.target, at(e.touches[0], e.timeStamp));
		};
		const onTouchMove = (e: TouchEvent) => {
			const touch = e.touches[0];
			if (touch && moveDrag(at(touch, e.timeStamp)) && e.cancelable) e.preventDefault();
		};
		const onTouchEnd = (e: TouchEvent) => endDrag(e.timeStamp);
		const onTouchCancel = () => cancelDrag();
		node.addEventListener('touchstart', onTouchStart, { passive: true });
		// Not passive: cancelling the move is what keeps the list from scrolling.
		node.addEventListener('touchmove', onTouchMove, { passive: false });
		node.addEventListener('touchend', onTouchEnd);
		node.addEventListener('touchcancel', onTouchCancel);
		return () => {
			node.removeEventListener('touchstart', onTouchStart);
			node.removeEventListener('touchmove', onTouchMove);
			node.removeEventListener('touchend', onTouchEnd);
			node.removeEventListener('touchcancel', onTouchCancel);
		};
	});

	function onPointerDown(e: PointerEvent) {
		if (e.pointerType === 'touch' || !e.isPrimary || e.button !== 0) return;
		if (beginDrag(e.target, at(e, e.timeStamp))) mouseId = e.pointerId;
	}

	function onPointerMove(e: PointerEvent) {
		if (mouseId === null || e.pointerId !== mouseId) return;
		const wasDragging = dragging;
		if (moveDrag(at(e, e.timeStamp))) {
			e.preventDefault();
			if (!wasDragging && dragging) sheetRef?.setPointerCapture?.(e.pointerId);
		}
	}

	function onPointerUp(e: PointerEvent) {
		if (mouseId === null || e.pointerId !== mouseId) return;
		mouseId = null;
		if (e.type === 'pointercancel') cancelDrag();
		else endDrag(e.timeStamp);
	}

	// Radiogroup keyboard model: one stop in the Tab order (the picked row, else
	// the first one that can be attached), and the arrow keys move the pick and
	// the focus together. Rows the session's worker has no checkout of can't be
	// picked, so the arrows skip them; they stay listed with their reason.
	let rowRefs = $state<Record<string, HTMLButtonElement | null>>({});
	const pickable = $derived(listed.filter((i) => i.pickable));
	const tabStop = $derived(pickable.some((i) => i.id === picked) ? picked : pickable[0]?.id ?? null);

	function onRadioKeydown(e: KeyboardEvent, id: string) {
		if (!pickable.length) return;
		const at = pickable.findIndex((i) => i.id === id);
		let next: number;
		switch (e.key) {
			case 'ArrowDown':
			case 'ArrowRight':
				next = (at + 1) % pickable.length;
				break;
			case 'ArrowUp':
			case 'ArrowLeft':
				next = (at - 1 + pickable.length) % pickable.length;
				break;
			case 'Home':
				next = 0;
				break;
			case 'End':
				next = pickable.length - 1;
				break;
			default:
				return;
		}
		e.preventDefault();
		if (attaching) return;
		picked = pickable[next].id;
		rowRefs[picked]?.focus();
	}

	// Android Back leaves an opened group first.
	closeOnPhoneBack('attachProject', () => open, () => {
		if (attaching) return;
		if (openGroup) void enterGroup(null);
		else onClose();
	});

	function onKeydown(e: KeyboardEvent) {
		if (open && e.key === 'Escape' && !attaching) {
			e.stopPropagation();
			onClose();
		}
	}

	// The pill remounts the sheet per chat (#1663). An answer that returns
	// after that must not close the sheet another chat has open since.
	let mounted = true;
	$effect(() => () => { mounted = false; });
	const closeIfMounted = () => { if (mounted) onClose(); };

	async function confirm() {
		if (!canAttach || !pickedItem) return;
		// Fix everything this attach needs now: by the time an answer returns
		// the page may show another chat.
		const id = sessionId;
		const relayTo = owner;
		const name = pickedItem.name;
		const agent = agentName?.trim() || 'Your agent';
		// Another worker runs the session: name the project by its shared
		// identity, since this worker's project ids mean nothing there.
		const target = relayTo
			? { project_v2_id: pickedItem.projectV2Id ?? '' }
			: { project_id: pickedItem.project };
		// The page moved to another chat while waiting. The attach still happened
		// on the server; that chat shows its project when it is opened again.
		const left = () => !mounted || !open || sessionId !== id || activeSession.current.sessionId !== id;
		const attempt = beginAttach(id);
		attaching = true;
		error = null;
		try {
			const result = await attachProject(id, target);
			if (!attempt.current()) return;
			if (left()) {
				closeIfMounted();
				return;
			}
			if (!relayTo) {
				activeSession.applyAttachedProject(id, result.project_id, result.project_v2_id, result.permission_mode ?? 'default');
			} else {
				const outcome = await activeSession.waitForAttachedRow(id, ATTACH_ROW_WAIT_MS);
				if (outcome === 'left' || left()) {
					closeIfMounted();
					return;
				}
				if (outcome === 'pending') {
					// The page holds a project only once this worker's own row does:
					// the upload, file and Git routes here read that row.
					notify(`${name} is attached on ${relayTo.name?.trim() || 'the worker that runs this chat'}. This page switches to it when it syncs.`);
					onClose();
					return;
				}
			}
			notify(`${name} attached. ${agent} now works in its checkout, on Ask first.`, { severity: 'success' });
			onClose();
		} catch (e) {
			if (!attempt.current()) return;
			const message = getErrorMessage(e, 'Could not attach the project.');
			if (left()) {
				attachRefusals.set(id, `Could not attach ${name}: ${message}`);
				closeIfMounted();
			} else {
				error = message;
			}
		} finally {
			attempt.finish();
			attaching = false;
		}
	}
</script>

<svelte:window onkeydown={onKeydown} />

{#snippet changes()}
	{#if platform.isMobile}<p class="phone-menu-note">{warning.body}</p>{/if}
	<div class="checkout-row">
		<span class="row-lbl">Checkout</span>
		<span class="row-val">Main checkout</span>
	</div>

	<div class="gains" aria-label="Appears after attaching">
		<span class="row-lbl">Appears after attaching</span>
		<ul>
			{#each ATTACH_GAINS as gain, i (gain)}
				<li style:--d="{i * 40}ms">
					{#if i === 0 || i === 1}<GitBranch size={13} strokeWidth={1.8} aria-hidden="true" />{:else if i === 3}<SquareTerminal size={13} strokeWidth={1.8} aria-hidden="true" />{:else}<FolderClosed size={13} strokeWidth={1.8} aria-hidden="true" />{/if}
					{gain}
				</li>
			{/each}
		</ul>
	</div>
{/snippet}

{#if open}
	<div class="attach-layer" use:portal use:obscuresTranscript>
		<button type="button" class="attach-scrim" aria-label="Close" tabindex="-1" style:opacity={scrimOpacity} onclick={() => !attaching && onClose()}></button>
		<div
			bind:this={sheetRef}
			class="attach-sheet"
			class:phone={platform.isMobile}
			class:dragging
			class:leaving
			role="dialog"
			aria-modal="true"
			aria-labelledby="attach-title"
			tabindex="-1"
			style:--sheet-drag="{dragY}px"
			use:focusTrap
			onpointerdown={onPointerDown}
			onpointermove={onPointerMove}
			onpointerup={onPointerUp}
			onpointercancel={onPointerUp}
		>
			<div class="grab" aria-hidden="true"></div>
			<header class="sheet-head">
				<div>
					<h2 id="attach-title">Attach a project</h2>
					{#if !platform.isMobile}<p class="sub">{agentName?.trim() || 'Your agent'} keeps this chat and gains a checkout.</p>{/if}
				</div>
				<button type="button" class="icon-btn" onclick={onClose} aria-label="Close" disabled={attaching}>
					<X size={16} strokeWidth={2} aria-hidden="true" />
				</button>
			</header>

			<div class="proj-list" bind:this={listRef}>
				{#if openGroup}
					<button type="button" class="proj-row group-back" onclick={() => enterGroup(null)}>
						<ChevronLeft size={15} strokeWidth={1.7} aria-hidden="true" />
						<span class="proj-name">{openGroup.name}</span>
					</button>
				{:else}
					{#each groupRows as group (group.name)}
						<button
							type="button"
							class="proj-row group-row"
							data-group={group.name}
							aria-label="{group.name}, {group.items.length} {group.items.length === 1 ? 'project' : 'projects'}{group.items.some((i) => i.id === picked) ? ', has the picked project' : ''}"
							onclick={() => enterGroup(group.name)}
						>
							<FolderClosed size={15} strokeWidth={1.7} aria-hidden="true" />
							<span class="proj-name">{group.name}</span>
							{#if group.items.some((i) => i.id === picked)}<Check size={14} strokeWidth={2.4} class="proj-check" aria-hidden="true" />{/if}
							<span class="group-count">{group.items.length}</span>
							<ChevronRight size={15} strokeWidth={1.7} aria-hidden="true" />
						</button>
					{/each}
					{#if groupRows.length && listed.length}<div class="group-divider" role="separator"></div>{/if}
				{/if}
				<div class="proj-radios" role="radiogroup" aria-label={openGroup ? `Project in ${openGroup.name}` : 'Project'}>
				{#each listed as item (item.id)}
					<button
						bind:this={rowRefs[item.id]}
						type="button"
						class="proj-row"
						class:selected={picked === item.id}
						role="radio"
						aria-checked={picked === item.id}
						aria-disabled={item.pickable ? undefined : 'true'}
						tabindex={item.id === tabStop ? 0 : -1}
						title={item.note ? `${item.name} — ${item.note}` : item.name}
						onclick={() => { if (item.pickable && !attaching) picked = item.id; }}
						onkeydown={(e) => onRadioKeydown(e, item.id)}
					>
						<FolderClosed size={15} strokeWidth={1.7} aria-hidden="true" />
						<span class="proj-name">{item.name}</span>
						{#if !item.pickable}
							{#if item.note}<span class="proj-note">{item.note}</span>{/if}
						{:else if picked === item.id}
							<Check size={14} strokeWidth={2.4} class="proj-check" aria-hidden="true" />
						{/if}
					</button>
				{:else}
					{#if !groupRows.length}<p class="empty">No projects yet. Add one from the Projects page.</p>{/if}
				{/each}
				</div>
			</div>

			{#if platform.isMobile}
				<PhoneMenu more={changes} moreLabel="What changes" />
			{:else}
				{@render changes()}
			{/if}

			<div class="one-way" role="note">
				<Lock size={15} strokeWidth={2} aria-hidden="true" />
				<div>
					<strong>{warning.title}</strong>
					{#if !platform.isMobile}<p>{warning.body}</p>{/if}
					<p class="access-note"><ShieldCheck size={13} strokeWidth={2} aria-hidden="true" />{warning.access}</p>
				</div>
			</div>

			{#if blockedReason}
				<p class="blocked" role="status">{blockedReason}</p>
			{/if}
			{#if error}
				<p class="error" role="alert">{error}</p>
			{/if}

			<footer class="sheet-foot">
				<!-- The phone's sheets are left with Close, Back, a drag or a tap outside. -->
				{#if !platform.isMobile}<button type="button" class="btn ghost" onclick={onClose} disabled={attaching}>Cancel</button>{/if}
				<button type="button" class="btn primary" onclick={confirm} disabled={!canAttach}>
					{#if attaching}<Loader2 size={14} strokeWidth={2} class="spin" aria-hidden="true" />{/if}
					{pickedItem ? `Attach ${pickedItem.name}` : 'Attach'}
				</button>
			</footer>
		</div>
	</div>
{/if}

<style>
	.attach-layer { position: fixed; inset: 0; z-index: 200; display: grid; place-items: center; padding: 16px; }
	.attach-scrim {
		position: absolute;
		inset: 0;
		border: none;
		background: var(--modal-overlay);
		animation: fade-in 200ms ease both;
		cursor: default;
	}
	.attach-sheet {
		position: relative;
		width: min(520px, 100%);
		max-height: min(640px, calc(100dvh - 32px));
		overflow-y: auto;
		padding: 18px 18px 16px;
		background: var(--popover);
		color: var(--foreground);
		border: 1px solid var(--border);
		border-radius: calc(var(--radius, 10px) * 1.4);
		box-shadow: var(--shadow-l);
		animation: sheet-in 260ms cubic-bezier(0.16, 1, 0.3, 1) both;
	}
	.attach-sheet:focus { outline: none; }
	.grab { display: none; }
	.sheet-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; margin-bottom: 14px; }
	h2 { font-family: var(--font-display, Georgia, serif); font-size: 1.375rem; font-weight: 700; letter-spacing: -0.02em; line-height: 1.2; }
	.sub { margin-top: 3px; font-size: 13px; color: var(--muted-foreground); }
	.icon-btn { display: grid; place-items: center; width: 30px; height: 30px; border: none; border-radius: 8px; background: transparent; color: var(--subtle-foreground); cursor: pointer; }
	.icon-btn:hover { background: var(--hover-overlay); color: var(--foreground); }
	.icon-btn:focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; }
	@media (max-width: 480px) {
		.icon-btn { width: 44px; height: 44px; flex-shrink: 0; }
	}

	.proj-list { display: flex; flex-direction: column; gap: 2px; max-height: 220px; overflow-y: auto; padding: 4px; margin: 0 -4px 12px; }
	.proj-row {
		display: flex; align-items: center; gap: 10px; min-height: 40px; padding: 0 10px;
		border: 1px solid transparent; border-radius: calc(var(--radius, 10px) * 0.8);
		background: transparent; color: var(--muted-foreground); font: inherit; font-size: 13.5px; text-align: left; cursor: pointer;
		transition: background 150ms ease, color 150ms ease, border-color 150ms ease;
	}
	.proj-row:hover:not([aria-disabled='true']) { background: var(--hover-overlay); color: var(--foreground); }
	.proj-row:focus-visible { outline: 2px solid var(--ring); outline-offset: 1px; }
	.proj-row.selected { color: var(--foreground); background: var(--selection-bg, color-mix(in oklch, var(--primary) 10%, transparent)); border-color: color-mix(in oklab, var(--primary) 40%, var(--border)); }
	.proj-row[aria-disabled='true'] { opacity: 0.5; cursor: not-allowed; }
	.proj-name { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-weight: 500; }
	.proj-note { font-size: 11.5px; color: var(--subtle-foreground); }
	.proj-row :global(.proj-check) { color: var(--primary); }
	.proj-radios { display: flex; flex-direction: column; gap: 2px; }
	.group-row .proj-name { color: var(--foreground); }
	.group-back { color: var(--muted-foreground); }
	.group-count { font-size: 11.5px; color: var(--muted-foreground); background: var(--muted); border-radius: 999px; padding: 1px 7px; }
	.group-divider { height: 1px; margin: 2px 0; background: var(--border-subtle); flex: none; }
	.empty { padding: 10px; font-size: 13px; color: var(--muted-foreground); }

	.row-lbl { font-size: 11.5px; font-weight: 500; color: var(--subtle-foreground); }
	.checkout-row { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 10px 12px; margin-bottom: 10px; border-radius: calc(var(--radius, 10px) * 0.8); background: var(--muted); }
	.row-val { font-size: 13px; font-weight: 500; color: var(--foreground); }

	.gains { padding: 2px 2px 12px; }
	.gains ul { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; }
	.gains li {
		display: inline-flex; align-items: center; gap: 6px; height: 26px; padding: 0 9px;
		border: 1px dashed var(--border-strong); border-radius: 999px;
		font-size: 12px; color: var(--muted-foreground);
		animation: chip-in 300ms cubic-bezier(0.16, 1, 0.3, 1) both; animation-delay: var(--d);
	}

	.one-way {
		display: flex; gap: 10px; padding: 12px; margin-bottom: 12px;
		border: 1px solid var(--status-warning-border, color-mix(in oklch, var(--warning) 28%, transparent));
		background: var(--status-warning-bg, color-mix(in oklch, var(--warning) 12%, transparent));
		border-radius: calc(var(--radius, 10px) * 0.9);
		color: var(--warning);
	}
	.one-way :global(svg) { flex: none; margin-top: 2px; }
	.one-way strong { display: block; font-size: 13px; font-weight: 600; color: var(--foreground); }
	.one-way p { margin-top: 2px; font-size: 12.5px; line-height: 1.45; color: var(--muted-foreground); }
	.one-way .access-note { display: flex; align-items: flex-start; gap: 6px; margin-top: 6px; color: var(--foreground); font-weight: 500; }
	.one-way .access-note :global(svg) { margin-top: 2px; color: var(--muted-foreground); }
	.blocked, .error { margin-bottom: 10px; font-size: 12.5px; }
	.blocked { color: var(--muted-foreground); }
	.error { color: var(--destructive); }

	.sheet-foot { display: flex; justify-content: flex-end; gap: 8px; }
	.btn { display: inline-flex; align-items: center; gap: 6px; height: 36px; padding: 0 14px; border-radius: calc(var(--radius, 10px) * 0.8); font: inherit; font-size: 13px; font-weight: 550; cursor: pointer; border: 1px solid transparent; transition: background 150ms ease, opacity 150ms ease; }
	.btn:focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; }
	.btn.ghost { background: transparent; border-color: var(--border); color: var(--foreground); }
	.btn.ghost:hover:not(:disabled) { background: var(--hover-overlay); }
	.btn.primary { background: var(--primary); color: var(--primary-foreground); }
	.btn.primary:hover:not(:disabled) { background: color-mix(in oklab, var(--primary) 88%, var(--foreground)); }
	.btn:disabled { opacity: 0.45; cursor: not-allowed; }
	.btn.primary:disabled { opacity: var(--action-disabled-opacity, 0.4); }
	.btn :global(.spin) { animation: spin 0.9s linear infinite; }

	/* The phone's sheets: one look (ui/phone-sheet.css). */
	.phone h2 { font-family: inherit; font-size: 28px; font-weight: 600; line-height: 34px; letter-spacing: -0.022em; }
	.phone .proj-list { max-height: 208px; margin: 0 0 4px; padding: 0; gap: 0; scrollbar-width: none; }
	.phone .proj-list::-webkit-scrollbar { display: none; }
	.phone .proj-row { min-height: 52px; padding: 0; border: 0; border-radius: 10px; background: none; color: var(--foreground); font-size: 17px; }
	.phone .proj-row > :global(.lucide-folder-closed) { display: none; }
	.phone .proj-name { font-weight: 400; }
	.phone .proj-row.selected .proj-name { font-weight: 600; }
	.phone .proj-row :global(.proj-check) { width: 18px; height: 18px; color: var(--foreground); }
	.phone :is(.proj-note, .group-count, .row-lbl, .row-val, .empty) { padding: 0; background: none; font-size: 15px; font-weight: 400; }
	.phone :is(.group-divider) { display: none; }
	.phone .checkout-row { padding: 8px 0; margin: 0; background: none; }
	.phone .gains li { height: auto; padding: 0; border: 0; font-size: 15px; }
	.phone .gains li :global(svg) { display: none; }
	.phone .gains li:not(:last-child)::after { content: ','; margin-left: -6px; }
	.phone .one-way { padding: 4px 0 16px; margin: 0; border: 0; background: none; }
	.phone .one-way > :global(svg) { display: none; }
	.phone .one-way strong { font-size: 17px; line-height: 24px; color: var(--warning); }
	.phone .one-way p { font-size: 15px; line-height: 21px; font-weight: 400; }
	.phone .one-way .access-note :global(svg) { display: none; }
	.phone :is(.blocked, .error) { font-size: 15px; }
	.phone .btn { min-height: 50px; justify-content: center; border-radius: 25px; font-size: 17px; font-weight: 600; }
	.phone .btn.primary { flex: 1; background: var(--action); color: var(--action-foreground); }

	@keyframes fade-in { from { opacity: 0; } }
	@keyframes sheet-in { from { opacity: 0; transform: translateY(10px) scale(0.98); } }
	@keyframes chip-in { from { opacity: 0; transform: translateY(4px); } }

	@media (prefers-reduced-motion: reduce) {
		.attach-scrim, .attach-sheet, .gains li { animation: none; }
		.proj-row, .btn { transition: none; }
	}
</style>
