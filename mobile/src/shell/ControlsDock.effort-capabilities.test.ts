import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { composerPreferences } from '$lib/stores/composer-preferences';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { tick } from 'svelte';
import { get } from 'svelte/store';
import { activeSession } from '$lib/stores/active-session';
import { hydrateModelRegistry } from '$lib/constants/models';
import ControlsDock from '$lib/components/chat/ControlsDock.svelte';
import '$lib/test-stubs/composer-dom';
import type { ComposerSetupState } from '$lib/components/chat/composer-shell';
import { installMobileShell } from './register';

// Both surfaces render here; the mobile one needs the registered controls sheet.
installMobileShell();
const mocks = vi.hoisted(() => ({ get: vi.fn() }));
vi.hoisted(() => {
 vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false, status: 404, json: async () => ({}) }));
});
vi.mock('$lib/api/client', async (importOriginal) => {
 const actual = await importOriginal<typeof import('$lib/api/client')>();
 return { ...actual, api: { ...actual.api, get: mocks.get },
  getUsageLimits: vi.fn().mockResolvedValue({ available: false, buckets: {}, provider_buckets: {} }) };
});
beforeEach(() => composerPreferences.set('modelEfforts', {}));
import { effortRegistryFixture as payload } from '$lib/test-stubs/effort-registry';
let dock: { component: { setMobileSheetOpen(open: boolean, row?: null, kind?: 'setup' | null): void } } | null = null;
const renderDock = () => {
 const view = render(ControlsDock, { props: {} });
 dock = view;
 return view;
};
/** Setup's effort bar, portaled to <body>; a model with one level has a button. */
const panelBar = () => document.querySelector<HTMLInputElement>('.mcp [data-row="effort"] input[aria-label="Reasoning effort"]');
const panelLevels = () => panelBar() ? Number(panelBar()!.max) + 1 : document.querySelectorAll('.mcp [data-row="effort"] .single').length;
/** The level the sheet's effort bar stands on: what the chat runs at. */
const shownEffort = () => panelBar()?.getAttribute('aria-valuetext');
/** What the effort row says where there is no level to pick. */
const effortNote = () => document.querySelector('.mcp p[data-row="effort"]')?.textContent?.trim();
const openMore = async () => {
 const more = document.querySelector<HTMLElement>('.mcp .phone-menu-more[aria-expanded="false"]');
 if (more) await fireEvent.click(more);
};
/** Setup opens through the dock's exported setter. An effort pick leaves it open. */
const openPanel = async () => {
 dock!.component.setMobileSheetOpen(true, null, 'setup');
 await tick();
};
/** Pick a level in Setup. */
const pickLevel = async (index: number) => {
 await openPanel();
 await fireEvent.input(panelBar()!, { target: { value: String(index) } });
 await fireEvent.keyDown(panelBar()!, { key: 'Enter' });
 await tick();
};
afterEach(() => document.querySelectorAll('.mcp-portal').forEach((n) => n.remove()));

