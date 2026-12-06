import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { composerPreferences } from '$lib/stores/composer-preferences';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { tick } from 'svelte';
import { get } from 'svelte/store';
import { activeSession } from '$lib/stores/active-session';
import { hydrateModelRegistry } from '$lib/constants/models';
import ControlsDock from '$lib/components/chat/ControlsDock.svelte';
import '$lib/test-stubs/composer-dom';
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
afterEach(() => cleanup());
import { effortRegistryFixture as payload } from '$lib/test-stubs/effort-registry';
let dock: { component: { setMobileSheetOpen(open: boolean, row?: null, kind?: 'model' | null): void } } | null = null;
const renderDock = () => {
 const view = render(ControlsDock, { props: {} });
 dock = view;
 return view;
};
/** The Model sheet's effort choices, portaled to <body>: one radio per level. */
const panelEfforts = () => document.querySelectorAll<HTMLButtonElement>('.mcp [data-row="effort"] [role="radiogroup"][aria-label="Reasoning effort"] [role="radio"]');
/** The effort the quick bar's model cell names: what the chat runs at once the sheet has closed. */
const shownEffort = () => /reasoning effort ([^,]+)/.exec(document.querySelector('.qbar [data-cell="model"]')?.getAttribute('aria-label') ?? '')?.[1];
/** The sentence the effort row shows where there is no level to pick. */
const effortNote = () => document.querySelector('.mcp [data-row="effort"] .mcp-effort-note.current')?.textContent?.trim();
/** The sheet's own Auto chip (the desktop popover has one too while it is open). */
const sheetAuto = () => document.querySelector<HTMLButtonElement>('.mcp [data-row="effort"] .mcp-auto')!;
/** The model cell opens the Model sheet through the dock's exported setter. An effort pick closes it, so each look reopens it. */
const openPanel = async () => {
 dock!.component.setMobileSheetOpen(true, null, 'model');
 await tick();
};
/** Pick a level in the Model sheet: reopen it first, since the last pick closed it. */
const pickLevel = async (index: number) => {
 await openPanel();
 await fireEvent.click(panelEfforts()[index]);
 await tick();
};
afterEach(() => document.querySelectorAll('.mcp-portal').forEach((n) => n.remove()));

describe('ControlsDock dynamic effort', () => {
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
   else await openPanel();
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
   expect(Array.from(container.querySelectorAll('.stops span'), el => el.textContent)).toEqual(['Low', 'Medium', 'High', 'XHigh', 'Max', 'Ultra']);
   await fireEvent.input(screen.getByRole('slider'), { target: { value: '5' } });
  } else {
   await openPanel();
   expect(Array.from(panelEfforts(), el => el.textContent?.trim())).toEqual(['Low', 'Medium', 'High', 'XHigh', 'Max', 'Ultra']);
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
   expect(Array.from(container.querySelectorAll('.stops span'), el => el.textContent)).toEqual(['Low', 'High', 'Max']);
  } else {
   await openPanel();
   expect(Array.from(panelEfforts(), el => el.textContent?.trim())).toEqual(['Low', 'High', 'Max']);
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
 // #1579: once a level was pinned nothing brought Auto back. The pin still
 // carries to a model the owner has not picked for; Auto carries the same way.
 it.each(['desktop', 'mobile'])('returns a pinned effort to Auto on %s, and Auto holds across a model switch', async (surface) => {
  mocks.get.mockResolvedValue(payload);
  await hydrateModelRegistry();
  activeSession.newChat();
  activeSession.setModelOverride('opus');
  activeSession.setEffortLevelOverride(null, false);
  renderDock();
  await tick();
  const chip = () => screen.getByRole('button', { name: /^Effort:/ }).textContent?.trim();
  const shown = () => surface === 'desktop' ? chip() : shownEffort();
  // The phone's Model sheet closes on an effort pick, Auto included: reopen it to look again.
  const auto = () => surface === 'desktop' ? screen.getByRole('button', { name: 'Auto' }) : sheetAuto();
  if (surface === 'desktop') await fireEvent.click(screen.getByRole('button', { name: /^Effort:/ }));
  else await openPanel();
  expect(shown()).toBe('Auto (High)');
  expect(auto().getAttribute('aria-pressed')).toBe('true');

  // One step below High pins Medium, as the issue's ArrowLeft did.
  if (surface === 'desktop') await fireEvent.input(screen.getByRole('slider'), { target: { value: '1' } });
  else await pickLevel(1);
  await tick();
  expect(get(activeSession).effortLevelOverride).toBe('medium');
  expect(shown()).toBe('Medium');
  if (surface === 'mobile') await openPanel();
  expect(auto().getAttribute('aria-pressed')).toBe('false');

  await fireEvent.click(auto());
  await tick();
  expect(get(activeSession).effortLevelOverride).toBeNull();
  expect(shown()).toBe('Auto (High)');
  if (surface === 'mobile') await openPanel();
  expect(auto().getAttribute('aria-pressed')).toBe('true');
  expect(composerPreferences.effortForModel('opus')).toBeNull();

  activeSession.setModelOverride('prov:or:openai/gpt-5.6-sol');
  await tick();
  expect(get(activeSession).effortLevelOverride).toBeNull();
  expect(shown()).toBe('Auto (Medium)');
  expect(auto().getAttribute('aria-pressed')).toBe('true');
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
  expect(panelEfforts()).toHaveLength(3);
  activeSession.setModelOverride('prov:or:openai/gpt-5.6-sol');
  await tick();
  expect(panelEfforts()).toHaveLength(6);
  activeSession.setModelOverride('prov:or:seven');
  await tick();
  expect(panelEfforts()).toHaveLength(7);
  await pickLevel(0);
  expect(get(activeSession).effortLevelOverride).toBe('none');
  await pickLevel(1);
  expect(get(activeSession).effortLevelOverride).toBe('minimal');
  activeSession.setModelOverride('prov:or:single');
  activeSession.setEffortLevelOverride('minimal');
  await tick();
  await openPanel();
  expect(panelEfforts()).toHaveLength(1);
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
  // The phone keeps the unknown pin visible, says why, and offers no levels to pick.
  await openPanel();
  expect(document.querySelector('.mcp [data-effort-pinned]')?.textContent?.trim()).toBe('minimal');
  expect(effortNote()).toMatch(/Reasoning effort capabilities are not known yet/);
  expect(panelEfforts()).toHaveLength(0);
  expect(sheetAuto()).toBeNull();
  expect(get(activeSession).effortLevelOverride).toBe('minimal');
  activeSession.setModelOverride('prov:or:unsupported');
  await tick();
  expect(get(activeSession).effortLevelOverride).toBeNull();
  // No pin is left to show, and the row says the model has no level to adjust.
  expect(document.querySelector('.mcp [data-effort-pinned]')).toBeNull();
  expect(effortNote()).toBeTruthy();
  expect(effortNote()).not.toMatch(/not known yet/);
  expect(panelEfforts()).toHaveLength(0);
 });
});
