import { describe, expect, it } from 'vitest';
import { creditText } from './provider-credit';

describe('remaining provider credits', () => {
 it('prefers account credit to key spending and limits', () => {
  expect(creditText({ balance_remaining: 19.46, usage: 30.54, limit_remaining: 5 }, 'openrouter_account')?.short).toBe('$19.46 left');
 });
 it('labels a restricted key limit, never as the account balance', () => {
  expect(creditText({ usage: 30, limit_remaining: 4 }, 'openrouter')?.detail).toBe('$4.00 left on this key');
  expect(creditText({ usage: 30 }, 'openrouter')).toBeNull();
  expect(creditText({ unlimited: true }, 'openrouter')).toBeNull();
 });
 it.each([0, -1, NaN, Infinity, '12', true, null])('omits invalid/zero extra credits: %s', balance => {
  expect(creditText({ balance }, 'chatgpt')).toBeNull();
 });
 it('keeps an exhausted or overdrawn monetary account visible and flags it', () => {
  expect(creditText({ balance_remaining: 0 }, 'fal')).toMatchObject({ short: '$0.00 left', exhausted: true });
  expect(creditText({ balance_remaining: -2.5 }, 'openrouter_account')).toMatchObject({ short: '-$2.50 left', exhausted: true });
  expect(creditText({ balance_remaining: -2.5 }, 'kimi')).toMatchObject({ detail: '-$2.50 left', exhausted: true });
  expect(creditText({ balance_remaining: 0.01 }, 'fal')?.exhausted).toBe(false);
  expect(creditText({ limit_remaining: 0 }, 'openrouter')).toMatchObject({ short: '$0.00 left on this key', exhausted: true });
 });
});
