import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
const api = vi.hoisted(() => ({ summary:vi.fn(), providers:vi.fn(), export:vi.fn(), costs:vi.fn(async():Promise<unknown[]>=>[]), trends:vi.fn(async():Promise<unknown[]>=>[]), top:vi.fn(async():Promise<unknown[]>=>[]) }));
vi.mock('$lib/api/client', () => ({
 getAnalyticsSummary:api.summary, getCostBreakdown:api.costs, getUsageTrends:api.trends, getTopSessions:api.top, getProviderBreakdown:api.providers, exportAnalyticsCSV:api.export
}));
/** `n` daily points ending today (the card's end date is today's UTC date). */
function trendDays(n: number) {
 const end = Date.parse(new Date().toISOString().slice(0, 10));
 return Array.from({ length: n }, (_, i) => ({ date: new Date(end - (n - 1 - i) * 864e5).toISOString().slice(0, 10), input_tokens: 1000, output_tokens: 100, cost: i === n - 1 ? 2.9 : 1 + (i % 3), estimated: i === 1 }));
}
const SUMMARY = {total_cost:1.25,total_input_tokens:100,total_output_tokens:25,session_count:3,average_cost_per_session:1.25/3,estimated_query_count:1};
import StatsCard from './StatsCard.svelte';
import { platform } from '$lib/stores/platform.svelte';
import { page } from '$app/state';
beforeEach(() => { vi.stubGlobal('matchMedia', () => ({ matches: window.innerWidth <= 600, addEventListener() {}, removeEventListener() {} })); vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} }); platform.set('desktop'); page.state = {}; Object.defineProperty(window, 'innerWidth', { value: 1440, configurable: true }); });
afterEach(() => { cleanup(); vi.clearAllMocks(); api.costs.mockResolvedValue([]); api.trends.mockResolvedValue([]); api.top.mockResolvedValue([]); platform.set('desktop'); vi.unstubAllGlobals(); });
describe('Stats shared view', () => {
 it('marks where a Jump to landed when nothing can scroll (#1220)', async () => {
  api.summary.mockResolvedValue(null); api.providers.mockRejectedValue(new Error('offline'));
  Element.prototype.scrollIntoView = vi.fn();
  const view = render(StatsCard);
  await screen.findByText('Provider breakdown unavailable');
  const row = screen.getAllByText('Usage by provider')[0].closest('[role="option"], button') as HTMLElement;
  await fireEvent.click(row);
  await waitFor(() => expect(view.container.querySelector('.stats-jumped')).toBeTruthy());
 });
 it('does not mistake missing prices for free profiles or zero spend', async () => {
  api.summary.mockResolvedValue({...SUMMARY, total_cost:0});
  api.providers.mockResolvedValue([{key:'m',name:'M',billing:'api',total_cost_usd:0,total_tokens_in:5,total_tokens_out:1,cache_read_tokens:0,inferred_query_count:0,query_count:1,unpriced_query_count:1,cost_status:'unknown'}]);
  api.costs.mockResolvedValue([{name:'Unknown rates',cost:0,turns:1,unpriced:1}, {name:'Free and unknown',cost:0,turns:2,unpriced:1}]);
  const view = render(StatsCard);
  await screen.findByText('Spend unavailable without prices');
  expect([...view.container.querySelectorAll('.brk-cost')].map(e => e.textContent?.replace(/\s+/g, ' ').trim())).toEqual(['Unpriced', '$0.00 +1 unpriced']);
  expect(screen.getByText('Chat ranking unavailable without prices')).toBeTruthy();
 });
 it('keeps a profile name, its estimate mark and its missing prices as separate parts of the row', async () => {
  api.summary.mockResolvedValue(SUMMARY); api.providers.mockResolvedValue([]);
  api.costs.mockResolvedValue([{name:'Writer',cost:12345.6,turns:4500,unpriced:1200,estimated:true}]);
  const view = render(StatsCard);
  await screen.findByText('Writer');
  const text = (selector: string) => view.container.querySelector(`.brk-row ${selector}`)?.textContent?.trim();
  expect(text('.brk-label')).toBe('Writer');
  expect(text('.row-tags')).toBe('Estimated');
  expect(text('.brk-val')).toBe('$12,345.60');
  expect(text('.row-note')).toBe('+1,200 unpriced');
 });
 it('uses the entire profile breakdown if the provider request fails', async () => {
  api.summary.mockResolvedValue({...SUMMARY, total_cost:0});
  api.providers.mockRejectedValue(new Error('offline'));
  api.costs.mockResolvedValue([{name:'Free',cost:0,turns:1,unpriced:0}, {name:'Missing',cost:0,turns:3,unpriced:3}]);
  const view = render(StatsCard);
  await screen.findByText('Provider breakdown unavailable');
  expect(view.container.querySelector('.bignum')?.textContent).toBe('Unpriced');
  expect([...view.container.querySelectorAll('.brk-val')].map(e => e.textContent)).toEqual(['$0.00','Unpriced']);
  for (const text of ['3 turns have no price', 'Missing prices in this period',
   'Spend unavailable without prices', 'Chat ranking unavailable without prices']) {
   expect(screen.getByText(text)).toBeTruthy();
  }
 });
 it('shows unavailable provider data separately from zero usage', async () => {
  api.summary.mockResolvedValue(null); api.providers.mockRejectedValue(new Error('offline'));
  render(StatsCard);
  expect(await screen.findByText('Provider breakdown unavailable')).toBeTruthy();
  expect(screen.getByText('No chat costs in this range')).toBeTruthy();
  expect(screen.getAllByText('$0.00')).toHaveLength(2);
 });
 it('draws one bar per day of the range, with zero days in the gaps and today last', async () => {
  // The API returns only days with usage: three of the 31, and not today.
  const sparse = trendDays(31).filter((_, i) => i === 0 || i === 10 || i === 20);
  api.summary.mockResolvedValue(SUMMARY); api.providers.mockResolvedValue([]); api.trends.mockResolvedValue(sparse);
  const view = render(StatsCard);
  const group = await screen.findByRole('group', { name: /^Daily spend/ });
  const cols = [...group.querySelectorAll<HTMLButtonElement>('.chart-col')];
  expect(cols).toHaveLength(31);
  const heights = cols.map(c => (c.querySelector('.chart-bar') as HTMLElement).style.height);
  expect(heights.filter(h => h !== '0%')).toHaveLength(3);
  expect(cols.at(-1)?.classList.contains('today')).toBe(true);
  expect(cols.at(-1)?.getAttribute('aria-label')).toMatch(/^Today, .+: \$0\.00$/);
  expect([...view.container.querySelectorAll('.chart-x span')].map(e => e.textContent).at(-1)).toBe('Today');
 });
});
