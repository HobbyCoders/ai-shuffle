/**
 * Composer shell hooks — the seam between the shared composer and the mobile
 * app's collapse/prompt-dock behaviour.
 *
 * `ChatInput` and `ControlsDock` are shared by the desktop web UI and the
 * mobile app (`mobile/`). The mobile-only parts — the collapsed composer and
 * the controls sheet — live in `mobile/src/shell`
 * and are registered here by the mobile app at startup via
 * `registerComposerShell()`. The web build never registers anything, so the
 * defaults below are pure desktop behaviour: nothing collapses.
 * Its controls sheet comes from `phone/phone-layout.svelte.ts`,
 * loaded only when a window reaches phone width.
 *
 * Keeping the hooks in `$lib` (rather than importing mobile code into shared
 * components) is what keeps the rest of the mobile UI out of the web build.
 */
import type { Component } from 'svelte';
import type { PickerGroup } from '$lib/constants/model-picker';
import type { ContextWindowChoice } from '$lib/constants/model-context';
import type { PermissionRequestData } from '$lib/components/PermissionRequest.svelte';
import type { UserQuestionData, QuestionResponse } from '$lib/components/UserQuestion.svelte';

// ─── Collapse state ─────────────────────────────────────────────────────────

export interface MobileComposerCollapseState {
	compact: boolean;
	/** True on the mobile shell (`platform.isMobile`). `compact` is also true on desktop once a chat has messages. */
	mobileViewport: boolean;
	hasDraft: boolean;
	expanded: boolean;
	composerFocused: boolean;
	controlsOpen: boolean;
	commandAutocompleteOpen: boolean;
	fileAutocompleteOpen: boolean;
}

export interface MobileComposerReconcileState {
	compact: boolean;
	hasDraft: boolean;
	composerFocused: boolean;
	controlsOpen: boolean;
	commandAutocompleteOpen: boolean;
	fileAutocompleteOpen: boolean;
	/** Focus currently belongs to the island or a registered composer portal. */
	activeElementOwned: boolean;
	/** Last interaction belongs to the composer, even if a control lost focus. */
	interactionOwned?: boolean;
}

export type MobileComposerReconcileReason = 'deferred-focus' | 'successful-send';

export interface MobileComposerToolbarPointerState {
	collapsed: boolean;
	/** True from the expanding pointerdown until after the following click. */
	expandPointerActive: boolean;
	/** Collapse/inert is a mobile-shell concern; desktop must keep the dock clickable. */
	mobileViewport: boolean;
}

// ─── Controls sheet ─────────────────────────────────────────────────────────

export interface ComposerControlOption {
	value: string;
	label: string;
	description: string;
}

export interface ComposerModelOption extends ComposerControlOption {
	group: string;
	groupKey: string;
	groupSubtext: string | null;
}

/** The composer's lists, one per question (docs/specs/phone-chat-controls.md). */
export type ComposerSheetKind = 'model' | 'permissions' | 'usage' | 'tasks' | 'agent' | 'runner' | 'project';

/** What Tasks among the phone composer's tools needs to know. */
export interface ComposerTasksState {
	/** There are tasks or watches to list: Tasks is among the tools. */
	shown: boolean;
	/** Tasks running now (watches alone do not count). */
	running: number;
	/** The button's accessible name: "3 tasks running", "2 watches". */
	label: string;
}

/** The chat's speed, for the phone's effort word and the bolt on its effort bar (SpeedBolt). */
export interface ComposerSpeedState {
	fastEnabled: boolean;
	/** The chat's own Fast setting has not loaded yet (#418): show it loading and hold the bolt. */
	fastPending: boolean;
	/** The worker said the running turn keeps its speed until the next message. */
	fastWaitsForNextMessage: boolean;
	/** The route also carries OpenAI's Ultrafast: the bolt has three steps. */
	ultrafastSupported: boolean;
	/** The chat's Fast runs as Ultrafast. */
	ultrafastEnabled: boolean;
	/** How the model's Ultrafast is paid for (a ChatGPT plan or API pricing), for its cost line. */
	ultrafastBilling: 'plan' | 'api';
}

/** What the phone composer's status line and tools say about the chat's run. */
export interface ComposerSetupState {
	/** The model that runs, as the desktop control names it. */
	model: string;
	/** The model cannot be changed in this chat. */
	modelLocked?: boolean;
	/** Another model than the picked one runs, and why (a desktop's tooltip on the name). */
	modelWarn?: string;
	/** The effort it runs at, or empty for a model without levels. */
	effort?: string;
	/** The levels the effort bar offers; empty when the effort cannot be changed. */
	effortOptions?: ComposerControlOption[];
	effortValue?: string | null;
	/** The level the model runs at while none is picked. */
	effortDefault?: string | null;
	/** Null for a model without the Fast tier. */
	speed?: ComposerSpeedState | null;
	/** The permission mode, or null while the chat's own setting loads. */
	accessMode?: string | null;
	/** Every tool runs unasked. */
	bypass: boolean;
	/** The agent decides alone in this chat: the tool button carries the moon. */
	away: boolean;
	/** Away is on for every chat, so this chat's own switch cannot turn it off. */
	awayGlobal?: boolean;
	/** The chat's Away is being saved. */
	awayBusy?: boolean;
	/** Whether this chat can be compacted now (`turn`: not while a turn runs), or null where it never can. */
	compact?: 'ready' | 'turn' | 'compacting' | null;
	/** Said while the model's levels are not known: the pinned level, or that there is none to show. */
	effortNote?: string;
}

