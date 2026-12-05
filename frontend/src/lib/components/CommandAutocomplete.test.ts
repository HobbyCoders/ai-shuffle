import {afterEach, expect, it, vi} from 'vitest';
import { cleanup, render, screen, waitFor } from '@testing-library/svelte';
import CommandAutocomplete from './CommandAutocomplete.svelte';
afterEach(()=>{cleanup();vi.unstubAllGlobals()});
const item=(name:string,type='sdk_builtin')=>({name,display:`/${name}`,description:`${name} command`,type});
const response=(commands:any[])=>({ok:true,json:async()=>({commands})});
it('requests selected model and discards a late menu from the previous selection',async()=>{
 let first!:(value:any)=>void;
 const fetch=vi.fn().mockImplementationOnce(()=>new Promise(resolve=>first=resolve)).mockResolvedValueOnce(response([item('custom-task','custom')]));
 vi.stubGlobal('fetch',fetch);
 const {rerender}=render(CommandAutocomplete,{inputValue:'/',visible:true,projectId:'project',sessionId:'session',profileId:'agent',model:'sonnet',mode:'code',onSelect:vi.fn(),onClose:vi.fn()});
 await waitFor(()=>expect(fetch).toHaveBeenCalledTimes(1));
 await rerender({model:'gpt-test'});
 await waitFor(()=>expect(screen.getByText('/custom-task')).toBeTruthy());
 expect(String(fetch.mock.calls[1][0])).toContain('model=gpt-test');
 expect(String(fetch.mock.calls[1][0])).toContain('profile_id=agent');
 expect(fetch.mock.calls[0][1].signal.aborted).toBe(true);
 first(response([item('compact')]));
 await Promise.resolve(); await Promise.resolve();
 expect(screen.queryByText('/compact')).toBeNull();
 expect(screen.getByText('/custom-task')).toBeTruthy();
});
it('clears the old commands when the replacement request is forbidden',async()=>{
 vi.stubGlobal('fetch',vi.fn().mockResolvedValueOnce(response([item('compact')])).mockResolvedValueOnce({ok:false,status:403}));
 const {rerender}=render(CommandAutocomplete,{inputValue:'/',visible:true,projectId:'mine',model:'sonnet',onSelect:vi.fn(),onClose:vi.fn()});
 await waitFor(()=>expect(screen.getByText('/compact')).toBeTruthy());
 await rerender({projectId:'denied'});
 await waitFor(()=>expect(screen.queryByText('/compact')).toBeNull());
});
it('filters locally without another request or losing surviving row identity', async () => {
 const fetch=vi.fn().mockResolvedValue(response([item('alpha','skill'),item('beta','custom')]));
 vi.stubGlobal('fetch',fetch);
 const {rerender}=render(CommandAutocomplete,{inputValue:'/',visible:true,onSelect:vi.fn(),onClose:vi.fn()});
 await waitFor(()=>expect(screen.getByText('/alpha')).toBeTruthy());
 const row=screen.getByText('/alpha').closest('[role="option"]');
 await rerender({inputValue:'/alp'});
 expect(screen.getByRole('option')).toBe(row);
 expect(fetch).toHaveBeenCalledTimes(1);
});
it('reloads when the selected agent settings change without leaking the old catalog', async () => {
 let refresh!:(value:any)=>void;
 const fetch=vi.fn().mockResolvedValueOnce(response([item('user-skill','skill')]))
  .mockImplementationOnce(()=>new Promise(resolve=>refresh=resolve));
 vi.stubGlobal('fetch',fetch);
 const {rerender}=render(CommandAutocomplete,{inputValue:'/',visible:true,profileId:'agent',settingsKey:'all',onSelect:vi.fn(),onClose:vi.fn()});
 await waitFor(()=>expect(screen.getByText('/user-skill')).toBeTruthy());
 await rerender({settingsKey:'project-only'});
 expect(screen.queryByText('/user-skill')).toBeNull();
 await waitFor(()=>expect(fetch).toHaveBeenCalledTimes(2));
 expect(String(fetch.mock.calls[1][0])).not.toContain('project-only');
 refresh(response([item('project-skill','skill')]));
 await waitFor(()=>expect(screen.getByText('/project-skill')).toBeTruthy());
});
it('treats Shift+Enter as a new line: closes without selecting or sending (#1194)', async () => {
 vi.stubGlobal('fetch',vi.fn().mockResolvedValue(response([item('compact')])));
 const onSelect=vi.fn(), onClose=vi.fn();
 const {component}=render(CommandAutocomplete,{inputValue:'/compact',visible:true,onSelect,onClose});
 await waitFor(()=>expect(screen.getAllByRole('option')).toHaveLength(1));
 const shiftEnter=new KeyboardEvent('keydown',{key:'Enter',shiftKey:true,cancelable:true});
 expect(component.handleKeyDown(shiftEnter)).toBe(false);
 expect(shiftEnter.defaultPrevented).toBe(false);
 expect(onSelect).not.toHaveBeenCalled();
 expect(onClose).toHaveBeenCalledTimes(1);
 // Plain Enter still selects and submits; Tab still selects without submitting.
 const enter=new KeyboardEvent('keydown',{key:'Enter',cancelable:true});
 expect(component.handleKeyDown(enter)).toBe(true);
 expect(enter.defaultPrevented).toBe(true);
 expect(onSelect).toHaveBeenLastCalledWith(expect.objectContaining({name:'compact'}),true);
 expect(component.handleKeyDown(new KeyboardEvent('keydown',{key:'Tab',cancelable:true}))).toBe(true);
 expect(onSelect).toHaveBeenLastCalledWith(expect.objectContaining({name:'compact'}));
 expect(onSelect.mock.calls[1]).toHaveLength(1);
});
