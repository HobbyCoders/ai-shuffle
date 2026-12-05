import { describe, it, expect } from 'vitest';
import {
	normalizeModel,
	isPresetModel
} from './models';

describe('normalizeModel — flipped legacy map + pass-through', () => {
	it('maps legacy full model IDs to the shorthand alias', () => {
		expect(normalizeModel('claude-haiku-5-5')).toBe('haiku');
			expect(normalizeModel('claude-haiku-4-5')).toBe('claude-haiku-4-5');
		expect(normalizeModel('claude-sonnet-4-6')).toBe('sonnet');
		expect(normalizeModel('claude-opus-4-6')).toBe('opus');
		expect(normalizeModel('claude-opus-4-7')).toBe('opus');
		expect(normalizeModel('claude-opus-4-8')).toBe('opus');
	});

	it('strips a stored legacy [1m] suffix down to the base slug', () => {
		// The suffix was a retired opt-in toggle; persisted profiles still hold it.
		expect(normalizeModel('opus[1m]')).toBe('opus');
		expect(normalizeModel('sonnet[1m]')).toBe('sonnet');
		expect(normalizeModel('fable[1m]')).toBe('fable');
		expect(normalizeModel('claude-opus-4-8[1m]')).toBe('opus');
		expect(normalizeModel('claude-sonnet-4-6[1m]')).toBe('sonnet');
		expect(normalizeModel('my-model[1m]')).toBe('my-model');
	});

	it('passes unknown custom strings through unchanged', () => {
		expect(normalizeModel('claude-sonnet-4-5')).toBe('claude-sonnet-4-5');
		expect(normalizeModel('some-future-model')).toBe('some-future-model');
	});

	it('leaves shorthand presets as-is and empties inherit', () => {
		expect(normalizeModel('sonnet')).toBe('sonnet');
		expect(normalizeModel('')).toBe('');
		expect(normalizeModel(null)).toBe('');
	});
});

describe('preset detection and Claude context windows', () => {
	it('treats legacy [1m] ids as presets, not custom', () => {
		expect(isPresetModel('opus')).toBe(true);
		expect(isPresetModel('opus[1m]')).toBe(true);
		expect(isPresetModel('fable')).toBe(true);
		expect(isPresetModel('claude-opus-4-8[1m]')).toBe(true);
		expect(isPresetModel('totally-custom')).toBe(false);
		expect(isPresetModel('')).toBe(false);
	});
});
