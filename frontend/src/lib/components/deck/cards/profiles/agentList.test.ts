/** The Agents list: search, the All / Yours / Built-in filter, the folder filter and the sections. */
import { describe, expect, it } from 'vitest';
import type { Profile } from '$lib/api/client';
import { codePoints } from '$lib/utils/code-points';
import {
	AGENT_ID_MAX,
	AGENT_NAME_MAX,
	FOLDER_NONE,
	duplicateAgentName,
	defaultModelBinding,
	modelMode,
	pinnedModel,
	profileModels,
	runnableModel,
	sectionAgents,
	uniqueAgentId,
	voiceModel,
	type ListQuery
} from './agentList';

const agent = (id: string, extra: Partial<Profile> = {}): Profile => ({
	id,
	name: id.replace(/-/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase()),
	description: null,
	is_builtin: false,
	is_modified: false,
	config: {},
	created_at: '',
	updated_at: '',
	...extra
});

const profiles = [
	agent('juniper', { description: 'Everyday helper for the inbox' }),
	agent('release-captain', { description: 'Cuts releases' }),
	agent('scribe'),
	agent('general-purpose', { is_builtin: true, description: 'Coding agent' }),
	agent('explore', { is_builtin: true, description: 'Read-only search' })
];

const base: ListQuery = {
	query: '',
	filter: 'all',
	folder: '',
	assignments: { 'release-captain': 'Shipping', 'general-purpose': 'Shipping', scribe: 'Gone' },
	folders: ['Shipping', 'Research'],
	selectedId: null
};
const ids = (list: Profile[]) => list.map((p) => p.id);

describe('sectionAgents', () => {
	it('splits your agents and the built-ins', () => {
		const s = sectionAgents(profiles, base);
		expect(ids(s.yours)).toEqual(['juniper', 'release-captain', 'scribe']);
		expect(ids(s.builtin)).toEqual(['general-purpose', 'explore']);
		expect(s.matches).toBe(5);
	});

	it('searches name, description, id and folder', () => {
		expect(ids(sectionAgents(profiles, { ...base, query: 'cuts' }).yours)).toEqual(['release-captain']);
		expect(ids(sectionAgents(profiles, { ...base, query: 'EXPLORE' }).builtin)).toEqual(['explore']);
		const byFolder = sectionAgents(profiles, { ...base, query: 'shipping' });
		expect([...ids(byFolder.yours), ...ids(byFolder.builtin)]).toEqual(['release-captain', 'general-purpose']);
		expect(sectionAgents(profiles, { ...base, query: 'nothing like this' }).matches).toBe(0);
	});

	it('keeps the open agent listed when the search no longer matches it', () => {
		const s = sectionAgents(profiles, { ...base, query: 'cuts', selectedId: 'scribe' });
		expect(ids(s.yours)).toEqual(['release-captain', 'scribe']);
		expect(s.matches).toBe(1);
	});

	it('filters by folder, and treats a deleted folder as none', () => {
		const shipping = sectionAgents(profiles, { ...base, folder: 'Shipping' });
		expect([...ids(shipping.yours), ...ids(shipping.builtin)]).toEqual(['release-captain', 'general-purpose']);
		const none = sectionAgents(profiles, { ...base, folder: FOLDER_NONE });
		expect(ids(none.yours)).toEqual(['juniper', 'scribe']);
		expect(ids(none.builtin)).toEqual(['explore']);
	});
});

