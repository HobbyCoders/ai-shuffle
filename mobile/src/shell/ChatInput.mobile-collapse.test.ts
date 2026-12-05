import { describe, expect, it } from 'vitest';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import {
	reconcileMobileComposerExpanded,
	shouldBlockMobileComposerToolbarPointer,
	shouldCollapseMobileComposer,
	type MobileComposerCollapseState,
	type MobileComposerReconcileState
} from './mobile-composer-collapse';

const chatInput = readFileSync(
	resolve(process.cwd(), '../frontend/src/lib/components/chat/ChatInput.svelte'),
	'utf8'
);
// The mobile rules no longer live in the shared component: they are global
// rules in this app's mobile.css, one section per source file.
const mobileCss = readFileSync(resolve(process.cwd(), 'src/mobile.css'), 'utf8');
const sectionStart = mobileCss.indexOf('/* ── frontend/src/lib/components/chat/ChatInput.svelte');
const sectionEnd = mobileCss.indexOf('/* ── ', sectionStart + 1);
const mobileStyles = mobileCss.slice(sectionStart, sectionEnd === -1 ? undefined : sectionEnd);

const idleCompactComposer: MobileComposerCollapseState = {
	compact: true,
	mobileViewport: true,
	hasDraft: false,
	expanded: false,
	composerFocused: false,
	controlsOpen: false,
	commandAutocompleteOpen: false,
	fileAutocompleteOpen: false
};

const idleReconcileState: MobileComposerReconcileState = {
	compact: true,
	hasDraft: false,
	composerFocused: false,
	controlsOpen: false,
	commandAutocompleteOpen: false,
	fileAutocompleteOpen: false,
	activeElementOwned: false
};

describe('mobile composer collapse predicate', () => {
	it('collapses only an idle compact composer', () => {
		expect(shouldCollapseMobileComposer(idleCompactComposer)).toBe(true);
		expect(shouldCollapseMobileComposer({ ...idleCompactComposer, compact: false })).toBe(false);
	});

	it('never collapses on the desktop shell, even when the chat is compact', () => {
		// `compact` is true for any active (non-hero) chat, including desktop.
		expect(shouldCollapseMobileComposer({ ...idleCompactComposer, mobileViewport: false })).toBe(false);
	});

	it('never collapses while draft text remains', () => {
		expect(shouldCollapseMobileComposer({ ...idleCompactComposer, hasDraft: true })).toBe(false);
	});

	it.each([
		['an island interaction has expanded it', { expanded: true }],
		['the editor is focused', { composerFocused: true }],
		['the controls sheet is open', { controlsOpen: true }],
		['command autocomplete is open', { commandAutocompleteOpen: true }],
		['file autocomplete is open', { fileAutocompleteOpen: true }]
	])('stays expanded when %s', (_label, state) => {
		expect(shouldCollapseMobileComposer({ ...idleCompactComposer, ...state })).toBe(false);
	});
});

describe('mobile composer deferred ownership reconciliation', () => {
	it('collapses an empty composer after blur or an outside pointer settles', () => {
		expect(reconcileMobileComposerExpanded(true, idleReconcileState)).toBe(false);
	});

	it('stays expanded when focus moves to an island control', () => {
		expect(reconcileMobileComposerExpanded(true, {
			...idleReconcileState,
			activeElementOwned: true
		})).toBe(true);
	});

	it.each([
		['controls sheet', { controlsOpen: true }],
		['command autocomplete', { commandAutocompleteOpen: true }],
		['file autocomplete', { fileAutocompleteOpen: true }],
		['draft', { hasDraft: true }],
		['editor focus', { composerFocused: true }],
		['toolbar interaction after focus loss', { interactionOwned: true }]
	])('never collapses while %s owns the interaction', (_label, patch) => {
		expect(reconcileMobileComposerExpanded(true, { ...idleReconcileState, ...patch })).toBe(true);
	});

	it('collapses immediately after a successful send', () => {
		expect(reconcileMobileComposerExpanded(true, {
			...idleReconcileState,
			activeElementOwned: true,
			interactionOwned: true,
			controlsOpen: true
		}, 'successful-send')).toBe(false);
	});
});

describe('mobile composer toolbar pointer guard', () => {
	it('blocks hits while the composer is collapsed', () => {
		expect(shouldBlockMobileComposerToolbarPointer({
			collapsed: true,
			expandPointerActive: false,
			mobileViewport: true
		})).toBe(true);
	});

	it('blocks hits for the expanding pointer even after the dock is shown', () => {
		expect(shouldBlockMobileComposerToolbarPointer({
			collapsed: false,
			expandPointerActive: true,
			mobileViewport: true
		})).toBe(true);
	});

	it('allows hits once expanded and the expanding pointer has settled', () => {
		expect(shouldBlockMobileComposerToolbarPointer({
			collapsed: false,
			expandPointerActive: false,
			mobileViewport: true
		})).toBe(false);
	});

	it('never blocks toolbar hits outside the mobile composer viewport', () => {
		expect(shouldBlockMobileComposerToolbarPointer({
			collapsed: true,
			expandPointerActive: true,
			mobileViewport: false
		})).toBe(false);
	});
});
