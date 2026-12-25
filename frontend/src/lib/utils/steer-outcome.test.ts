import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';
import { steerOutcome } from './steer-outcome';

/** The engine's own wording, so a change there cannot quietly bring the red "Failed" back. */
function engineText(name: string): string {
	const source = readFileSync(resolve(process.cwd(), '../fluid/fluid/context/steering.py'), 'utf8');
	const body = source.split(`${name} = (`)[1].split('\n)')[0];
	return [...body.matchAll(/"([^"]*)"/g)].map((part) => part[1]).join('');
}

describe('steerOutcome', () => {
	it('recognises the engine results for a skipped and a stopped call', () => {
		expect(steerOutcome(engineText('STEER_SKIP_TEXT'))).toBe('Not run');
		expect(steerOutcome(`${engineText('STEER_CUT_TEXT')}\npartial output`)).toBe('Stopped');
	});

	it('leaves every other result alone', () => {
		expect(steerOutcome(undefined)).toBeNull();
		expect(steerOutcome('Exit code 1')).toBeNull();
		expect(steerOutcome('log: Not run: the user sent a message before this call started.')).toBeNull();
	});
});