describe('models', () => {
	it('shows native Claude first, then any provider', () => {
		expect(pinnedModel({ codex: 'prov:codex:gpt', __native__: 'opus' })).toBe('opus');
		expect(pinnedModel({ codex: 'prov:codex:gpt' })).toBe('prov:codex:gpt');
		expect(pinnedModel({ __voice__: 'x' })).toBeNull();
		expect(pinnedModel({ codex: 'prov:codex:gpt', __any__: 'haiku' })).toBe('haiku');
	});

	it('tells the default, one model for every provider and per-provider pins apart', () => {
		expect(modelMode({ __voice__: 'opus' })).toBe('default');
		expect(modelMode({ __any__: 'haiku', __voice__: 'opus' })).toBe('single');
		expect(modelMode({ __any__: 'haiku', __native__: 'opus' })).toBe('pinned');
	});

	it('does not fold a legacy model into an agent with one model for every provider', () => {
		expect(profileModels(agent('a', { config: { model: 'opus', provider_models: { __any__: 'haiku' } } }))).toEqual({
			__any__: 'haiku'
		});
	});

	it('folds a legacy top-level model into the map', () => {
		expect(profileModels(agent('a', { config: { model: 'haiku' } }))).toEqual({ __native__: 'haiku' });
		expect(profileModels(agent('a', { config: { model: 'haiku', provider_models: { __native__: 'opus' } } }))).toEqual({
			__native__: 'opus'
		});
	});
});

describe('voiceModel', () => {
	// Listed newest first; the same cases as test_voice_follows_the_agents_own_model.
	const row = (id: string) => ({ id, models: [{ id: 'm', label: 'M' }] });
	const listed = [row('newer'), row('older')];
	it.each([
		[{ __any__: 'prov:older:m' }, 'prov:older:m'],
		[{ __any__: 'prov:older:m', __native__: 'opus' }, 'opus'],
		[{ older: 'm', newer: 'prov:newer:m', __native__: 'opus' }, 'opus'],
		[{ older: 'm', newer: 'haiku', __any__: 'opus' }, 'opus'],
		[{ older: 'm', newer: 'm' }, 'prov:newer:m'],
		[{ older: 'm', newer: 'gone' }, 'prov:older:m'],
		[{}, 'sonnet'],
		[{ __voice__: 'prov:off' }, 'sonnet']
	])('%o runs on %s', (models, expected) => {
		expect(voiceModel(models as Record<string, string>, 'sonnet', listed)).toBe(expected);
	});

	it('has none without a pin or a default', () => {
		expect(voiceModel({}, null, listed)).toBeNull();
	});

	// The same cases as test_voice_skips_a_model_whose_account_cannot_run.
	it('passes over a model whose account cannot run', () => {
		const rows = [{ ...row('lapsed'), usable: false }, { ...row('keyless'), usable: true, task_ready: false }, row('older')];
		expect(voiceModel({ lapsed: 'm', older: 'm' }, null, rows)).toBe('prov:older:m');
		expect(voiceModel({ __native__: 'prov:keyless:m', older: 'm' }, null, rows)).toBe('prov:older:m');
		// Nothing can run: the row still names the agent's model, and says calls skip it.
		expect(voiceModel({ lapsed: 'm' }, 'sonnet', rows)).toBe('prov:lapsed:m');
		expect(runnableModel('prov:lapsed:m', rows)).toBeNull();
	});

	it('passes over Claude while it is off', () => {
		expect(voiceModel({ __native__: 'opus', older: 'm' }, null, listed, { task_ready: false })).toBe('prov:older:m');
		expect(voiceModel({ __native__: 'opus', older: 'm' }, null, listed, {})).toBe('opus');
		expect(runnableModel('opus', listed, { task_ready: false })).toBeNull();
	});

	// As resolve_model_provider: a pin on the old account runs on the active one.
	it('follows a pin to the account the owner switched to', () => {
		const switched = [
			{ id: 'new', models: [{ id: 'model-a', label: 'A' }], account_ids: ['old'] },
			{ id: 'gateway', models: [{ id: 'model-b', label: 'B' }] }
		];
		expect(voiceModel({ __native__: 'prov:old:model-a', gateway: 'model-b' }, null, switched)).toBe('prov:new:model-a');
		// The new account does not list it: the agent's next model.
		expect(voiceModel({ __native__: 'prov:old:model-z', gateway: 'model-b' }, null, switched)).toBe('prov:gateway:model-b');
	});
});

