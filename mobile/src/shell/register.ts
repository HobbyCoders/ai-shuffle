/**
 * Mobile shell registration — runs once, before the first render.
 *
 * The shared components in `$lib` carry `platform.isMobile` behaviour
 * switches but none of the mobile-only code. This wires that code in: the
 * composer's quick bar and its sheets (docs/specs/phone-chat-controls.md),
 * the prompt dock above the composer (issue #1816), and what the new-chat
 * screen offers above its question.
 *
 * The composer no longer collapses to one line on the phone: the quick bar
 * under the text field is always there and each of its cells opens its own
 * sheet, so the old collapse hooks stay unregistered (their desktop defaults
 * are no-ops).
 */
import { setPlatformForMobileApp } from '$lib/stores/platform.svelte';
import { openOnHome } from '$lib/navigation/phone-home.svelte';
import { layout, viewOwnsPanel } from '$lib/stores/layout.svelte';
import { registerComposerShell } from '$lib/components/chat/composer-shell';
import MobileComposerControlsSheet from '$lib/components/chat/phone/MobileComposerControlsSheet.svelte';
import MobilePromptDock from './MobilePromptDock.svelte';
import NewChatStart from './NewChatStart.svelte';
import { reconcileMobileComposerExpanded } from './mobile-composer-collapse';

let installed = false;

export function installMobileShell(): void {
	if (installed) return;
	installed = true;
	setPlatformForMobileApp();
	// A page left open by the last visit is not what home covers: a chat is.
	if (openOnHome() && viewOwnsPanel(layout.current.activeView?.type)) layout.openChat(null);
	registerComposerShell({
		reconcileExpanded: reconcileMobileComposerExpanded,
		ControlsSheet: MobileComposerControlsSheet,
		PromptDock: MobilePromptDock,
		NewChatStart
	});
}
