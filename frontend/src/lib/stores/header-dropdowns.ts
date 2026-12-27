/**
 * header-dropdowns - Coordinates the single-open-at-a-time behavior of the
 * PageHeader's popover-style controls (profile selector, branch selector,
 * notifications, and git actions).
 *
 * Each control reads `openHeaderDropdown` to decide whether it is open, and
 * sets it to its own id when toggled open. Because exclusivity is driven by
 * this shared store rather than DOM event propagation, opening one control
 * reliably closes the others (e.g. opening the profile selector closes the
 * branch selector, and vice versa).
 */
import { writable } from 'svelte/store';

type HeaderDropdownId =
	| 'profile'
	| 'branch'
	| 'workspace-folders'
	| 'sheet-workspace-folders'
	// Mobile-sheet selectors have distinct ids because their CSS-hidden composer
	// counterparts remain mounted and subscribe to this same coordinator.
	| 'sheet-profile'
	| 'sheet-branch'
	| 'runner'
	// ExecutionModeBar's "Runs on" picker for a new chat (the sheet's copy apart).
	| 'mode-runner'
	| 'sheet-mode-runner'
	// A new chat's Runs on and Project rows in the phone's Setup sheet, before it has a project.
	| 'sheet-new-runner'
	| 'sheet-new-project'
	// The new-session row's searchable project picker (Cmd/Ctrl+P).
	| 'new-project'
	| 'notifications'
	// The open chat's title (rename / fork / export / delete), and the small one
	// on the desktop transcript's top edge.
	| 'session-title'
	| 'session-title-edge'
	// A sidebar row's right-click menu (SessionContextMenu): the same actions
	// for any chat in the list, so opening it closes the title menu and back.
	| 'session-row-menu'
	// The Vault panel above the composer (VaultPanel), opened by the composer's
	// Vault chip. Not in the header, but one panel at a time still holds.
	| 'vault'
	// The chat header's git panel (one button opens it) and the option popovers
	// for the actions inside it. A popover id implies the panel is open too:
	// GitHeaderActions treats every `git-*` id as "panel open" and returns to
	// 'git-panel' when a popover closes. Listing them here means opening any
	// one closes every other header dropdown, so only one is ever open.
	| 'git-panel'
	| 'git-commit'
	| 'git-push'
	| 'git-pull'
	| 'git-pr'
	| 'git-finish'
	| 'git-shipit';

/** The currently-open header dropdown, or null when all are closed. */
export const openHeaderDropdown = writable<HeaderDropdownId | null>(null);

/** Open the given dropdown, implicitly closing any other. */
export function openDropdown(id: HeaderDropdownId) {
	openHeaderDropdown.set(id);
}

/** Close the given dropdown only if it is the one currently open. */
export function closeDropdown(id: HeaderDropdownId) {
	openHeaderDropdown.update((cur) => (cur === id ? null : cur));
}

/** Toggle the given dropdown; returns true if it is now open. */
export function toggleDropdown(id: HeaderDropdownId): boolean {
	let nowOpen = false;
	openHeaderDropdown.update((cur) => {
		nowOpen = cur !== id;
		return nowOpen ? id : null;
	});
	return nowOpen;
}
