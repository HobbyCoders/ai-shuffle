import {afterEach, describe, expect, it, vi} from 'vitest';
import {cleanup, fireEvent, render, screen, waitFor} from '@testing-library/svelte';
import type {GenerationOption} from '$lib/utils/generation-choice';
const mocks = vi.hoisted(() => ({quote:vi.fn(),providers:vi.fn(),models:vi.fn(),optionFor:vi.fn()}));
vi.mock('$lib/stores/generation-choices.svelte',() => ({generationChoices:{worker:'worker-a',quote:mocks.quote,providers:mocks.providers,models:mocks.models,optionFor:mocks.optionFor}}));
vi.mock('$lib/stores/worker-presence',async () => {const {readable}=await import('svelte/store');return {workerInstalls:readable([])};});
import AutomationGenerationPicker from './AutomationGenerationPicker.svelte';
afterEach(() => {cleanup();vi.clearAllMocks();});
const option: GenerationOption = {source:'fal',account:'test-account',worker:'worker-a',model:'fal-ai/flux/dev',kind:'image',options:{count:1,transparent:false,shape:'square'},verified:true,price:{currency:'USD',unit:'item',amount:'0.02',total:'0.02',status:'estimated'},available:true,schema:{fields:[{name:'count',type:'integer',minimum:1,maximum:4,default:1},{name:'transparent',type:'boolean',default:false},{name:'shape',type:'string',enum:['square','wide'],default:'square'}]}};
type Held = {resolve: (v: unknown) => void; reject: (e: unknown) => void};
describe('automation generation picker',() => {
 it('passes an exact typed choice through the handoff without generating or changing defaults',async () => {
  const onpick=vi.fn(async () => {});
  mocks.quote.mockResolvedValue({ok:true,price:option.price});
  render(AutomationGenerationPicker,{kind:'image',options:[option],onpick});
  await fireEvent.click(screen.getByRole('button',{name:'Advanced'}));
  await fireEvent.click(screen.getByRole('switch',{name:'Transparent'}));
  await fireEvent.change(screen.getByRole('combobox',{name:'Shape'}),{target:{value:'wide'}});
  await waitFor(() => expect(mocks.quote).toHaveBeenCalled());
  await waitFor(() => expect((screen.getByRole('button',{name:'Pin to this job'}) as HTMLButtonElement).disabled).toBe(false));
  await fireEvent.click(screen.getByRole('button',{name:'Pin to this job'}));
  expect(onpick).toHaveBeenCalledWith(expect.objectContaining({account:'test-account',worker:'worker-a',model:'fal-ai/flux/dev',options:{count:1,transparent:true,shape:'wide'}}));
 });
 it('keeps unpriced and unavailable options unselectable, and reports rejected saves',async () => {
  const onpick=vi.fn(async () => {throw new Error('Worker offline');});
  render(AutomationGenerationPicker,{kind:'image',options:[option,{...option,model:'gone',available:false}],onpick});
  const trigger = screen.getByRole('button', { name: 'Source and model' });
  await fireEvent.click(trigger);
  const search = screen.getByRole('textbox', { name: 'Search models' });
  const unavailable = screen.getByRole('option', { name: /gone/i });
  expect(unavailable.getAttribute('aria-disabled')).toBe('true');
  expect(await fireEvent.mouseDown(unavailable)).toBe(false);
  await fireEvent.click(unavailable);
  expect(document.activeElement).toBe(search);
  await fireEvent.keyDown(search, { key: 'Escape' });
  await fireEvent.click(screen.getByRole('button',{name:'Pin to this job'}));
  expect((await screen.findByRole('alert')).textContent).toContain('Worker offline');
 });
 it('pins a model picked from the shared provider and model browser',async () => {
  const onpick=vi.fn(async () => {});
  const kling={...option,model:'fal-ai/kling/v3',options:{shape:'wide'}};
  mocks.quote.mockResolvedValue({ok:true,price:option.price});
  mocks.providers.mockResolvedValue({kind:'image',operation:'text-to-image',operation_label:'Text to image',providers:[{source:'fal',account:'test-account',workers:['worker-a'],available:true,reason:null,native:false,model_count:1}]});
  mocks.models.mockResolvedValue({models:[{...kling,status:'available',name:'Kling v3'}],total:1,offset:0,limit:20,has_more:false});
  mocks.optionFor.mockResolvedValue(kling);
  render(AutomationGenerationPicker,{kind:'image',options:[option],onpick});
  await fireEvent.click(screen.getByRole('button',{name:'All models'}));
  await fireEvent.click(await screen.findByRole('button',{name:/Kling v3/}));
  // The detail lookup checks the model against the operation the providers answer listed it for.
  await waitFor(() => expect(mocks.optionFor).toHaveBeenCalledWith('image',expect.objectContaining({model:'fal-ai/kling/v3'}),'text-to-image'));
  await waitFor(() => expect((screen.getByRole('button',{name:'Pin to this job'}) as HTMLButtonElement).disabled).toBe(false));
  await fireEvent.click(screen.getByRole('button',{name:'Pin to this job'}));
  expect(onpick).toHaveBeenCalledWith(expect.objectContaining({model:'fal-ai/kling/v3',options:{shape:'wide'}}));
 });
 it('never pins the earlier model after the picked one was refused',async () => {
  const onpick=vi.fn(async () => {});
  mocks.providers.mockResolvedValue({kind:'image',operation:'text-to-image',operation_label:'Text to image',providers:[{source:'fal',account:'test-account',workers:['worker-a'],available:true,reason:null,native:false,model_count:1}]});
  mocks.models.mockResolvedValue({models:[{...option,model:'fal-ai/kling/v3',status:'available',name:'Kling v3'}],total:1,offset:0,limit:20,has_more:false});
  mocks.optionFor.mockRejectedValue(new Error('This model needs voice.'));
  render(AutomationGenerationPicker,{kind:'image',options:[option],onpick});
  const pin = () => screen.getByRole('button',{name:'Pin to this job'}) as HTMLButtonElement;
  expect(pin().disabled).toBe(false);
  await fireEvent.click(screen.getByRole('button',{name:'All models'}));
  await fireEvent.click(await screen.findByRole('button',{name:/Kling v3/}));
  expect(await screen.findByText(/Kling v3: This model needs voice\./)).toBeTruthy();
  expect(pin().disabled).toBe(true);
 });
 it('opens a model that needs an input on that field, and has no total before it is filled',async () => {
  const onpick=vi.fn(async () => {});
  const voice={...option,model:'fal-ai/kokoro',options:{},needs:['voice'],price:{...option.price,total:null,status:'unknown' as const},schema:{fields:[{name:'speed',type:'number',default:1},{name:'voice',type:'string',enum:['alice','bob'],required:true}]}};
  let release: (v: unknown) => void = () => {};
  mocks.quote.mockImplementation(() => new Promise((resolve) => (release = resolve)));
  mocks.providers.mockResolvedValue({kind:'audio',operation:'text-to-audio',operation_label:'Text to audio',providers:[{source:'fal',account:'test-account',workers:['worker-a'],available:true,reason:null,native:false,model_count:1}]});
  mocks.models.mockResolvedValue({models:[{...voice,status:'available',name:'Kokoro'}],total:1,offset:0,limit:20,has_more:false});
  mocks.optionFor.mockResolvedValue(voice);
  render(AutomationGenerationPicker,{kind:'audio',options:[option],onpick});
  const pin = () => document.querySelector('.picker-actions button') as HTMLButtonElement;
  await fireEvent.click(screen.getByRole('button',{name:'All models'}));
  await fireEvent.click(await screen.findByRole('button',{name:/Kokoro/}));
  const field = await screen.findByRole('combobox',{name:'Voice (needed)'}) as HTMLSelectElement;
  expect(field.selectedOptions[0].textContent).toBe('Choose one');
  expect(screen.getByText('Fill in Voice under Advanced to see the price and use this model.')).toBeTruthy();
  await new Promise((r) => setTimeout(r,450));
  expect(mocks.quote).not.toHaveBeenCalled();
  expect([...document.querySelectorAll('.picker > .st-note')].map((n) => n.textContent).join(' ')).not.toMatch(/Unknown|\$/);
  expect(screen.queryByRole('alert')).toBeNull();
  expect(pin().disabled).toBe(true);
  await fireEvent.change(field,{target:{value:'bob'}});
  await waitFor(() => expect(mocks.quote).toHaveBeenCalledTimes(1));
  expect(screen.getByText('Checking the price…')).toBeTruthy();
  release({ok:true,price:option.price});
  await waitFor(() => expect(pin().disabled).toBe(false));
  await fireEvent.click(pin());
  expect(onpick).toHaveBeenCalledWith(expect.objectContaining({model:'fal-ai/kokoro',options:{voice:'bob'}}));
 });
 it.each([
  ['a price',(q: Held) => q.resolve({ok:true,price:option.price}),true],
  ['a refusal',(q: Held) => q.resolve({ok:false,error:'These options cannot be priced.'}),false],
  ['an error',(q: Held) => q.reject(new Error('That worker is offline.')),false],
  ['an abort',(q: Held) => q.reject(new DOMException('The operation was aborted.','AbortError')),false],
 ] as const)('a quote that ends in %s after a refused pick leaves its model selectable',async (_name,end,usable) => {
  const held: Held[] = [];
  mocks.quote.mockImplementation(() => new Promise((resolve,reject) => held.push({resolve,reject})));
  mocks.providers.mockResolvedValue({kind:'image',operation:'text-to-image',operation_label:'Text to image',providers:[{source:'fal',account:'test-account',workers:['worker-a'],available:true,reason:null,native:false,model_count:1}]});
  mocks.models.mockResolvedValue({models:[{...option,model:'fal-ai/kling/v3',status:'available',name:'Kling v3'}],total:1,offset:0,limit:20,has_more:false});
  mocks.optionFor.mockRejectedValue(new Error('This model needs voice.'));
  render(AutomationGenerationPicker,{kind:'image',options:[option],onpick:vi.fn(async () => {})});
  const pin = () => screen.getByRole('button',{name:/Pin to this job|Checking price/}) as HTMLButtonElement;
  await fireEvent.click(screen.getByRole('button',{name:'Advanced'}));
  await fireEvent.change(screen.getByRole('combobox',{name:'Shape'}),{target:{value:'wide'}});
  await waitFor(() => expect(held.length).toBe(1));
  await fireEvent.click(screen.getByRole('button',{name:'All models'}));
  await fireEvent.click(await screen.findByRole('button',{name:/Kling v3/}));
  expect(await screen.findByText(/Kling v3: This model needs voice\./)).toBeTruthy();
  end(held[0]);
  await new Promise((r) => setTimeout(r,20));
  expect(pin().disabled).toBe(true);
  await fireEvent.click(screen.getByRole('button',{name:/Source and model/}));
  await fireEvent.click(await screen.findByRole('option',{name:/flux/i}));
  if (usable) await waitFor(() => expect(pin().disabled).toBe(false));
  else {
   await fireEvent.click(await screen.findByRole('button',{name:'Try again'}));
   await waitFor(() => expect(held.length).toBe(2));
   held[1].resolve({ok:true,price:option.price});
   await waitFor(() => expect(pin().disabled).toBe(false));
  }
 });
 it('lets only the newest quote for the same options settle them (edit X, Y, back to X)',async () => {
  const held: Record<string, ((v: unknown) => void)[]> = {};
  mocks.quote.mockImplementation((_k: string, choice: {options: Record<string, unknown>}) =>
   new Promise((resolve) => (held[String(choice.options.shape)] ??= []).push(resolve)));
  render(AutomationGenerationPicker,{kind:'image',options:[option],onpick:vi.fn(async () => {})});
  const pin = () => document.querySelector('.picker-actions button') as HTMLButtonElement;
  await fireEvent.click(screen.getByRole('button',{name:'Advanced'}));
  const shape = screen.getByRole('combobox',{name:'Shape'});
  await fireEvent.change(shape,{target:{value:'wide'}});
  await waitFor(() => expect(held.wide?.length).toBe(1));
  await fireEvent.change(shape,{target:{value:'square'}});
  await fireEvent.change(shape,{target:{value:'wide'}});
  await waitFor(() => expect(held.wide?.length).toBe(2));
  held.wide[0]({ok:true,price:option.price});
  await new Promise((r) => setTimeout(r, 20));
  expect(pin().disabled).toBe(true);
  expect(pin().textContent).toBe('Checking price…');
  held.wide[1]({ok:false,error:'Not this shape.'});
  await waitFor(() => expect(screen.getByText(/Not this shape\./)).toBeTruthy());
  expect(pin().disabled).toBe(true);
 });
});
