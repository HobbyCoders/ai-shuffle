import { afterEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render } from '@testing-library/svelte';
const calls = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn(), post: vi.fn() }));
vi.mock('$lib/api/client', () => ({ api: calls }));
import GoogleConnection from './GoogleConnection.svelte';
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.clearAllMocks(); });
it('keeps account connection separate from administrator credentials', async () => {
 calls.get.mockResolvedValue({configured:true,environment_managed:false,client_id:'client',redirect_uri:'http://localhost/callback'});
 const page = render(GoogleConnection, { onConnected: vi.fn() });
 expect(await page.findByRole('button',{name:'Connect with Google'})).toBeTruthy();
 expect(page.queryByLabelText('Google client secret')).toBeNull();
 await fireEvent.click(page.getByRole('button',{name:'Google app setup (administrator)'}));
 expect(page.getByLabelText('Google client secret').getAttribute('type')).toBe('password');
});
it('reports a blocked popup before starting OAuth', async () => {
 calls.get.mockResolvedValue({configured:true,environment_managed:true,redirect_uri:'http://localhost/callback'});
 vi.spyOn(window,'open').mockReturnValue(null);
 const page = render(GoogleConnection, { onConnected: vi.fn() });
 await fireEvent.click(await page.findByRole('button',{name:'Connect with Google'}));
 expect(page.getByRole('alert').textContent).toContain('Allow pop-ups');
 expect(calls.post).not.toHaveBeenCalled();
});
it('shows the return address of the address the app is open at, before and inside setup', async () => {
 const address = 'https://app.example/api/v1/connectors/oauth/google/callback';
 calls.get.mockResolvedValue({configured:true,environment_managed:false,client_id:'client',redirect_uri:address,suggested_redirect_uri:address});
 calls.put.mockResolvedValue({configured:true});
 const page = render(GoogleConnection, { onConnected: vi.fn() });
 expect(await page.findByText(address)).toBeTruthy();
 await fireEvent.click(page.getByRole('button',{name:'Google app setup (administrator)'}));
 await fireEvent.input(page.getByLabelText('Google client secret'),{target:{value:'secret'}});
 await fireEvent.click(page.getByRole('button',{name:'Save Google app settings'}));
 expect(calls.put).toHaveBeenCalledWith('/connectors/oauth/google/app',{client_id:'client',client_secret:'secret',redirect_uri:address});
});
it('offers no address, sign-in or save where Google would refuse the address', async () => {
 calls.get.mockResolvedValue({configured:true,environment_managed:false,client_id:'client',redirect_uri:'',suggested_redirect_uri:'http://app.example/cb'});
 const page = render(GoogleConnection, { onConnected: vi.fn() });
 const connect = await page.findByRole('button',{name:'Connect with Google'}) as HTMLButtonElement;
 expect(connect.disabled).toBe(true);
 expect(page.getByText(/open AI Shuffle at its HTTPS address/)).toBeTruthy();
 expect(page.queryByText('redirect_uri_mismatch')).toBeNull();
 await fireEvent.click(page.getByRole('button',{name:'Google app setup (administrator)'}));
 await fireEvent.input(page.getByLabelText('Google client secret'),{target:{value:'secret'}});
 expect(page.queryByLabelText('Authorized redirect URI')).toBeNull();
 expect(page.container.textContent).not.toContain('http://app.example');
 expect((page.getByRole('button',{name:'Save Google app settings'}) as HTMLButtonElement).disabled).toBe(true);
});
it('a desktop sign-in that finishes in the browser after its window was closed still counts', async () => {
 vi.useFakeTimers({ shouldAdvanceTime: true });
 try {
  let outcome: object | null = null;
  calls.get.mockImplementation(async (path: string) => path.includes('/result') ? {result:outcome}
   : {configured:true,environment_managed:true,redirect_uri:'http://127.0.0.1:8000/callback'});
  calls.post.mockResolvedValue({authorization_url:'/api/desktop',flow_id:'flow-1',desktop:true});
  const popup = {closed:false,close:vi.fn(),location:{href:''}};
  vi.spyOn(window,'open').mockReturnValue(popup as unknown as Window);
  const onConnected = vi.fn();
  const page = render(GoogleConnection, { onConnected });
  await fireEvent.click(await page.findByRole('button',{name:'Connect with Google'}));
  await vi.advanceTimersByTimeAsync(2000);
  expect(page.getByRole('button',{name:'Waiting for Google…'})).toBeTruthy();
  popup.closed = true;
  await vi.advanceTimersByTimeAsync(2000);
  expect(page.getByRole('status').textContent).toContain('still signing in');
  expect((page.getByRole('button',{name:'Connect with Google'}) as HTMLButtonElement).disabled).toBe(false);
  expect(onConnected).not.toHaveBeenCalled();
  outcome = {connector_id:'c1',error:null};
  await vi.advanceTimersByTimeAsync(2000);
  expect(onConnected).toHaveBeenCalledOnce();
  expect(calls.get).toHaveBeenCalledWith('/connectors/oauth/google/result?state=flow-1');
 } finally { vi.useRealTimers(); }
});
