/**
 * Mobile shell registration — runs once, before the first render.
 *
 * The shared components in `$lib` carry `platform.isMobile` behaviour
 * switches but none of the mobile-only code. This wires that code in: the
 * composer's sheets (docs/specs/phone-chat-controls.md) and the prompt dock
 * above the composer (issue #1816).
 *
 * The composer does not collapse on the phone: at rest it is already one line
 * and its control row, and focusing it moves nothing. The old collapse hooks
 * stay unregistered (their desktop defaults are no-ops).
 */
import { setPlatformForMobileApp } from '$lib/stores/platform.svelte';
import { openOnHome } from '$lib/navigation/phone-home.svelte';
import { layout, viewOwnsPanel } from '$lib/stores/layout.svelte';
import { registerComposerShell } from '$lib/components/chat/composer-shell';
import MobileComposerControlsSheet from '$lib/components/chat/phone/MobileComposerControlsSheet.svelte';
import MobilePromptDock from './MobilePromptDock.svelte';
import { keepDraftsAcrossPages } from '$lib/stores/session/draft-persistence';
import { reconcileMobileComposerExpanded } from './mobile-composer-collapse';

let installed = false;

export function installMobileShell(): void {
	if (installed) return;
	installed = true;
	setPlatformForMobileApp();
	keepDraftsAcrossPages();
	// A page left open by the last visit is not what home covers: a chat is.
	if (openOnHome() && viewOwnsPanel(layout.current.activeView?.type)) layout.openChat(null);
	registerComposerShell({
		reconcileExpanded: reconcileMobileComposerExpanded,
		ControlsSheet: MobileComposerControlsSheet,
		PromptDock: MobilePromptDock
	});
}
