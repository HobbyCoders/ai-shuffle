import { describe, expect, it } from 'vitest';
import { ENTRIES, MODULES, validateEntries } from './registry';
import { CATEGORY_IDS, type SettingEntry } from './types';

describe('settings registry', () => {
	it('has no problems: unique ids, labels, valid categories, short hints', () => {
		expect(validateEntries(ENTRIES)).toEqual([]);
	});

	it('has a module for every category and each module only holds its own entries', () => {
		for (const id of CATEGORY_IDS) {
			expect(MODULES[id]).toBeDefined();
			for (const entry of MODULES[id].entries) expect(entry.category).toBe(id);
		}
	});

	describe('validateEntries', () => {
		const ok: SettingEntry = { id: 'voice.cues', category: 'voice', section: 'Dictation', label: 'Sound cues' };

		it('flags duplicates, wrong prefixes, missing labels and long hints', () => {
			const problems = validateEntries([
				ok,
				{ ...ok },
				{ ...ok, id: 'general.cues' },
				{ ...ok, id: 'voice.nolabel', label: ' ' },
				{ ...ok, id: 'voice.long', hint: 'one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen' },
				{ ...ok, id: 'voice.caps', label: 'SOUND CUES' },
				{ ...ok, id: 'voice.tab', tab: 'Usage' },
				{ ...ok, id: 'nowhere.x', category: 'nowhere' as never }
			]);
			expect(problems.join('\n')).toMatch(/voice\.cues: duplicate id/);
			expect(problems.join('\n')).toMatch(/general\.cues: id must start with "voice\."/);
			expect(problems.join('\n')).toMatch(/voice\.nolabel: missing label/);
			expect(problems.join('\n')).toMatch(/voice\.long: hint .* over 14 words/);
			expect(problems.join('\n')).toMatch(/voice\.caps: label is all caps/);
			expect(problems.join('\n')).toMatch(/voice\.tab: tab without item/);
			expect(problems.join('\n')).toMatch(/nowhere\.x: unknown category/);
		});
	});
});