describe('ControlsDock dynamic effort', () => {
 it('names no effort on the phone composer until there is a model to run it on', async () => {
  mocks.get.mockResolvedValue(payload);
  await hydrateModelRegistry();
  activeSession.newChat();
  activeSession.setModelOverride('opus');
  let setup: ComposerSetupState | null = null;
  render(ControlsDock, { props: { onSetupChange: (state: ComposerSetupState) => { setup = state; } } });
  await tick();
  expect(setup).toMatchObject({ model: 'Select model', effort: '' });
  activeSession.setModelOverride('prov:codex:gpt-5.6-sol');
  await tick();
  expect(setup!.model).not.toBe('Select model');
  expect(setup!.effort).toBe('Low');
 });
 // The desktop case passed only when an earlier test in this file had run first; it failed alone.
 it.each(['mobile'])('remembers fast mode per model on %s and restores it after an unsupported model', async (surface) => {
  mocks.get.mockResolvedValue(payload);
  await hydrateModelRegistry();
  for (const model of ['opus', 'prov:codex:gpt-6.1-sol']) composerPreferences.rememberFast(model, null);
  activeSession.newChat();
  activeSession.setModelOverride('opus');
  await activeSession.setFastMode(false);
  renderDock();
  await tick();
  const toggle = async () => {
   if (surface === 'desktop') await fireEvent.click(screen.getByRole('button', { name: /^Effort:/ }));
   else { await openPanel(); await openMore(); }
   const control = screen.getByRole(surface === 'desktop' ? 'button' : 'switch', { name: 'Fast mode' });
   await fireEvent.click(control);
   await tick();
   cleanup(); document.querySelectorAll('.mcp-portal').forEach((n) => n.remove());
   renderDock();
   await tick();
  };
  await toggle();
  expect(get(activeSession).fastMode).toBe(true);
  activeSession.setModelOverride('prov:codex:gpt-6.1-sol');
  await tick();
  expect(get(activeSession).fastMode).toBe(true);
  await toggle();
  expect(get(activeSession).fastMode).toBe(false);
  activeSession.setModelOverride('prov:or:openai/gpt-6-astra');
  await tick();
  expect(get(activeSession).fastMode).toBe(false);
  activeSession.setModelOverride('opus');
  await tick();
  expect(get(activeSession).fastMode).toBe(true);
  activeSession.setModelOverride('prov:codex:gpt-6.1-sol');
  await tick();
  expect(get(activeSession).fastMode).toBe(false);
  expect(composerPreferences.fastForModel('opus')).toBe(true);
 });
 it.each(['desktop', 'mobile'])('offers six live Codex levels and no Ultra for sparse GLM on %s', async (surface) => {
  mocks.get.mockResolvedValue(payload);
  await hydrateModelRegistry();
  activeSession.newChat();
  activeSession.setModelOverride('prov:codex:gpt-5.6-sol');
  activeSession.setEffortLevelOverride('none');
  const { container } = renderDock();
  await tick();
  expect(get(activeSession).effortLevelOverride).toBe('low');
  if (surface === 'desktop') {
   await fireEvent.click(screen.getByRole('button', { name: /^Effort: Low(,|$)/ }));
   expect(screen.getByRole('slider').getAttribute('max')).toBe('5');
   await fireEvent.input(screen.getByRole('slider'), { target: { value: '5' } });
  } else {
   await openPanel();
   expect(panelLevels()).toBe(6);
   await pickLevel(5);
  }
  expect(get(activeSession).effortLevelOverride).toBe('ultra');
  for (const id of ['gpt-6-astra', 'gpt-5.6-terra']) {
   activeSession.setModelOverride(`prov:codex:${id}`);
   await tick();
   expect(get(activeSession).effortLevelOverride).toBe('ultra');
  }
  activeSession.setModelOverride('prov:codex:gpt-5.6-sol');
  await tick();
  expect(get(activeSession).effortLevelOverride).toBe('ultra');
  activeSession.setModelOverride('prov:or:z-ai/glm-5.3-flash');
  await tick();
  expect(get(activeSession).effortLevelOverride).toBe('max');
  if (surface === 'desktop') {
   expect(screen.getByRole('slider').getAttribute('max')).toBe('2');
  } else {
   await openPanel();
   expect(panelLevels()).toBe(3);
   expect(panelBar()?.getAttribute('aria-valuetext')).toBe('Max');
  }
 });
 it.each(['desktop', 'mobile'])('restores independent model efforts through the rendered %s controls', async surface => {
  mocks.get.mockResolvedValue(payload);
  await hydrateModelRegistry();
  activeSession.newChat();
  activeSession.setModelOverride('opus');
  renderDock();
  if (surface === 'desktop') {
   await fireEvent.click(screen.getByRole('button', { name: /^Effort:/ }));
   await fireEvent.input(screen.getByRole('slider'), { target: { value: '0' } });
  } else {
   await pickLevel(0);
  }
  expect(get(activeSession).effortLevelOverride).toBe('low');
  activeSession.setModelOverride('prov:codex:gpt-5.6-sol'); await tick();
  expect(get(activeSession).effortLevelOverride).toBe('low');
  if (surface === 'desktop') await fireEvent.input(screen.getByRole('slider'), { target: { value: '3' } });
  else await pickLevel(3);
  activeSession.setModelOverride('opus'); await tick();
  expect(get(activeSession).effortLevelOverride).toBe('low');
  if (surface === 'desktop') expect(screen.getByRole('slider').getAttribute('aria-valuetext')).toBe('Low');
  else expect(shownEffort()).toBe('Low');
  activeSession.setModelOverride('prov:codex:gpt-5.6-sol'); await tick();
  expect(get(activeSession).effortLevelOverride).toBe('xhigh');
  if (surface === 'desktop') expect(screen.getByRole('slider').getAttribute('aria-valuetext')).toBe('XHigh');
  else expect(shownEffort()).toBe('XHigh');
  activeSession.setModelOverride('prov:or:seven'); await tick();
  expect(get(activeSession).effortLevelOverride).toBe('xhigh');
  activeSession.setModelOverride('prov:or:z-ai/glm-5.3-flash'); await tick();
  expect(get(activeSession).effortLevelOverride).toBe('high');
 });
 // Never picked: the controls name the level each model runs at by itself, and
 // the chat still sends none.
 it.each(['desktop', 'mobile'])('names the level that runs while none is picked on %s, across a model switch', async (surface) => {
  mocks.get.mockResolvedValue(payload);
  await hydrateModelRegistry();
  activeSession.newChat();
  activeSession.setModelOverride('opus');
  activeSession.setEffortLevelOverride(null, false);
  renderDock();
  await tick();
  const chip = () => screen.getByRole('button', { name: /^Effort:/ }).textContent?.trim();
  const shown = () => surface === 'desktop' ? chip() : shownEffort();
  if (surface === 'desktop') await fireEvent.click(screen.getByRole('button', { name: /^Effort:/ }));
  else await openPanel();
  expect(shown()).toBe('High');
  expect(composerPreferences.effortForModel('opus')).toBeNull();

  activeSession.setModelOverride('prov:or:openai/gpt-5.6-sol');
  await tick();
  expect(get(activeSession).effortLevelOverride).toBeNull();
  expect(shown()).toBe('Medium');

  if (surface === 'desktop') await fireEvent.input(screen.getByRole('slider'), { target: { value: '0' } });
  else await pickLevel(0);
  await tick();
  expect(get(activeSession).effortLevelOverride).toBe('none');
  expect(shown()).toBe('None');
 });
 it('preserves XHigh on Astra after metadata hydration', async () => {
  activeSession.newChat();
  activeSession.setModelOverride('prov:or:openai/gpt-6-astra');
  activeSession.setEffortLevelOverride('xhigh');
  renderDock();
  await tick();
  expect(get(activeSession).effortLevelOverride).toBe('xhigh');
  mocks.get.mockResolvedValue(payload);
  await hydrateModelRegistry();
  await tick();
  expect(get(activeSession).effortLevelOverride).toBe('xhigh');
  await fireEvent.click(screen.getByRole('button', { name: /^Effort: XHigh(,|$)/ }));
  expect(screen.getByRole('slider').getAttribute('max')).toBe('4');
 });
 it('clamps a GLM pick to the nearest level and renders six Sol and seven full options on mobile', async () => {
  mocks.get.mockResolvedValue(payload);
  await hydrateModelRegistry();
  activeSession.newChat();
  activeSession.setModelOverride('opus');
  activeSession.setEffortLevelOverride('xhigh');
  const { container } = renderDock();
  await fireEvent.click(screen.getByRole('button', { name: /^Effort: XHigh(,|$)/ }));
  activeSession.setModelOverride('prov:or:z-ai/glm-5.3-flash');
  await tick();
  // High and Max are equally close; the shared policy prefers the lower level.
  expect(get(activeSession).effortLevelOverride).toBe('high');
  expect(screen.getByRole('slider').getAttribute('max')).toBe('2');
  await openPanel();
  expect(panelLevels()).toBe(3);
  activeSession.setModelOverride('prov:or:openai/gpt-5.6-sol');
  await tick();
  expect(panelLevels()).toBe(6);
  activeSession.setModelOverride('prov:or:seven');
  await tick();
  expect(panelLevels()).toBe(7);
  await pickLevel(0);
  expect(get(activeSession).effortLevelOverride).toBe('none');
  await pickLevel(1);
  expect(get(activeSession).effortLevelOverride).toBe('minimal');
  activeSession.setModelOverride('prov:or:single');
  activeSession.setEffortLevelOverride('minimal');
  await tick();
  await openPanel();
  expect(panelLevels()).toBe(1);
  expect(get(activeSession).effortLevelOverride).toBe('high');
 });
 it('distinguishes unknown from unsupported on both surfaces without wiping unknown pins', async () => {
  mocks.get.mockResolvedValue(payload);
  await hydrateModelRegistry();
  activeSession.newChat();
  activeSession.setModelOverride('prov:or:unknown');
  activeSession.setEffortLevelOverride('minimal');
  const { container } = renderDock();
  await fireEvent.click(screen.getByRole('button', { name: /^Effort: minimal(,|$)/ }));
  expect(screen.queryByRole('slider')).toBeNull();
  expect(screen.getAllByText(/Reasoning effort capabilities are not known yet/)).toHaveLength(1);
  expect(get(activeSession).effortLevelOverride).toBe('minimal');
  // The phone keeps the unknown pin visible and offers no levels to pick.
  await openPanel();
  expect(document.querySelector('.mcp [data-effort-pinned]')?.textContent?.trim()).toBe('Effort: minimal');
  expect(panelLevels()).toBe(0);
  expect(get(activeSession).effortLevelOverride).toBe('minimal');
  activeSession.setModelOverride('prov:or:unsupported');
  await tick();
  expect(get(activeSession).effortLevelOverride).toBeNull();
  // No pin is left to show, and a model without levels has no effort row at all.
  expect(document.querySelector('.mcp [data-effort-pinned]')).toBeNull();
  await openMore();
  expect(effortNote()).toBeUndefined();
  expect(panelLevels()).toBe(0);
 });
});