/** How full this chat's context is, and the plan it runs on when that is nearly used up. */
export interface ComposerUsageState {
	/** There is a reading. Without one the line shows no number. */
	read: boolean;
	percent: number;
	/** More is in context than the model's window holds. */
	over: boolean;
	/** Tokens used, formatted, when the model's window is unknown and no percentage exists. */
	used: string | null;
	severity: 'neutral' | 'warning' | 'danger';
	plan: ComposerPlanLow | null;
	/** What is left of the account that pays for the chat ("Plan 72% left"), low or not; null when unknown. */
	left: string | null;
}

/** A plan limit or balance that is nearly gone: "Plan 8% left". `over`: nothing is left. */
export interface ComposerPlanLow {
	text: string;
	over: boolean;
}

/** Props `ControlsDock` hands the mobile controls sheet. */
export interface ComposerSheetProps {
	open: boolean;
	/** A desktop window: it floats next to what opened it instead of rising from the bottom. */
	floating?: boolean;
	/** The sheet the composer's line, tools or settings asked for. */
	sheet?: ComposerSheetKind | null;
	/** The task list gained or lost its rows, or the running count changed. */
	onTasksChange?: (state: ComposerTasksState) => void;
	/** The chat's context reading or its plan changed. */
	onUsageChange?: (state: ComposerUsageState) => void;
	onClose: () => void;
	/** A setting's own menu opened on one of the sheet's pages: open the sheet there. */
	onOpenSheet?: (kind: ComposerSheetKind) => void;
	panelId?: string;
	inertToolbar?: boolean;
	modelOptions: ComposerModelOption[];
	modelGroups?: PickerGroup[];
	modelValue: string;
	modelLabel: string;
	modelLocked?: boolean;
	modelNotice?: string;
	onModelSelect: (value: string) => void;
	contextChoice: ContextWindowChoice;
	onContextChoiceSelect: (choice: ContextWindowChoice) => void;
	/** The Standard cap in effect; with the setter, Standard is adjustable. */
	contextStandardTokens?: number | null;
	onContextStandardChange?: (tokens: number) => void | Promise<void>;
	showCodeControls?: boolean;
	permissionOptions: ComposerControlOption[];
	permissionValue: string | null;
	/** The chat's own tool access has not loaded yet (#418): show it loading, never as Ask. */
	permissionPending?: boolean;
	/** The session write is pending; keep the saved choice visible until it succeeds. */
	permissionUpdating?: boolean;
	onPermissionSelect: (value: string) => void;
	/** The usage details opened or closed (the dock polls provider limits while open). */
	onUsageOpenChange?: (open: boolean) => void;
}

/**
 * The composer's Terminal toggle (#1945). Present only when the worker
 * answered the terminal probe for this viewer; `disabledReason` explains a
 * worker that can't run one here (the panel shows the same reason).
 */
export interface TerminalToggle {
	open: boolean;
	disabledReason: string | null;
	toggle: () => void;
	preload: () => void;
}

// ─── Prompt dock ────────────────────────────────────────────────────────────

export interface PermissionAnswer {
	request_id: string;
	decision: 'allow' | 'deny';
	remember?: 'none' | 'session' | 'profile';
	pattern?: string;
	/** A watch confirmation's whole scope, which the prompt showed (permission-summary shownScope). */
	shown_scope?: string;
}

/**
 * Props ChatView hands a shell's prompt dock: everything waiting on the owner
 * in the open chat, answered above the composer instead of in a modal.
 */
export interface PromptDockProps {
	sessionId: string | null;
	/** Permission prompts the GUI answers (voice-relayed ones are already removed). */
	permissions: PermissionRequestData[];
	questions: UserQuestionData[];
	working?: boolean;
	connected?: boolean;
	/** `false` when the answer could not be sent: the request is still waiting. */
	onPermission: (detail: PermissionAnswer) => boolean | void;
	onQuestion: (detail: QuestionResponse) => void;
}

// ─── Registry ───────────────────────────────────────────────────────────────

export interface ComposerShellHooks {
	/** Whether the composer should render collapsed (mobile shell only). */
	shouldCollapse: (state: MobileComposerCollapseState) => boolean;
	/** Resolve the expansion latch after focus/pointer ownership settles. */
	reconcileExpanded: (
		currentExpanded: boolean,
		state: MobileComposerReconcileState,
		reason?: MobileComposerReconcileReason
	) => boolean;
	/** Whether toolbar hits are blocked while the collapsed dock reflows. */
	shouldBlockToolbarPointer: (state: MobileComposerToolbarPointerState) => boolean;
	/** The controls sheet component, or `null` when this build has none. */
	ControlsSheet: Component<ComposerSheetProps> | null;
	/**
	 * Docks permission prompts, Vault requests and agent questions
	 * above the composer, replacing the permission modal and the question tray.
	 * `null` (desktop) keeps those.
	 */
	PromptDock: Component<PromptDockProps> | null;
}

const DESKTOP_HOOKS: ComposerShellHooks = {
	shouldCollapse: () => false,
	reconcileExpanded: (currentExpanded) => currentExpanded,
	shouldBlockToolbarPointer: () => false,
	ControlsSheet: null,
	PromptDock: null
};

let hooks: ComposerShellHooks = DESKTOP_HOOKS;

/** The hooks in effect for this build. */
export function composerShell(): ComposerShellHooks {
	return hooks;
}

/** Mobile app startup: install the mobile composer behaviour. */
export function registerComposerShell(next: Partial<ComposerShellHooks>): void {
	hooks = { ...DESKTOP_HOOKS, ...next };
}
