import { get, writable } from 'svelte/store';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { activeSession } from '$lib/stores/active-session';
import { projectNames, stepProject } from './new-chat-projects.svelte';

vi.mock('$lib/stores/active-session', () => {
	const store = writable<Record<string, unknown>>({ project: '', projectV2Id: null });
	return { activeSession: {
		...store,
		setProject: vi.fn((project: string, projectV2Id: string | null) => store.set({ project, projectV2Id })),
		clearProject: vi.fn(() => store.set({ project: '', projectV2Id: null }))
	} };
});
vi.mock('$lib/stores/app-data.svelte', () => ({
	projects: writable([{ id: 'shop', name: 'Shop' }, { id: 'notes', name: 'Notes' }]),
	clusterProjects: writable([]), projectCatalogReady: writable(true), sessions: writable([])
}));

const local = (n: number) => Array.from({ length: n }, (_, i) => ({ id: `p${i}`, name: `Project ${i}` })) as any[];
const catalog = (over: Record<string, unknown> = {}) => ({ projects: local(2), clusterProjects: [], sessions: [], project: '', projectV2Id: null, ...over }) as any;

describe('the project names of a new chat', () => {
	it('ends with "No project", which is picked while none is', () => {
		const { names, picked } = projectNames(catalog());
		expect(names.at(-1)).toMatchObject({ id: '', name: 'No project' });
		expect(picked).toBe('');
	});
	it('always has the picked one, however many there are', () => {
		const { names, picked } = projectNames(catalog({ projects: local(30), project: 'p29' }));
		expect(names.length).toBeLessThanOrEqual(13);
		expect(names.find((name) => name.id === picked)?.name).toBe('Project 29');
	});
});

describe('a swipe', () => {
	beforeEach(() => activeSession.clearProject());
	it('steps through the names and stops at both ends', () => {
		const order = projectNames(catalog({ projects: [{ id: 'shop', name: 'Shop' }, { id: 'notes', name: 'Notes' }] })).names.map((name) => name.project);
		expect(stepProject(1)).toBe(false);
		expect(stepProject(-1)).toBe(true);
		expect(get(activeSession).project).toBe(order[1]);
		expect(stepProject(-1)).toBe(true);
		expect(get(activeSession).project).toBe(order[0]);
		expect(stepProject(-1)).toBe(false);
	});
});
