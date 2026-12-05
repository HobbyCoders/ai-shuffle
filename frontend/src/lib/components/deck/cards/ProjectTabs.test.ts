import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { writable } from 'svelte/store';
const actions = vi.hoisted(() => ({ load: vi.fn(), save: vi.fn(), remove: vi.fn(), toggle: vi.fn(), test: vi.fn(), preview: vi.fn() }));
vi.mock('$lib/services/watch-resources', () => ({ watchResources: vi.fn() }));
vi.mock('$lib/stores/projectAgents.svelte', async () => {
 const { writable } = await import('svelte/store');
 return { projectAgents: { loadAgents: actions.load, deleteAgent: actions.remove, clearError: vi.fn() }, allProjectAgents: writable([]), projectAgentsLoading: writable(false), projectAgentsError: writable(null), projectAgentCount: writable(0) };
});
vi.mock('$lib/stores/projectMemory.svelte', async () => {
 const { writable } = await import('svelte/store');
 return { projectMemory: { loadFiles: actions.load, saveFile: actions.save, deleteFile: actions.remove, clearError: vi.fn() }, allMemoryFiles: writable([]), memoryLoading: writable(false), memorySaving: writable(false), memoryError: writable(null) };
});
vi.mock('$lib/api/projectMemory', () => ({ previewMemoryImport: actions.preview, applyMemoryImport: vi.fn() }));
vi.mock('$lib/stores/hooks.svelte', async () => {
 const { writable } = await import('svelte/store');
 return { hooks: { loadAll: actions.load, updateHook: actions.toggle, deleteHook: actions.remove, testHook: actions.test, clearError: vi.fn() }, projectHooks: writable([]), pluginHooks: writable([]), hooksLoading: writable(false), hooksError: writable(null), hookTesting: writable({}), hookSaving: writable({}) };
});
import ProjectAgentsTab from './ProjectAgentsTab.svelte';
import { allProjectAgents, projectAgentsLoading, projectAgentsError } from '$lib/stores/projectAgents.svelte';
import { allMemoryFiles } from '$lib/stores/projectMemory.svelte';
import { projectHooks } from '$lib/stores/hooks.svelte';
const set = (store: any, value: any) => store.set(value);
beforeEach(() => { vi.clearAllMocks(); actions.load.mockResolvedValue(undefined); set(projectAgentsLoading, false); set(projectAgentsError, null); });
afterEach(cleanup);
describe('Project tab row grammar', () => {
 it('renders agent rows and preserves the inline delete confirmation', async () => {
  set(allProjectAgents, [{ name: 'Reviewer', description: 'Review changes', model: null, tools: ['Read'] }]);
  render(ProjectAgentsTab, { projectId: 'p' });
  expect(screen.getByRole('heading', { name: /Agents/ })).toBeTruthy();
  await fireEvent.click(screen.getByRole('button', { name: 'Delete agent' }));
  expect(screen.getByText('Delete “Reviewer”?')).toBeTruthy();
  await fireEvent.click(screen.getByRole('button', { name: 'Delete' }));
  expect(actions.remove).toHaveBeenCalledWith('p', 'Reviewer');
 });
});
