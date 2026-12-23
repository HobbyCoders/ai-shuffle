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
 calls.get.mockResolvedValue({configured:true,environment_managed:true});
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
it('offers no address to register where Google would refuse it', async () => {
 calls.get.mockResolvedValue({configured:true,environment_managed:false,client_id:'client',redirect_uri:'',suggested_redirect_uri:'http://app.example/cb'});
 const page = render(GoogleConnection, { onConnected: vi.fn() });
 await page.findByRole('button',{name:'Connect with Google'});
 expect(page.queryByText('redirect_uri_mismatch')).toBeNull();
});
