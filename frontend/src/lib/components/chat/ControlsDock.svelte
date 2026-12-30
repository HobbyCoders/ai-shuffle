<script lang="ts">
	/**
	 * ControlsDock — what runs this chat, for the composer's status line, tools
	 * and tiles (ComposerLine, ComposerPanel): the model, effort and speed, the
	 * permission mode, Away, Compact and the usage. It works them out,
	 * sets them, and owns which list is open. It draws nothing but that list
	 * (MobileComposerControlsSheet): a sheet on a phone, a floating panel next to
	 * what opened it on a desktop.
	 *
	 * Permission shows in every session (#371 step 4): Ask, Auto, Bypass and Away
	 * everywhere; Accept Edits only once a project is picked, since a session
	 * without one has no file edit to approve (session-scope.ts holds that rule).
	 *
	 * Computer use is a GLOBAL toggle (Settings > Security), not a composer
	 * control: the dock neither shows a toggle nor polls status. Halting it for a
	 * session is the Stop button's job.
	 */
	import { onDestroy, untrack } from 'svelte';
	import { activeSession, ultrafastRefusedHere } from '$lib/stores/active-session';
	import { ownerAgent } from '$lib/stores/agent.svelte';
	import { fastChangeWaits } from '$lib/utils/fast-outcome';
	import { standardContextCap } from '$lib/stores/session/context-window';
	import { contextCapRevision } from '$lib/stores/composer-preferences';
	import { notify } from '$lib/stores/notifications';
	import { getVoiceSessionConfig, loadVoiceSettings, usesDelegation, voiceModelLabel, type VoiceOptions } from '$lib/api/voice';
	import { watchResources } from '$lib/services/watch-resources';
	import { buildModelPickerCatalog } from '$lib/constants/model-picker';
	import { resolveEffortModel, resolveModelEffort, reconcileModelEffort, effortLevelLabel, UNKNOWN_EFFORT } from '$lib/constants/model-effort';
	import { phoneLayout } from './phone/phone-layout.svelte';
	import MobileComposerControlsSheet from './phone/MobileComposerControlsSheet.svelte';
	import { composerShell, type ComposerSetupState, type ComposerSheetKind, type ComposerTasksState, type ComposerUsageState } from './composer-shell';
	import {
		getModelLabel,
		getDefaultModel,
		getClaudeAuth,
		decodeProviderModel,
		supportsAutoPermission,
		isFastModeCapable,
		isUltrafastCapable,
		isRegistryHydrated,
		isReroute
	} from '$lib/constants/models';
	import type { ComposerSpeed } from './speed-tier';
	import { rerouteTooltip } from '$lib/utils/guardrail';
	import { getUsageLimits } from '$lib/api/client';
	import { compactSession } from '$lib/api/limit-resume';
	import {
		rateLimit,
		resolveBucket,
		resolveBucketKey,
		isBucketStale,
		BUCKET_STALE_MS
	} from '$lib/stores/rate-limit';
	import { usageTargetInstance } from '$lib/stores/usage-target';
	import { awayMode } from '$lib/stores/away-mode.svelte';
	import { profiles, sessions } from '$lib/stores/app-data.svelte';
	import { FIXED_AGENT_NOTE, fixedAgentChats, subagentChats } from '$lib/stores/subagent-chats';
	import { accessModes, effectiveAccessMode } from './session-scope';

	interface Props {
		/** Which list opened, or null: the openers' expanded state, and the phone's editor stays expanded meanwhile. */
		onSheetOpenChange?: (kind: ComposerSheetKind | null) => void;
		/** The task list gained or lost its rows, or the running count changed. */
		onTasksChange?: (state: ComposerTasksState) => void;
		/** The model, effort, permission or Away state changed: the status line and tools say them. */
		onSetupChange?: (state: ComposerSetupState) => void;
		/** The reading of this chat's context, or of a plan nearly used up, changed. */
		onUsageChange?: (state: ComposerUsageState) => void;
		/** Collapsed / expanding-tap: the sheet cannot receive the expand click. */
		inertToolbar?: boolean;
		/** The list's DOM id, so its openers can name it in `aria-controls`. */
		panelId?: string;
	}

	let { panelId, onSheetOpenChange, onTasksChange, onSetupChange, onUsageChange, inertToolbar = false }: Props = $props();

	let mobileSheetOpen = $state(false);
	/** The question the line or the tools asked for. */
	let mobileSheetKind = $state<ComposerSheetKind | null>(null);
	const ownPanelId = $props.id();
	const mobilePanelId = $derived(panelId ?? ownPanelId);
	/** What shows the lists: the phone app registers its own at startup. */
	const ControlsSheet = $derived(composerShell().ControlsSheet ?? MobileComposerControlsSheet);
	/** Next to what opened it on a desktop, a sheet from the bottom on a phone. */
	const floating = $derived(!phoneLayout.active);
	// Crossing phone width swaps the frame: what was open closes.
	let wasFloating: boolean | null = null;
	$effect(() => {
		const now = floating;
		untrack(() => { if (wasFloating !== null && wasFloating !== now && mobileSheetOpen) setMobileSheet(null); });
		wasFloating = now;
	});
	/** Open the list for one question, or close it (null). */
	export function setMobileSheet(kind: ComposerSheetKind | null) {
		if (kind) mobileSheetKind = kind;
		mobileSheetOpen = !!kind;
		onSheetOpenChange?.(kind);
	}

	// Model / effort / permission are the SESSION's run binding, not an override
	// of the agent's: an agent is the configuration (prompt, tools, memory) and
	// carries no model. The user picks the binding when the chat is created —
	// seeded from whatever they picked last — and may change it mid-session;
	// every send carries it, and the backend stores it on the session row.
	const effortValue = $derived($activeSession.effortLevelOverride);
	// The Standard cap shown in the model picker: the chat's pin, else the
	// owner's per-model default (synced preferences bump the revision).
	const contextStandardTokens = $derived.by(() => {
		void $contextCapRevision;
		return standardContextCap($activeSession);
	});
	const autoPermission = $derived(supportsAutoPermission($activeSession.modelOverride || $activeSession.liveRequestedModel || $activeSession.liveModel || getDefaultModel()));
	// A session with a project ('code'; historical voice shares it) offers
	// Accept Edits too. The selected value reads as Ask when the menu does not
	// offer it, which is what the backend runs it as.
	const hasProject = $derived($activeSession.mode !== 'chat');
	const accessContext = $derived({ hasProject, autoSupported: autoPermission });
	// An opened chat whose own access / Fast have not arrived yet (a hidden Task
	// worker or a deep link, #418) shows them loading — never a made-up Ask or
	// Fast off — and a send leaves them out until they do.
	const permissionPending = $derived(!!$activeSession.sessionId && !!$activeSession.bindingUnhydrated?.permission);
	const fastPending = $derived(!!$activeSession.sessionId && !!$activeSession.bindingUnhydrated?.fast);
	// Display the direct-request default without writing a grant to the shared chat.
	const agentDefault = $derived(ownerAgent.isConversation($activeSession.sessionId) && $activeSession.permissionModeOverride == null);
	// A chat that saved no mode runs in its agent's own: shown, never picked. A
	// subagent's chat keeps to what it was given, so without one it is on Ask.
	const agentMode = $derived($subagentChats.has($activeSession.sessionId ?? '') ? null
		: $profiles.find((p) => p.id === $activeSession.profile)?.config?.permission_mode);
	const permissionValue = $derived(permissionPending ? null : agentDefault ? 'bypassPermissions'
		: effectiveAccessMode($activeSession.permissionModeOverride ?? agentMode, accessContext));

	// ── Model override ──────────────────────────────────────────────
	// Live model-switch options — the FULL provider-grouped library (PA13), built
	// by the shared catalog helper so the dock, the mobile sheet and the
	// profile/agent editor can never disagree about naming or grouping. Provider
	// entries are encoded as `prov:<providerId>:<modelId>` so the backend can
	// rebind the turn's provider from the pick alone — cross-provider switching
	// is a first-class mid-session action (the backend evicts and reconnects
	// when the resolved provider changes).
	const modelCatalog = $derived(buildModelPickerCatalog({ familyBlurbs: true }));
	const modelOptions = $derived(modelCatalog.options);
	// The session's model. A chat always has one: the pick is seeded from the
	// last-used model on a new chat and restored from the session's own row
	// when an existing one is opened, so the registry default is only ever the
	// first-run floor.
	const modelValue = $derived($activeSession.modelOverride ?? getDefaultModel());
	let voiceEngine = $state<string | null>(null);
	let voiceOptions = $state<VoiceOptions | undefined>(undefined);
	let voiceRevision = $state(0);
	watchResources(['settings'], () => { voiceRevision++; });
	const voiceLane = $derived($activeSession.mode === 'voice');
	// Depend on the binding, not the whole store: transcript/usage updates
	// must not clear and reload the voice engine (or close the model picker).
	const voiceSessionId = $derived($activeSession.sessionId);
	let configSessionId: string | null | undefined;
	const voiceModelLocked = $derived(voiceLane && (!voiceEngine || !usesDelegation(voiceEngine, voiceOptions)));
	const agentFixed = $derived($fixedAgentChats.has($activeSession.sessionId ?? ''));
	const modelLocked = $derived(voiceModelLocked || agentFixed);
	$effect(() => {
		const id = voiceSessionId;
		const voice = voiceLane;
		void voiceRevision;
		let stale = false;
		// Retain the resolved binding during a settings refresh, but never
		// carry it into another session or out of the voice lane.
		if (!voice || id !== configSessionId) {
			voiceEngine = null;
			voiceOptions = undefined;
		}
		configSessionId = id;
		if (voice) {
			const request = id ? getVoiceSessionConfig(id) : loadVoiceSettings().then(s => ({model:s.voice_model,options:s.voice_options}));
			void request.then(config => {
				if (stale) return;
				voiceEngine = config.model; voiceOptions = config.options;

			}).catch(() => {});
		}
		return () => { stale = true; };
	});

	// ── Fast service tier ───────────────────────────────────────────
	// Offered only on models that carry the tier (Claude Opus, GPT-5 and GPT-6 on
	// an OpenAI/Codex provider row). It rides the effort popover because both
	// are knobs on how hard — and how fast — the turn runs.
	const fastMode = $derived($activeSession.fastMode);
	const fastSupported = $derived(isFastModeCapable(modelValue));
	// The worker's answer, not a guess from the model name: this chat's running
	// turn keeps its speed and the Fast setting waits for the next message.
	const fastWaitsForNextMessage = $derived(fastChangeWaits($activeSession));

	// Each model remembers its own pick (composerPreferences.fastForModel), which
	// a model switch restores. Switching to a model without the tier must not
	// leave a stale flag on the session — the toggle would be invisible while
	// every send still asked for it — and must not forget the owner's pick.
	$effect(() => {
		if (fastMode && !fastSupported) activeSession.setFastMode(false, false);
	});

	// OpenAI's Ultrafast refines Fast on routes that carry it (the registry's
	// per-model flag: a ChatGPT plan whose catalog lists it, or a documented
	// API model). Elsewhere the plain Fast toggle stays as it is.
	const ultrafastMode = $derived(!!$activeSession.ultrafastMode);
	// While the worker that ran an Ultrafast pick as Fast (it predates the tier)
	// still runs the chat, offer Fast on/off: a cycle would ask it for Ultrafast
	// forever and never come round to Standard. A handoff lifts it.
	const ultrafastSupported = $derived(fastSupported && isUltrafastCapable(modelValue) && !ultrafastRefusedHere($activeSession));
	// The same reset for the dearer tier: a model without it runs the chat on
	// Fast (Standard where Fast is gone too, which the effect above handles).
	// Not before the registry has answered, which would drop every pick on load.
	$effect(() => {
		if (ultrafastMode && fastMode && fastSupported && !fastPending && isRegistryHydrated() && !ultrafastSupported) {
			activeSession.setSpeed('fast', false);
		}
	});
	/** The bolt on the effort bar. */
	export function toggleFast() {
		if (!fastPending) activeSession.setFastMode(!fastMode);
	}
	/** Settles once the chat has answered, so the bolt can step from the newest pick. */
	export function setSpeed(speed: ComposerSpeed) {
		return fastPending ? undefined : activeSession.setSpeed(speed);
	}

	// Live reroute detection: the backend `model_info` note tells us which model
	// the MAIN lane is ACTUALLY running, and (newer backends) whether that is a
	// reroute (`rerouted`, with `reroute_reason`). The backend's verdict wins
	// whenever it is present, for every provider; without it the old FAMILY
	// comparison applies (exact-ID comparison false-flags dated snapshot ids),
	// and a provider session is never flagged on that heuristic (R1). Unknown
	// models never flag; a note missing either model never flags.
	const liveModel = $derived($activeSession.liveModel);
	const liveRequestedModel = $derived($activeSession.liveRequestedModel);
	// Compare actual vs what was REQUESTED for that same turn (both from the
	// model_info note) — never the live selection, which the user may have
	// changed since.
	const rerouted = $derived(
		isReroute(liveModel, liveRequestedModel, $activeSession.liveProvider, $activeSession.liveRerouted)
	);
	const hasModelRoute = $derived(Boolean($activeSession.sessionId || getClaudeAuth().auth_kind || decodeProviderModel(modelValue)));
	const selectedModelLabel = $derived(hasModelRoute ? getModelLabel(modelValue) : 'Select model');
	const actualModelLabel = $derived(getModelLabel(liveModel));
	const requestedModelLabel = $derived(getModelLabel(liveRequestedModel));
	// When rerouted the model text shows the ACTUAL model (what's really
	// running); otherwise it shows the selection.
	const modelButtonLabel = $derived(voiceModelLocked ? (voiceEngine ? voiceModelLabel(voiceEngine) : 'Voice model…') : voiceLane ? selectedModelLabel : rerouted ? actualModelLabel : selectedModelLabel);
	const modelWarnTitle = $derived(
		rerouted
			? rerouteTooltip(actualModelLabel, requestedModelLabel, $activeSession.liveRerouteReason)
			: undefined
	);
	const modelNotice = $derived(
		rerouted
			? `${$activeSession.liveRerouteReason === 'refusal_fallback' ? 'Safety check: running' : 'Running'} ${actualModelLabel} instead of ${requestedModelLabel}`
			: undefined
	);

	// Normal requests dedupe, but opening during a mount request must still force
	// a refresh. Follow-up requests only read the progressively persisted rows.
	let usageFetchInFlight: Promise<boolean> | null = null;
	// `reuse` false: an answer from before now, on its way or seconds old, will not do.
	async function refreshUsageLimits(force = false, reuse = true): Promise<boolean> {
		if (usageFetchInFlight) {
			if (!force && reuse) return usageFetchInFlight;
			await usageFetchInFlight;
		}
		const request = getUsageLimits(force, reuse)
			.then((snap) => {
				rateLimit.applySnapshot(snap);
				return snap.provider_refreshing === true;
			})
			.catch(() => {
				handledTarget = undefined;
				return false;
			});
		usageFetchInFlight = request;
		try { return await request; }
		finally { if (usageFetchInFlight === request) usageFetchInFlight = null; }
	}

	let usagePollGeneration = 0;
	let usagePollTimer: ReturnType<typeof setTimeout> | undefined;
	function stopUsagePolling() {
		usagePollGeneration++;
		clearTimeout(usagePollTimer);
	}
	let usageOpen = false;
	function onUsageOpenChange(open: boolean) {
		usageOpen = open;
		stopUsagePolling();
		if (!open) return;
		const generation = usagePollGeneration;
		const deadline = Date.now() + 120_000;
		async function poll(force: boolean) {
			if (force && usageFetchInFlight) await usageFetchInFlight;
			if (generation !== usagePollGeneration || Date.now() >= deadline) return;
			const refreshing = await refreshUsageLimits(force);
			if (generation !== usagePollGeneration || !refreshing || Date.now() >= deadline) return;
			usagePollTimer = setTimeout(() => {
				if (generation === usagePollGeneration && Date.now() < deadline) void poll(false);
			}, 1_000);
		}
		void poll(true);
	}
	onDestroy(stopUsagePolling);

	// The list can be replaced (a shell registering its own). One that goes while
	// open cannot say that it closed.
	$effect(() => {
		void ControlsSheet;
		return () => { if (usageOpen) onUsageOpenChange(false); };
	});

	// Provider quotas (Codex headers, for example) are captured from the
	// session's own responses and persisted, not broadcast. Re-read the cached
	// rows when a turn ends with the panel open so it does not keep showing the
	// reading from before the turn, and with it closed too: the status line warns
	// about the plan. A plain read: no provider request.
	const namesProvider = $derived(!!($activeSession.liveProvider || decodeProviderModel(modelValue)));
	let usageTurnStreaming = false;
	$effect(() => {
		const streaming = $activeSession.isStreaming === true;
		if (usageTurnStreaming && !streaming && (usageOpen || namesProvider)) void refreshUsageLimits(false, !namesProvider);
		usageTurnStreaming = streaming;
	});

	// Populate the ring on load AND keep it right when the viewed/composed session
	// moves to a DIFFERENT install (e.g. opening an offloaded session), whose usage
	// bucket may be missing or stale — the snapshot broadcast can lag switching by
	// up to the poll interval. The FIRST run always fetches (initial populate,
	// before the first `usage_snapshot` WS event); later target changes only
	// refetch when that install's bucket is missing/unavailable/stale, so a plain
	// session switch on a fresh bucket does not refetch. Reading `rateLimit.current`
	// (a plain getter, not $state) deliberately does NOT make this effect depend on
	// the store, so it fires only on target changes. `undefined` = not yet handled
	// (distinct from a real `null`/self target).
	let handledTarget: string | null | undefined = undefined;
	$effect(() => {
		const target = $usageTargetInstance;
		if (target === handledTarget) return;
		const firstRun = handledTarget === undefined;
		handledTarget = target;
		const state = rateLimit.current;
		const key = resolveBucketKey(state, target);
		// The merged reading when other installs share this one's Claude account.
		const bucket = resolveBucket(state, target);
		const now = Date.now();
		const isStale =
			(key != null && (state.staleByInstance[key] ?? false)) ||
			(bucket != null && isBucketStale(bucket, now));
		// Provider buckets are provider-scoped, not install-scoped, so the Claude
		// staleness check above never covers them: without this, a provider's
		// credits/windows could sit stale for the whole session (the poller's
		// snapshot is not broadcast over WS — only the REST GET refreshes them).
		const providerStale = Object.values(state.providerBuckets ?? {}).some(
			(pb) => pb.fetchedAt != null && now - pb.fetchedAt > BUCKET_STALE_MS
		);
		if (firstRun || !bucket || !bucket.available || isStale || providerStale) {
			refreshUsageLimits();
		}
	});

	let permissionUpdating = $state(false);
	async function selectPermission(mode: string) {
		if (permissionUpdating) return;
		permissionUpdating = true;
		try {
			// Clicking the checked direct-request default must not grant Bypass to background turns.
			if (!agentDefault || mode !== permissionValue) await activeSession.setPermissionModeOverride(mode);
		} catch (error) {
			notify(error instanceof Error ? error.message : 'Could not change permissions', {
				severity: 'error', title: 'Permission change failed'
			});
		} finally {
			permissionUpdating = false;
		}
	}

	// Away mode: the agent takes recommended defaults instead of asking and
	// reports them at the end; approvals are deferred, never granted.
	const awaySessionId = $derived($activeSession.sessionId);
	// What the chat's agent obeys. The toggle below still flips only its own flag.
	const away = $derived(awayMode.isEffectivelyAway(awaySessionId) || (!awaySessionId && !!$activeSession.newChatAway));
	const awayGlobal = $derived(awayMode.globalAway);
	const awayChatFlag = $derived(awayMode.isChatAway(awaySessionId));
	$effect(() => {
		void awayMode.load(awaySessionId);
	});
	// The session row reloads when the flag changes on this worker or arrives
	// from the worker that owns the session, so another device's toggle shows here.
	const awayRowValue = $derived($sessions.find((s) => s.id === awaySessionId)?.away_mode);
	$effect(() => {
		awayMode.observe(awaySessionId, awayRowValue);
	});
	export async function toggleAway() {
		if (awayGlobal) return;
		// The phone's New chat page picks it for the chat its draft becomes.
		if (!awaySessionId) {
			activeSession.setNewChatAway(!$activeSession.newChatAway);
			return;
		}
		if (awayMode.busy[awaySessionId]) return;
		try {
			const result = await awayMode.set(awaySessionId, !awayChatFlag);
			if (result.released_questions) {
				notify(`Answered ${result.released_questions} waiting question${result.released_questions === 1 ? '' : 's'} with recommended defaults`, { severity: 'info' });
			}
		} catch (error) {
			notify(error instanceof Error ? error.message : 'Could not change Away mode', {
				severity: 'error', title: 'Away mode'
			});
		}
	}

	const permissionModes = $derived(accessModes(accessContext));

	// Compact now. The worker refuses it while a turn runs, and says in the chat
	// what it did, also when there was nothing left to compact.
	let compactSending = $state<string | null>(null);
	const compactState = $derived.by(() => {
		const id = $activeSession.sessionId;
		if (!id || voiceLane) return null;
		if (compactSending === id || $activeSession.liveCompaction?.phase === 'running') return 'compacting' as const;
		return $activeSession.isStreaming ? 'turn' as const : 'ready' as const;
	});
	export async function compactNow() {
		const id = $activeSession.sessionId;
		if (!id || compactState !== 'ready') return;
		compactSending = id;
		try {
			await compactSession(id);
		} catch (error) {
			notify(error instanceof Error ? error.message : 'Could not compact this chat', {
				severity: 'error', title: 'Compact'
			});
		} finally {
			if (compactSending === id) compactSending = null;
		}
	}

	const effortModel = $derived(voiceLane ? modelValue : resolveEffortModel(
		$activeSession.modelOverride, liveModel, liveRequestedModel, $activeSession.liveProvider,
		$activeSession.liveRerouted
	));
	const effortCapability = $derived(resolveModelEffort(effortModel));
	const effortLevels = $derived(effortCapability.options);
	$effect(() => {
		const reconciled = reconcileModelEffort(effortValue, effortCapability);
		if (reconciled !== effortValue) activeSession.setEffortLevelOverride(reconciled, false);
	});

	// Effort shows the level that runs, picked or the model's own; access always names the effective mode (it defaults to
	// 'default' → Ask, never blank).
	// Effort only shows when there is something real to say: never "Unknown".
	const showEffort = $derived(effortCapability.known ? effortLevels.length > 0 : !!effortValue);
	const effortLabel = $derived(
		!effortCapability.known ? (effortValue ?? 'Unknown') : !effortLevels.length ? 'Not adjustable'
			: effortLevelLabel(effortLevels, effortValue, effortCapability.defaultValue)
	);
	// The status line and the tools read these out (ComposerLine).
	$effect(() => {
		onSetupChange?.({
			model: modelButtonLabel,
			modelLocked,
			modelWarn: rerouted && !voiceLane ? modelWarnTitle : undefined,
			effort: hasModelRoute && showEffort ? effortLabel : '',
			effortOptions: effortCapability.known ? effortLevels : [],
			effortValue,
			effortDefault: effortCapability.defaultValue,
			// Whatever the model is called here: a send carries the speed even when only another worker can run the model.
			speed: fastSupported ? {
				fastEnabled: fastMode, fastPending, fastWaitsForNextMessage,
				ultrafastSupported, ultrafastEnabled: ultrafastMode
			} : null,
			accessMode: permissionValue,
			bypass: permissionValue === 'bypassPermissions',
			away,
			awayGlobal,
			awayBusy: !!(awaySessionId && awayMode.busy[awaySessionId]),
			compact: compactState,
			effortNote: effortCapability.known || modelLocked ? '' : effortValue ? `Effort: ${effortValue}` : UNKNOWN_EFFORT
		});
	});
	/** The effort bar, on the status line or a new chat's panel. */
	export function setEffort(value: string) {
		return activeSession.setEffortLevelOverride(value);
	}
</script>

{#if ControlsSheet}
<ControlsSheet
	{floating}
	open={mobileSheetOpen}
	sheet={mobileSheetKind}
	{onTasksChange}
	{onUsageChange}
	panelId={mobilePanelId}
	{inertToolbar}
	onClose={() => setMobileSheet(null)}
	onOpenSheet={setMobileSheet}
	{modelOptions}
	modelGroups={modelCatalog.groups}
	{modelValue}
	modelLabel={modelButtonLabel}
	{modelLocked}
	modelLockedNote={agentFixed ? FIXED_AGENT_NOTE : undefined}
	modelNotice={modelNotice}
	onModelSelect={(value) => activeSession.setModelOverride(value)}
	contextChoice={$activeSession.contextWindowChoice}
	onContextChoiceSelect={(choice) => activeSession.setContextWindowChoice(choice)}
	contextStandardTokens={contextStandardTokens}
	onContextStandardChange={(tokens) => activeSession.setContextStandardCap(tokens)}
	permissionOptions={permissionModes}
	permissionValue={permissionValue}
	{permissionPending}
	{permissionUpdating}
	onPermissionSelect={selectPermission}
	showCodeControls
	onUsageOpenChange={onUsageOpenChange}
/>
{/if}
