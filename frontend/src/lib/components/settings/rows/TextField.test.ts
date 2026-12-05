import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import TextField from './TextField.svelte';
afterEach(cleanup);
describe('TextField form keyboard paths', () => {
 it('preserves the real path while its resting display keeps the last segment', async () => {
  const path = '/workspace/a-very-long-project/location/final-directory';
  render(TextField, { value: path, label: 'Path', pathDisplay: true, mono: true });
  const field = screen.getByRole('textbox', { name: 'Path' }) as HTMLInputElement;
  expect(field.value).toBe(path);
  expect(document.querySelector('.path-rest .tail')?.textContent).toBe('/final-directory');
  expect(document.querySelector('.path-text')?.getAttribute('title')).toBe(path);
  await fireEvent.focus(field);
  expect(field.value).toBe(path);
 });
 it('keeps default Enter/blur commits deduplicated', async () => {
  const onchange = vi.fn(); render(TextField, { value: 'Before', label: 'Name', onchange });
  const field = screen.getByRole('textbox', { name: 'Name' });
  await fireEvent.focus(field); await fireEvent.input(field, { target: { value: 'After' } });
  await fireEvent.keyDown(field, { key: 'Enter' }); await fireEvent.blur(field);
  expect(onchange).toHaveBeenCalledExactlyOnceWith('After');
 });
 it('lets an explicit-save form handle Enter and Escape without a second commit', async () => {
  const onchange = vi.fn(); const onkeydown = vi.fn((e: KeyboardEvent) => e.preventDefault());
  render(TextField, { value: 'Before', label: 'Name', onchange, onkeydown });
  const field = screen.getByRole('textbox', { name: 'Name' });
  await fireEvent.focus(field); await fireEvent.input(field, { target: { value: 'After' } });
  await fireEvent.keyDown(field, { key: 'Enter' }); await fireEvent.keyDown(field, { key: 'Escape' });
  expect(onkeydown).toHaveBeenCalledTimes(2); expect(onchange).not.toHaveBeenCalled();
 });
});
