import { render, fireEvent } from '@testing-library/svelte';
import { describe, expect, it } from 'vitest';
import PlanDisplay from './PlanDisplay.svelte';

const plan = {
 version: 1, generation: 2, revision: 7,
 goal: 'Ship the careful fix', done_when: 'The running app demonstrates the intended behavior',
 tasks: [
  { id: 'inspect', title: 'Inspect behavior', status: 'completed', depends_on: [], evidence: ['Observed the native producer'], references: ['run:123'] },
  { id: 'build', title: 'Build the fix', status: 'in_progress', depends_on: ['inspect'], evidence: [], references: [] },
  { id: 'verify', title: 'Verify on device', status: 'blocked', blocked_reason: 'Device is offline', depends_on: ['build'], evidence: [], references: [] },
  { id: 'later', title: 'Publish the update', status: 'pending', depends_on: [], evidence: [], references: [] },
  { id: 'skip', title: 'Superseded experiment', status: 'cancelled', depends_on: [], evidence: [], references: [] }
 ]
};

describe('PlanDisplay', () => {
 it('does not report cancelled work as successful completion', async () => {
  const { getByRole, getByText, queryByText, container } = render(PlanDisplay, { props: { plan: { ...plan, tasks: [plan.tasks[4]] } } });
  expect(container.querySelector('.plan-count')?.textContent).toBe('0/1');
  expect(container.querySelector('[data-testid="plan-status-done"]')).toBeNull();
  await fireEvent.click(getByRole('button', { name: /Expand plan/ }));
  expect(getByText('1 cancelled')).toBeTruthy();
  expect(queryByText('All steps completed')).toBeNull();
 });

 it('hides uninitialized state and renders malformed data as unavailable, never as completion', () => {
  const empty = render(PlanDisplay, { props: { plan: { ...plan, revision: 0, goal: '', done_when: '', tasks: [] } } });
  expect(empty.queryByRole('region')).toBeNull();
  empty.unmount();
  const invalid = render(PlanDisplay, { props: { plan: { ...plan, tasks: [{ title: 'Not a task' }] } } });
  expect(invalid.getByText('Plan details unavailable. Reload the chat to try again.')).toBeTruthy();
 });

 it('renders model strings as text, not HTML or executable links', async () => {
  const { getByRole, getByText, container } = render(PlanDisplay, { props: { plan: { ...plan, goal: '<script>bad()</script>', tasks: [] } } });
  expect(getByText('<script>bad()</script>')).toBeTruthy();
  await fireEvent.click(getByRole('button', { name: /Expand plan/ }));
  expect(container.querySelector('script')).toBeNull();
 });
});
