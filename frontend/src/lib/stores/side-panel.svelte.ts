/** One active right-side tool per session (or project before a session opens). */
export type SidePanelView = 'changes' | 'browser' | 'terminal' | 'artifact' | 'computer' | 'tasks';
/** What the panel's frame calls each view. */
export const sidePanelNames: Record<SidePanelView, string> = { changes: 'Changes', browser: 'Browser', terminal: 'Terminal', artifact: 'Page', computer: 'Computer', tasks: 'Tasks' };
type PanelState = { active: SidePanelView | null; expanded: boolean; dismissed: boolean };
const empty: PanelState = { active: null, expanded: false, dismissed: false };
let panels = $state<Record<string, PanelState>>({});
export const sessionPanelKey = (id: string) => `session:${id}`;

/** Full width or beside the chat, as the owner last chose: every panel that opens takes it. Kept on this device, like its screen. */
const EXPANDED_KEY = 'ai-shuffle-side-panel-expanded';
function lastExpanded(): boolean {
	try { return localStorage.getItem(EXPANDED_KEY) === '1'; } catch { return false; }
}

export const sidePanel = {
	forScope(key: string | null): PanelState { return (key && panels[key]) || empty; },
	open(key: string | null, active: SidePanelView) {
		if (!key) return;
		const current = this.forScope(key);
		panels[key] = { active, expanded: current.active ? current.expanded : lastExpanded(), dismissed: true };
	},
	close(key: string | null, expected?: SidePanelView) {
		if (!key || (expected && this.forScope(key).active !== expected)) return;
		panels[key] = { active: null, expanded: false, dismissed: true };
	},
	/** `remember`: the owner chose it, so the next panel opens this way too. */
	setExpanded(key: string | null, expanded: boolean, remember = true) {
		if (!key) return;
		panels[key] = { ...this.forScope(key), expanded };
		if (remember) try { localStorage.setItem(EXPANDED_KEY, expanded ? '1' : '0'); } catch { /* storage unavailable */ }
	},
	/** The agent uses its browser: it opens at the size the owner last chose, like any panel (owner, 2026-12-27). */
	autoOpenBrowser(key: string | null) {
		if (!key) return;
		const current = this.forScope(key);
		if (current.active === 'changes' || (!current.active && !current.dismissed)) panels[key] = { ...current, active: 'browser', expanded: current.active ? current.expanded : lastExpanded() };
	},
};
