/**
 * Composer shell hooks — the seam between the shared composer and the mobile
 * app's collapse/gesture/prompt-dock behaviour.
 *
 * `ChatInput` and `ControlsDock` are shared by the desktop web UI and the
 * mobile app (`mobile/`). The mobile-only parts — the collapsed composer, the
 * swipe-to-open gesture and the controls sheet — live in `mobile/src/shell`
 * and are registered here by the mobile app at startup via
 * `registerComposerShell()`. The web build never registers anything, so the
 * defaults below are pure desktop behaviour: nothing collapses and no gesture
 * is attached. Its controls sheet comes from `phone/phone-layout.svelte.ts`,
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

// ─── Gesture ────────────────────────────────────────────────────────────────

export interface ComposerOpenOptions {
	enabled: () => boolean;
	allowEditor: () => boolean;
	/** Whether the controls sheet is open right now; the gesture toggles it. */
	open: () => boolean;
	/** Which way a swipe opens the sheet for the visible layout; closing is the reverse. */
	openDirection: () => 'up' | 'down';
	onOpenChange: (open: boolean) => void;
}

export interface ComposerGestureHandle {
	cancel: () => void;
	destroy: () => void;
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

/** A Setup row in the phone's Chat controls that the composer's context line names. */
export type ComposerSetupRow = 'agent' | 'project' | 'branch' | 'worker';

/** The phone's sheets, one per question (docs/specs/phone-chat-controls.md). */
export type ComposerSheetKind = 'model' | 'permissions' | 'usage' | 'setup' | 'tasks';

/** What the Tasks button on the phone's context line needs to know. */
export interface ComposerTasksState {
	/** There are tasks or watches to list: the button shows. */
	shown: boolean;
	/** Tasks running now (watches alone do not count). */
	running: number;
	/** The button's accessible name: "3 tasks running", "2 watches". */
	label: string;
}

/** Props `ControlsDock` hands the mobile controls sheet. */
export interface ComposerSheetProps {
	open: boolean;
	/**
	 * The sheet the composer's context line asked for ("Setup", the task list).
	 * Null when the quick bar opened one of its own.
	 */
	sheet?: ComposerSheetKind | null;
	/**
	 * Opened from one name on the composer's context line: Setup goes
	 * straight to that row's selector instead of its list. Null otherwise.
	 */
	setupRow?: ComposerSetupRow | null;
	/** The task list gained or lost its rows, or the running count changed. */
	onTasksChange?: (state: ComposerTasksState) => void;
	/** A new chat, before its first message: Setup is the `New session` region. */
	newChat?: boolean;
	onClose: () => void;
	/** Ask the dock to open (true) or close (false) the controls; the dock owns the state. */
	onOpenChange?: (open: boolean) => void;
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
	effortOptions: ComposerControlOption[];
	effortExplanation?: string;
	effortKnown?: boolean;
	/** The level the model runs at when no pick is pinned ("Auto"). */
	effortDefaultValue?: string | null;
	effortValue: string | null;
	/** A level pins it; `null` returns to Auto (the model's default). */
	onEffortSelect: (value: string | null) => void;
	fastSupported?: boolean;
	fastEnabled?: boolean;
	/** The chat's own Fast setting has not loaded yet (#418): show it loading and hold the toggle. */
	fastPending?: boolean;
	/** The worker said the running turn keeps its speed until the next message. */
	fastWaitsForNextMessage?: boolean;
	onToggleFast?: () => void;
	/** The route also carries OpenAI's Ultrafast: Fast becomes a three-way speed pick. */
	ultrafastSupported?: boolean;
	/** The chat's Fast runs as Ultrafast. */
	ultrafastEnabled?: boolean;
	/** How the model's Ultrafast is paid for (a ChatGPT plan or API pricing), for its cost line. */
	ultrafastBilling?: 'plan' | 'api';
	onSelectSpeed?: (speed: 'standard' | 'fast' | 'ultrafast') => void;
	showCodeControls?: boolean;
	/** Agent, workspace, branch and runner selectors. */
	showSetup?: boolean;
	/** Effort and fast mode. */
	showEffort?: boolean;
	permissionOptions: ComposerControlOption[];
	permissionValue: string | null;
	/** The chat's own tool access has not loaded yet (#418): show it loading, never as Ask. */
	permissionPending?: boolean;
	/** The session write is pending; keep the saved choice visible until it succeeds. */
	permissionUpdating?: boolean;
	onPermissionSelect: (value: string) => void;
	/** Away mode for this chat: the agent takes recommended defaults instead of asking. */
	awayEnabled?: boolean;
	/** False until the chat has started (Away is stored per session). */
	awayAvailable?: boolean;
	awayBusy?: boolean;
	/** Away for all chats is on: this chat's own setting is held and shown as on. */
	awayGlobal?: boolean;
	onToggleAway?: () => void;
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
	onPermission: (detail: PermissionAnswer) => void;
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
	/** Attach the swipe-up-to-open gesture; returns a handle or nothing (desktop). */
	attachComposerOpen: (composer: HTMLElement, options: ComposerOpenOptions) => ComposerGestureHandle | undefined;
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
	attachComposerOpen: () => undefined,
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
