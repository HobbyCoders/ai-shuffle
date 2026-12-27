/**
 * usage-target — session → owning-install resolution.
 *
 * Exercises the pure `resolveTargetInstance` resolver that decides which
 * install's usage bucket the widget should show:
 *   1. an active session → the row's `instance_id` (null = local/self);
 *   2. a new chat → the worker picked in "Runs on", else self (null);
 *   3. row not found → self (null), unless the chat is known to run elsewhere.
 */
import { describe, expect, it } from 'vitest';
import { UNLISTED_OWNER, resolveTargetDeviceName, resolveTargetInstance } from './usage-target';

type Active = Parameters<typeof resolveTargetInstance>[0];
type Rows = Parameters<typeof resolveTargetInstance>[1];

const active = (over: Partial<Active> = {}): Active => ({
	sessionId: null,
	deviceIntent: null,
	...over,
});

describe('resolveTargetInstance', () => {
	it('returns null for a local session (row has no instance_id)', () => {
		const rows: Rows = [{ id: 's1', instance_id: null }];
		expect(resolveTargetInstance(active({ sessionId: 's1' }), rows)).toBeNull();
	});

	it('is self for a new local chat', () => {
		expect(resolveTargetInstance(active(), [])).toBeNull();
	});

	it('is the worker picked in "Runs on" while a new chat is unsent, and only then', () => {
		const deviceIntent = { id: 'studio', name: 'Studio' };
		expect(resolveTargetInstance(active({ deviceIntent }), [])).toBe('studio');
		expect(resolveTargetDeviceName(active({ deviceIntent }), [])).toBe('Studio');
		const rows = [{ id: 's1', instance_id: null, device_name: null }];
		expect(resolveTargetInstance(active({ sessionId: 's1', deviceIntent }), rows)).toBeNull();
	});

	it('never takes a chat known to run elsewhere for a local one while its row is missing', () => {
		const sent = active({ sessionId: 'just-sent', isRemote: true, ownerDeviceName: 'Studio' });
		expect(resolveTargetInstance(sent, [])).toBe(UNLISTED_OWNER);
		expect(resolveTargetDeviceName(sent, [])).toBe('Studio');
		expect(resolveTargetInstance(active({ sessionId: 'just-sent', isRemote: false }), [])).toBeNull();
	});

	it('stays the other worker while a sent chat has no id yet and its pick is already spent', () => {
		const messages = [{}] as Active['messages'];
		const sending = active({ isRemote: true, ownerDeviceName: 'Studio', messages });
		expect(resolveTargetInstance(sending, [])).toBe(UNLISTED_OWNER);
		expect(resolveTargetDeviceName(sending, [])).toBe('Studio');
		// A refused first send gives its draft back: nothing is on its way any more.
		expect(resolveTargetInstance({ ...sending, messages: [] }, [])).toBeNull();
		expect(resolveTargetInstance({ ...sending, isRemote: false }, [])).toBeNull();
	});

	it('names a network session by its owner device, whatever its instance_id says', () => {
		// On a worker network a mirrored row's instance_id is null and a handed-off
		// one can still name the install it came from; the owner device decides.
		const rows: Rows = [
			{ id: 'mirrored', instance_id: null, owner_device_id: 'dev_unraid' },
			{ id: 'handed-off', instance_id: 'ai-shuffle-unraid', owner_device_id: 'dev_desktopworker' },
			{ id: 'legacy', instance_id: 'worker', owner_device_id: null },
		];
		expect(resolveTargetInstance(active({ sessionId: 'mirrored' }), rows)).toBe('dev_unraid');
		expect(resolveTargetInstance(active({ sessionId: 'handed-off' }), rows)).toBe('dev_desktopworker');
		expect(resolveTargetInstance(active({ sessionId: 'legacy' }), rows)).toBe('worker');
	});

	it('reads the owning device name for the unreported state', () => {
		const rows = [{ id: 's1', device_name: 'ServerWorker' }];
		expect(resolveTargetDeviceName(active({ sessionId: 's1' }), rows)).toBe('ServerWorker');
		expect(resolveTargetDeviceName(active(), rows)).toBeNull();
	});
});
