import { beforeEach, describe, expect, it, vi } from 'vitest';
import { api } from './client';
import { updateSpendingLimits } from './spending-limits';

vi.mock('./client', () => ({ api: { get: vi.fn(), patch: vi.fn() } }));
beforeEach(() => vi.clearAllMocks());

describe('owner spending limits', () => {
    it('preserves explicit confirmation when disabling the cap', async () => {
        const patch = { spend_limit_enabled: false, confirm_spend_limit_off: true };
        await updateSpendingLimits(patch);
        expect(api.patch).toHaveBeenCalledWith('/owner/limits', patch);
    });
});
