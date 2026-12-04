/** Tokened page-panel slot. Only the desktop Sidebar opts in as a host. */
import { untrack, type Snippet } from 'svelte';
import { layout } from './layout.svelte';
import { platform } from './platform.svelte';

let panel = $state.raw<Snippet | null>(null);
let owner: symbol | null = null;
const hosts = $state<symbol[]>([]);

export const viewPanel = {
	get panel(): Snippet | null { return panel; },
	get hostMounted(): boolean { return hosts.length > 0; },
	claim(token: symbol, snippet: Snippet): void {
		owner = token;
		panel = snippet;
	},
	release(token: symbol): void {
		if (owner !== token) return;
		owner = null;
		panel = null;
	},
	mountHost(token: symbol): void {
		untrack(() => { if (!hosts.includes(token)) hosts.push(token); });
	},
	unmountHost(token: symbol): void {
		untrack(() => {
			const index = hosts.indexOf(token);
			if (index !== -1) hosts.splice(index, 1);
		});
	}
};

/** At `width`, a page shell's panel docks in the desktop sidebar beside it. */
export function panelDocks(width: number): boolean {
	return viewPanel.hostMounted && !platform.isMobile && (!layout.current?.sidebarOverlay || width >= 768);
}

/**
 * At `width`, a page shell (ViewShell) shows one pane at a time: on a phone, or
 * in a window no wider than one, unless its panel docks. 0 is a width not
 * measured yet.
 */
export function panesStack(width: number, docked = panelDocks(width)): boolean {
	return !docked && (platform.isMobile || (width > 0 && width <= 600));
}
