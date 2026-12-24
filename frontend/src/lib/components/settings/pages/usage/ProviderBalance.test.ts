import { afterEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import ProviderBalance from './ProviderBalance.svelte';

const mocks = vi.hoisted(() => ({ get: vi.fn(), save: vi.fn(), remove: vi.fn(),  }));
vi.mock('$lib/api/provider-balances', () => ({
 balancePath: (id: string) => `/model-providers/${encodeURIComponent(id)}/balance-access`,
 getProviderBalance: mocks.get, saveProviderBalance: mocks.save,
 removeProviderBalance: mocks.remove
}));
const status = { configured: true, source: 'xAI Management API', fetched_at: Date.now(), fresh_until: Date.now() + 600_000,
 status: 'fresh', needs_reauth: false, credits: { balance_remaining: 12.34 } };
afterEach(() => { cleanup(); vi.useRealTimers(); vi.resetAllMocks(); vi.unstubAllGlobals(); });

it('shows xAI credit and fetched time; writes but never reads the management key', async () => {
 mocks.get.mockResolvedValue(status); mocks.save.mockResolvedValue(status);
 render(ProviderBalance, { providerId: 'p1' });
 await screen.findByText('$12.34');
 expect(screen.getByText('Read just now')).toBeTruthy();
 expect(document.body.textContent).not.toMatch(/unofficial/i);
 expect(document.querySelector('input')).toBeNull(); // A saved key is never an empty field.
 await fireEvent.click(screen.getByRole('button', { name: 'Replace' }));
 const input = screen.getByLabelText('New management key') as HTMLInputElement;
 expect(input.type).toBe('password');
 await fireEvent.input(input, { target: { value: 'management-test-only' } });
 await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
 await waitFor(() => expect(mocks.save).toHaveBeenCalledWith('p1', 'management-test-only'));
 await waitFor(() => expect(document.querySelector('input')).toBeNull());
});
it('a refused save clears the typed management key and says why', async () => {
 mocks.get.mockResolvedValue({ ...status, configured: false, credits: null, fetched_at: null, status: 'unavailable' });
 mocks.save.mockRejectedValue(new Error('Enter a key without whitespace'));
 render(ProviderBalance, { providerId: 'p1' });
 const input = await screen.findByLabelText('Management key') as HTMLInputElement;
 expect(screen.getByText('Not connected')).toBeTruthy();
 expect(screen.getByRole('link', { name: /Open xAI console/ })).toBeTruthy();
 await fireEvent.input(input, { target: { value: 'management test' } });
 await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
 expect((await screen.findByRole('alert')).textContent).toBe('Enter a key without whitespace');
 await waitFor(() => expect(input.value).toBe(''));
});
it('clears the management key as it is sent, before the save answers', async () => {
 mocks.get.mockResolvedValue({ ...status, configured: false, credits: null });
 mocks.save.mockReturnValue(new Promise(() => {}));
 render(ProviderBalance, { providerId: 'p1' });
 const input = await screen.findByLabelText('Management key') as HTMLInputElement;
 await fireEvent.input(input, { target: { value: 'management-test-only' } });
 await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
 expect(mocks.save).toHaveBeenCalledWith('p1', 'management-test-only');
 await waitFor(() => expect(input.value).toBe(''));
});
it.each(['answers', 'fails'])('a read sent before the key was saved changes nothing when it %s late', async (how) => {
 let late!: { resolve: (v: unknown) => void; reject: (e: Error) => void };
 const none = { ...status, configured: false, credits: null };
 mocks.get.mockResolvedValueOnce(none).mockReturnValueOnce(new Promise((resolve, reject) => { late = { resolve, reject }; })).mockResolvedValue(status);
 mocks.save.mockResolvedValue(status);
 render(ProviderBalance, { providerId: 'p1' });
 const input = await screen.findByLabelText('Management key');
 await fireEvent.click(screen.getByRole('button', { name: 'Refresh balance' }));
 await fireEvent.input(input, { target: { value: 'management-test-only' } });
 await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
 await screen.findByText('$12.34');
 if (how === 'answers') late.resolve(none); else late.reject(new Error('Late failure'));
 await new Promise((r) => setTimeout(r, 0));
 expect(screen.getByText('$12.34')).toBeTruthy();
 expect(screen.queryByText('Late failure')).toBeNull();
});
it.each([
 ['succeeds', 'after'], ['is refused', 'after'], ['succeeds', 'before'], ['is refused', 'before']
])('a key still being saved when the page was left shows its outcome once on return, when it %s %s that', async (how, when) => {
 let settle!: { resolve: (v: unknown) => void; reject: (e: Error) => void };
 mocks.get.mockResolvedValue({ ...status, configured: false, credits: null });
 mocks.save.mockReturnValue(new Promise((resolve, reject) => { settle = { resolve, reject }; }));
 const answer = async () => {
  if (how === 'succeeds') { mocks.get.mockResolvedValue(status); settle.resolve(status); } else settle.reject(new Error('Refused key'));
  await new Promise((r) => setTimeout(r, 0));
 };
 const page = render(ProviderBalance, { providerId: 'p1' });
 await fireEvent.input(await screen.findByLabelText('Management key'), { target: { value: 'management-test-only' } });
 await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
 page.unmount();
 if (when === 'before') await answer();
 const back = render(ProviderBalance, { providerId: 'p1' });
 if (when === 'after') { await screen.findByText('Not connected'); await answer(); }
 if (how === 'succeeds') await screen.findByText('$12.34');
 else expect((await screen.findByRole('alert')).textContent).toBe('Refused key');
 expect((screen.getByRole('button', { name: 'Refresh balance' }) as HTMLButtonElement).disabled).toBe(false);
 back.unmount();
 render(ProviderBalance, { providerId: 'p1' });
 await screen.findByText(how === 'succeeds' ? '$12.34' : 'Not connected');
 await new Promise((r) => setTimeout(r, 0));
 expect(screen.queryByRole('alert')).toBeNull();
});
it('a key saved on return replaces the refusal of the one before it', async () => {
 const none = { ...status, configured: false, credits: null };
 let refuse!: (e: Error) => void, late!: (v: unknown) => void;
 mocks.get.mockResolvedValue(none);
 mocks.save.mockReturnValueOnce(new Promise((_, reject) => { refuse = reject; })).mockResolvedValue(status);
 const enterKey = async () => {
  await fireEvent.input(await screen.findByLabelText('Management key'), { target: { value: 'management-test-only' } });
  await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
 };
 const page = render(ProviderBalance, { providerId: 'p1' });
 await enterKey();
 page.unmount();
 render(ProviderBalance, { providerId: 'p1' });
 await screen.findByText('Not connected');
 mocks.get.mockReturnValueOnce(new Promise((r) => { late = r; })).mockResolvedValue(status);
 refuse(new Error('Refused key'));
 await new Promise((r) => setTimeout(r, 0)); // The read that goes with the refusal is on its way.
 await enterKey();
 await screen.findByText('$12.34');
 late(none);
 await new Promise((r) => setTimeout(r, 0));
 expect(screen.getByText('$12.34')).toBeTruthy();
 expect(screen.queryByRole('alert')).toBeNull();
});
it('a refusal shown on return outlasts later balance reads, until the next key change', async () => {
 vi.useFakeTimers();
 const none = { ...status, configured: false, credits: null };
 let refuse!: (e: Error) => void;
 mocks.get.mockResolvedValue(none);
 mocks.save.mockReturnValueOnce(new Promise((_, reject) => { refuse = reject; })).mockReturnValue(new Promise(() => {}));
 const enterKey = async () => {
  await fireEvent.input(screen.getByLabelText('Management key'), { target: { value: 'management-test-only' } });
  await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
 };
 const page = render(ProviderBalance, { providerId: 'p1' });
 await vi.advanceTimersByTimeAsync(0);
 await enterKey();
 page.unmount();
 refuse(new Error('Refused key'));
 await vi.advanceTimersByTimeAsync(0);
 mocks.get.mockResolvedValue({ ...none, refreshing: true });
 render(ProviderBalance, { providerId: 'p1' });
 await vi.advanceTimersByTimeAsync(0);
 expect(screen.getByRole('alert').textContent).toBe('Refused key');
 mocks.get.mockClear().mockResolvedValue(none);
 await vi.advanceTimersByTimeAsync(1000);
 expect(mocks.get).toHaveBeenCalledTimes(1); // the automatic re-read
 expect(screen.getByRole('alert').textContent).toBe('Refused key');
 await fireEvent.click(screen.getByRole('button', { name: 'Refresh balance' }));
 await vi.advanceTimersByTimeAsync(0);
 expect(mocks.get).toHaveBeenCalledTimes(2);
 expect(screen.getByRole('alert').textContent).toBe('Refused key');
 await enterKey();
 expect(screen.queryByRole('alert')).toBeNull();
});
it('a refused replacement key leaves the balance the saved key reads, and stays up when that is read again', async () => {
 vi.useFakeTimers();
 mocks.get.mockResolvedValue({ ...status, fetched_at: Date.now(), fresh_until: Date.now() + 30_000 });
 mocks.save.mockRejectedValue(new Error('Refused key'));
 render(ProviderBalance, { providerId: 'p1' });
 await vi.advanceTimersByTimeAsync(0);
 await fireEvent.click(screen.getByRole('button', { name: 'Replace' }));
 await fireEvent.input(screen.getByLabelText('New management key'), { target: { value: 'management-test-only' } });
 await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
 await vi.advanceTimersByTimeAsync(0);
 expect(screen.getByRole('alert').textContent).toBe('Refused key');
 expect(screen.getByText('$12.34')).toBeTruthy();
 mocks.get.mockResolvedValue({ ...status, fetched_at: Date.now(), fresh_until: Date.now() + 600_000, credits: { balance_remaining: 11 } });
 await vi.advanceTimersByTimeAsync(70_000);
 expect(screen.getByText('$11.00')).toBeTruthy();
 expect(screen.getByRole('alert').textContent).toBe('Refused key');
});
it.each([
 ['is pending', 'Replace', { ...status, credits: null, fetched_at: null, fresh_until: null, status: 'pending' }, 'Unavailable'],
 ['fails', 'Replace', new Error('Offline'), 'Unavailable'],
 ['finds no key', 'Disconnect balance', { ...status, configured: false, credits: null }, 'Not connected']
])('a failed key change can still have been saved: the old amount goes when the next read %s (%s)', async (_, button, next, shown) => {
 const failure = 'Key saved. Reconnect the network founder and save again.';
 mocks.get.mockResolvedValueOnce(status);
 if (next instanceof Error) mocks.get.mockRejectedValue(next); else mocks.get.mockResolvedValue(next);
 mocks.save.mockRejectedValue(new Error(failure)); mocks.remove.mockRejectedValue(new Error(failure));
 render(ProviderBalance, { providerId: 'p1' });
 await screen.findByText('$12.34');
 await fireEvent.click(screen.getByRole('button', { name: button }));
 if (button === 'Replace') {
  await fireEvent.input(screen.getByLabelText('New management key'), { target: { value: 'management-test-only' } });
  await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
 }
 await screen.findByText(shown);
 expect(screen.queryByText('$12.34')).toBeNull();
 expect(screen.getByText(failure)).toBeTruthy();
 expect(mocks.get).toHaveBeenCalledTimes(2);
});
it('refused xAI management access hides the stale amount and asks for a replacement key', async () => {
 mocks.get.mockResolvedValue({ ...status, credits: null, needs_reauth: true, status: 'unavailable' });
 render(ProviderBalance, { providerId: 'p1' });
 await screen.findByText(/xAI refused the management key/);
 expect(screen.queryByText('$12.34')).toBeNull();
 expect(screen.getByRole('button', { name: 'Replace' })).toBeTruthy();
});
it('names the API key when that is the one xAI refused', async () => {
 mocks.get.mockResolvedValue({ ...status, credits: null, needs_reauth: true, last_error_scope: 'inference', status: 'unavailable' });
 render(ProviderBalance, { providerId: 'p1' });
 await screen.findByText(/xAI refused the API key/);
 expect(screen.queryByText(/Create a management key/)).toBeNull();
});
it('reads the balance again when the reading expires while the page stays open', async () => {
 vi.useFakeTimers();
 const start = Date.now();
 mocks.get.mockImplementation(async () => ({ ...status, fetched_at: Date.now(), fresh_until: Date.now() + 600_000,
  credits: { balance_remaining: Date.now() - start < 600_000 ? 12.34 : 11 } }));
 render(ProviderBalance, { providerId: 'p1' });
 await vi.advanceTimersByTimeAsync(590_000);
 expect(screen.getByText('$12.34')).toBeTruthy();
 expect(mocks.get).toHaveBeenCalledTimes(1);
 await vi.advanceTimersByTimeAsync(30_000);
 expect(screen.getByText('$11.00')).toBeTruthy();
 expect(mocks.get).toHaveBeenCalledTimes(2);
});
it('says how old an expired reading is and tries again at most once a minute', async () => {
 vi.useFakeTimers();
 mocks.get.mockResolvedValue({ ...status, credits: null, status: 'stale', fetched_at: Date.now() - 26 * 60_000, fresh_until: Date.now() - 16 * 60_000 });
 render(ProviderBalance, { providerId: 'p1' });
 await vi.advanceTimersByTimeAsync(0);
 expect(screen.getByText('Unavailable')).toBeTruthy();
 expect(screen.getByText('Last read 26m ago')).toBeTruthy();
 expect(document.body.textContent).not.toMatch(/fresh/);
 await vi.advanceTimersByTimeAsync(50_000);
 expect(mocks.get).toHaveBeenCalledTimes(1);
 await vi.advanceTimersByTimeAsync(10_000);
 expect(mocks.get).toHaveBeenCalledTimes(2);
});
it.each([{ configured: false }, { needs_reauth: true }])('never re-reads on its own when a key is needed: %j', async (patch) => {
 vi.useFakeTimers();
 mocks.get.mockResolvedValue({ ...status, credits: null, ...patch });
 render(ProviderBalance, { providerId: 'p1' });
 await vi.advanceTimersByTimeAsync(30 * 60_000);
 expect(mocks.get).toHaveBeenCalledTimes(1);
});
it('xAI provides management-key controls, cycle spend and limit, not OpenAI sign-in', async () => {
 mocks.get.mockResolvedValue({ ...status, source: 'xAI Management API', credits: { balance_remaining: 0, spend_month: 3, spending_limit: 200 } });
 mocks.remove.mockResolvedValue({ ...status, configured: false, credits: null });
 render(ProviderBalance, { providerId: 'x1' });
 await screen.findByText('$0.00');
 expect(screen.getByText('$3.00')).toBeTruthy();
 expect(screen.getByText('$200.00')).toBeTruthy();
 expect(screen.getByRole('button', { name: 'Replace' })).toBeTruthy();
 expect(screen.queryByRole('button', { name: 'Sign in to OpenAI Platform' })).toBeNull();
 await fireEvent.click(screen.getByRole('button', { name: 'Disconnect balance' }));
 await waitFor(() => expect(mocks.remove).toHaveBeenCalledWith('x1'));
});
it.each([
 [-2.5, '-$2.50', true],
 [0, '$0.00', true],
 [12.4, '$12.40', false]
])('xAI remaining %s reads %s, in the warning colour: %s; spend and limit stay neutral (#1583)', async (raw, text, danger) => {
 mocks.get.mockResolvedValue({ ...status, credits: { balance_remaining: raw, spend_month: -1, spending_limit: 200 } });
 render(ProviderBalance, { providerId: 'x1' });
 const remaining = await screen.findByText(text, { selector: '.st-val' });
 expect(remaining.classList.contains('danger')).toBe(danger);
 expect(screen.getByText('-$1.00').classList.contains('danger')).toBe(false);
 for (const v of document.querySelectorAll('.st-val')) if (v !== remaining) expect(v.classList.contains('danger')).toBe(false);
 expect(document.body.textContent).not.toContain('$-');
});
it.each([
 { last_error_kind: 'network_error' },
 { needs_reauth: true },
 { fresh_until: Date.now() - 1 },
 { status: 'stale' },
])('suppresses non-current credit even when the response retains an amount: %j', async (patch) => {
 mocks.get.mockResolvedValue({ ...status, ...patch });
 render(ProviderBalance, { providerId: 'p1' });
 await screen.findByText('Unavailable');
 expect(screen.queryByText('$12.34')).toBeNull();
});
