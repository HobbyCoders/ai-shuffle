/**
 * Where the phone's shared selectors open: the panel behind the tool button
 * (ComposerPanel) holds the Agent, "Runs on" and Project controls, and their
 * own menus mount in the sheet's pages (MobileComposerControlsSheet, menuHost).
 */
export const pickerHosts = $state<Record<'agent' | 'runner' | 'project', HTMLElement | null>>({
	agent: null,
	runner: null,
	project: null
});
