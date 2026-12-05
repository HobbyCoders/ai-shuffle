/**
 * The work-log row has room for one short string, so these pin which argument
 * each tool contributes — the identifying one, not merely the first present.
 */
import { describe, it, expect } from 'vitest';
import { liveToolLabel } from './tool-preview';

describe('live tool labels and state', () => {
	it('names command programs without exposing the full command', () => {
		expect(liveToolLabel('Bash', { command: 'pnpm test -- --run' })).toBe('Running pnpm');
		expect(liveToolLabel('Bash', { command: 'sudo -u web env NODE_ENV=test npm run build' })).toBe('Running npm');
		expect(liveToolLabel('Bash', undefined, '{"command":"git status --short"'))
			.toBe('Running git');
	});
});