describe('uniqueAgentId', () => {
	it('slugs the name and avoids taken ids', () => {
		expect(uniqueAgentId('Release Notes!', [])).toBe('release-notes');
		expect(uniqueAgentId('Scribe copy', ['scribe-copy', 'scribe-copy-2'])).toBe('scribe-copy-3');
		expect(uniqueAgentId('  ', [])).toBe('agent');
	});

	// #1616: the server rejects ids over 50 characters (422), so a long name never saved.
	it('cuts a long name to the 50-character id limit, suffix included', () => {
		const long = 'a'.repeat(80);
		const id = uniqueAgentId(long, []);
		expect(id).toBe('a'.repeat(AGENT_ID_MAX));
		const second = uniqueAgentId(long, [id]);
		expect(second).toBe(`${'a'.repeat(AGENT_ID_MAX - 2)}-2`);
		expect(second).toHaveLength(AGENT_ID_MAX);
		// Suffixes 2..10 taken: each base is cut so base + suffix is exactly 50.
		const suffixed = (n: number) => `${'a'.repeat(AGENT_ID_MAX - String(n).length - 1)}-${n}`;
		const taken = [id, ...[2, 3, 4, 5, 6, 7, 8, 9, 10].map(suffixed)];
		expect(taken[1]).toBe(second);
		const eleventh = uniqueAgentId(long, taken);
		expect(eleventh).toBe(`${'a'.repeat(AGENT_ID_MAX - 3)}-11`);
		expect(eleventh).toHaveLength(AGENT_ID_MAX);
	});
});

describe('duplicateAgentName', () => {
	it('never splits an emoji: no lone surrogate, at most 100 code points', () => {
		const loneSurrogate = /[\ud800-\udbff](?![\udc00-\udfff])|(?<![\ud800-\udbff])[\udc00-\udfff]/;
		const name = duplicateAgentName('a'.repeat(94) + '😀');
		// The review case: 95 code points (96 UTF-16 units) fit, so the emoji stays whole.
		expect(name).toBe('a'.repeat(94) + '😀 copy');
		expect(codePoints(name)).toBe(AGENT_NAME_MAX);
		expect(loneSurrogate.test(name)).toBe(false);
		// One code point too many: the emoji goes whole.
		expect(duplicateAgentName('a'.repeat(95) + '😀')).toBe('a'.repeat(95) + ' copy');
		// A ZWJ family is one character: kept whole or dropped whole.
		const family = '👩\u200d👩\u200d👧';
		expect(duplicateAgentName('a'.repeat(93) + family)).toBe('a'.repeat(93) + ' copy');
		expect(duplicateAgentName('a'.repeat(90) + family)).toBe('a'.repeat(90) + family + ' copy');
		// An all-emoji name of 100 code points.
		const emoji = duplicateAgentName('😀'.repeat(AGENT_NAME_MAX));
		expect(codePoints(emoji)).toBe(AGENT_NAME_MAX);
		expect(loneSurrogate.test(emoji)).toBe(false);
	});
});

describe('duplicateAgentName against existing names', () => {
	it('numbers a copy whose name is taken', () => {
		expect(duplicateAgentName('Scribe', ['Scribe', 'Scribe copy'])).toBe('Scribe copy 2');
		expect(duplicateAgentName('Scribe', ['Scribe copy', 'Scribe copy 2'])).toBe('Scribe copy 3');
	});
});

describe('defaultModelBinding', () => {
	it('pins a Claude alias on the native key', () => {
		expect(defaultModelBinding('sonnet')).toEqual({ __native__: 'sonnet' });
	});
	it('pins a provider default on its own key, never the native one', () => {
		expect(defaultModelBinding('prov:row-1:gpt-5.5')).toEqual({ 'row-1': 'prov:row-1:gpt-5.5' });
		expect(defaultModelBinding('prov:or:meta/llama:free')).toEqual({ or: 'prov:or:meta/llama:free' });
	});
});
