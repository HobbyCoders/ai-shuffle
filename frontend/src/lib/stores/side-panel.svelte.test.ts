import { beforeEach, describe, it, expect } from 'vitest';
import { sidePanel, sessionPanelKey } from './side-panel.svelte';
import { browserPanel } from './browser-panel.svelte';

let sequence = 0;
const session = () => `shared-panel-${++sequence}`;
beforeEach(() => localStorage.clear());
describe('shared right-side panel', () => {
	it('switches browser, changes, and browser without leaving two panels open', () => {
		const id = session(), key = sessionPanelKey(id);
		browserPanel.openPanel(id);
		expect(sidePanel.forScope(key).active).toBe('browser');
		sidePanel.open(key, 'changes');
		expect(browserPanel.forSession(id).open).toBe(false);
		browserPanel.toggle(id);
		expect(sidePanel.forScope(key).active).toBe('browser');
		browserPanel.toggle(id);
		expect(sidePanel.forScope(key).active).toBeNull();
	});
	it('lets browser activity select browser from changes without reopening a dismissed panel', () => {
		const id = session(), key = sessionPanelKey(id);
		browserPanel.setAutoOpen(true);
		sidePanel.open(key, 'changes');
		browserPanel.autoOpenFor(id);
		expect(sidePanel.forScope(key).active).toBe('browser');
		sidePanel.open(key, 'changes');
		browserPanel.autoOpenFor(id);
		expect(sidePanel.forScope(key).active).toBe('browser');
		sidePanel.close(key);
		browserPanel.autoOpenFor(id);
		expect(sidePanel.forScope(key).active).toBeNull();
		browserPanel.openPanel(id);
		expect(sidePanel.forScope(key).active).toBe('browser');
	});
	it('keeps expansion across switches and shares width', () => {
		const id = session(), key = sessionPanelKey(id);
		browserPanel.openPanel(id);
		browserPanel.setExpanded(id, true);
		browserPanel.setWidth(710);
		sidePanel.open(key, 'changes');
		expect(sidePanel.forScope(key).expanded).toBe(true);
		browserPanel.openPanel(id);
		expect(browserPanel.forSession(id)).toMatchObject({ width: 710, expanded: true });
	});
	it('opens again the way the owner left it, in every chat and for every panel', () => {
		const id = session(), key = sessionPanelKey(id), other = session();
		browserPanel.openPanel(id);
		browserPanel.setExpanded(id, true);
		browserPanel.closePanel(id);
		expect(sidePanel.forScope(key).expanded).toBe(false);
		browserPanel.openPanel(id);
		expect(sidePanel.forScope(key).expanded).toBe(true);
		sidePanel.open(sessionPanelKey(other), 'changes');
		expect(sidePanel.forScope(sessionPanelKey(other)).expanded).toBe(true);
		sidePanel.setExpanded(sessionPanelKey(other), false);
		sidePanel.close(sessionPanelKey(other));
		sidePanel.open(sessionPanelKey(other), 'changes');
		expect(sidePanel.forScope(sessionPanelKey(other)).expanded).toBe(false);
	});
	it('does not remember room taken for a moment, nor cover the chat when the agent opens its browser', () => {
		const id = session(), other = session();
		browserPanel.setAutoOpen(true);
		browserPanel.openPanel(id);
		browserPanel.setExpanded(id, true, false);
		browserPanel.closePanel(id);
		browserPanel.openPanel(id);
		expect(browserPanel.forSession(id).expanded).toBe(false);
		browserPanel.setExpanded(id, true);
		browserPanel.autoOpenFor(other);
		expect(browserPanel.forSession(other)).toMatchObject({ open: true, expanded: false });
		sidePanel.open(sessionPanelKey(other), 'changes');
		expect(sidePanel.forScope(sessionPanelKey(other)).expanded).toBe(true);
	});
	it('ignores stale browser closes and isolates project and session scopes', () => {
		const id = session(), key = sessionPanelKey(id);
		sidePanel.open(key, 'changes');
		sidePanel.open(`project:${id}`, 'browser');
		browserPanel.closePanel(id);
		expect(sidePanel.forScope(key).active).toBe('changes');
		expect(sidePanel.forScope(`project:${id}`).active).toBe('browser');
		expect(sidePanel.forScope(sessionPanelKey(session())).active).toBeNull();
	});
});
