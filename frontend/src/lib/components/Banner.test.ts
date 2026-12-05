import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import BannerHost from './BannerHost.svelte';
import { notifications, notify } from '$lib/stores/notifications';
vi.mock('$lib/api/client', () => ({api: {post:vi.fn(() => Promise.resolve({}))}}));
vi.mock('$lib/stores/auth.svelte', () => ({auth:{current:{status:{authenticated:false}}}}));
afterEach(() => {cleanup(); for (const n of notifications.current.live) notify.dismissLive(n.id); notify.clearAll();});
describe('shared banner controls', () => {
 it('hosts only explicit banners, runs their actions and removes them', async () => {
  const action = vi.fn();
  notify.success('Saved to bell');
  notify.banner('Update available',{severity:'info',action:{label:'Refresh',onClick:action}});
  render(BannerHost);
  expect(screen.queryByText('Saved to bell')).toBeNull();
  await fireEvent.click(screen.getByRole('button',{name:'Refresh'}));
  expect(action).toHaveBeenCalledOnce();
  expect(screen.queryByText('Update available')).toBeNull();
 });
});
