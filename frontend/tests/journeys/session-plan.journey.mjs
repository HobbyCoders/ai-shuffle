// Real native/delegated Plan handlers write canonical state. No display-field seeding.
import { fakeAiTag, runJourney } from './runner.mjs';
import { PROJECT, api, expect, openNewChat, openPopup, pick, pickAccess, settleServiceWorker, typeAndSend, waitChat, waitTurnSettled } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

const plans = page => page.getByRole('region', { name: 'Session plan' });
const revision = (page, n) => page.locator(`[aria-label="Session plan"][data-plan-revision="${n}"]`);
const planModel = (status, delegated) => delegated ? 'sonnet' : `prov:${status.seed.provider_id}:${status.seed.model}`;

async function setupChat(ctx, delegated = false) {
 await openNewChat(ctx, { project: PROJECT });
 await settleServiceWorker(ctx.page, ctx.status);
 const hero = await openNewChat(ctx, { project: PROJECT });
 if (delegated) {
  const menu = ctx.page.getByRole('menu', { name: 'Agent selection' });
  await pick(hero.getByRole('button', { name: /^Agent:/ }), menu,
   menu.getByRole('button', { name: 'Dev (Claude Code)', exact: true }),
   hero.getByRole('button', { name: 'Agent: Dev (Claude Code)' }));
 }
 await pickAccess(ctx.page, 'Bypass');
 // Agent selection doesn't change the model binding. A previous journey can
 // leave a saved composer model on this worker, even in a fresh browser context.
 const { page, status } = ctx;
 const model = planModel(status, delegated);
 const picker = page.getByRole('dialog', { name: 'Choose model' });
 await openPopup(page.getByRole('button', { name: /^Model: / }).filter({ visible: true }), picker);
 await picker.getByRole('option').and(picker.locator(`[data-value="${model}"]`)).click();
 if (await picker.isVisible()) await page.keyboard.press('Escape');
 await picker.waitFor({ state: 'hidden' });
}

async function produce(page, variant, script) {
 const feed = page.waitForRequest(r => /\/sessions\/[^/]+\/events(?:\?|$)/.test(r.url()));
 await typeAndSend(page, `Exercise structured planning ${fakeAiTag(variant, script)}`);
 const id = (await feed).url().match(/\/sessions\/([^/]+)\/events/)[1];
 await waitTurnSettled(page, { messagesAtLeast: 4 });
 return id;
}

async function readPlan(page, id) {
 const response = await page.request.get(new URL(`/api/v1/sessions/${id}/plan`, page.url()).href);
 expect(response.ok(), 'canonical projection is readable');
 return (await response.json()).plan;
}

async function diagnosticEvents(page, id) {
 return page.evaluate(async id => {
  const feed = new EventSource(`/api/v1/sessions/${id}/events?from_seq=0`);
  const out = [];
  let timer;
  try {
   return await new Promise((resolve, reject) => {
    timer = setTimeout(() => reject(new Error('Timed out waiting for caught_up in session event replay')), 3000);
    feed.addEventListener('error', () => reject(new Error('Session event replay ended or failed before caught_up')));
    // The replay boundary is a named SSE event, not a type in its JSON data.
    feed.addEventListener('caught_up', () => resolve(out));
    for (const type of ['tool.use', 'tool.result', 'plan.updated', 'turn.aborted']) {
     feed.addEventListener(type, event => {
      try { out.push(JSON.parse(event.data)); }
      catch (error) { reject(error); }
     });
    }
   });
  } finally {
   clearTimeout(timer);
   feed.close();
  }
 }, id);
}

function planCase(delegated) {
 return {
  name: delegated ? 'delegated-plan' : 'native-plan',
  setup: ctx => setupChat(ctx, delegated),
  async act({ page, status, variant, mark, log }) {
   await mark('produce plan');
   const id = await produce(page, variant, delegated ? 'plan-delegated' : 'plan');
   const state = await readPlan(page, id);
   const { model, provider_id: provider } = await api(page, 'GET', `/sessions/${id}`);
   const events = await diagnosticEvents(page, id);
   log(`session ${id}: model=${model}, provider=${provider}, plan revision=${state.revision}`);
   if (state.revision !== 1) log(`unexpected producer state: ${JSON.stringify(events).slice(0, 6000)}`);
   expect(state.revision === 1, `real handler persisted revision one (got ${state.revision})`);
   expect(model === planModel(status, delegated) && provider === (delegated ? null : status.seed.provider_id),
    'the session saved the model and provider chosen for this leg');
   const calls = events.filter(e => e.type === 'tool.use' && (delegated
    ? e.name === 'mcp__fluid_bundled__Plan'
    : e.name === 'run_python' && e.input?.code?.includes('from tools.Plan import Plan')));
   expect(calls.length === 2, `the ${delegated ? 'delegated MCP' : 'native code-mode'} surface ran both Plan calls`);
   if (delegated) expect(calls[0].input.action === 'update' && calls[1].input.action === 'get', 'delegated Plan updates then reads');
   for (const call of calls) {
    expect(events.some(e => e.type === 'tool.result' && e.tool_use_id === call.tool_use_id && e.is_error === false),
     `${call.name} returned a successful result for ${call.tool_use_id}`);
   }
   log(`successful Plan calls: ${calls.map(call => call.name).join(', ')}`);
   const plan = plans(page).last();
   await plan.waitFor({ timeout: 8000 });
   await mark('expand plan');
   if (variant.viewport === 'desktop') {
    await plan.getByRole('button', { name: /Expand plan/ }).focus();
    await page.keyboard.press('Enter');
   } else await plan.getByRole('button', { name: /Expand plan/ }).click();
   await plan.getByTestId('plan-goal-full').getByText('Prove session-owned planning', { exact: false }).waitFor();
   await plan.getByText('No real provider credential in private dev copy', { exact: true }).waitFor();
   expect((await plan.innerText()).includes('Model-reported · not independently verified'), 'status provenance stays explicit');
   expect(await plan.locator('[data-plan-task]').count() === 3, 'all produced tasks appear once');
   await mark('collapse plan');
   await plan.getByRole('button', { name: /Collapse plan/ }).click();
   expect(await plan.getByRole('list').count() === 0, 'collapsed plan hides task details');
   await mark('reload durable snapshot');
   await page.reload({ waitUntil: 'domcontentloaded' });
   await page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))));
   await mark('page reloaded');
   await waitChat(page, { surface: 'active', loading: 'false', messagesAtLeast: 4 });
   await plan.waitFor({ timeout: 15000 });
   expect(await plans(page).count() === 1, 'cold replay has one immutable snapshot');
   await plan.getByRole('button', { name: /Expand plan/ }).click();
   await plan.getByText('Snapshot · plan 1 · revision 1', { exact: true }).waitFor();
   await plan.getByText('No real provider credential in private dev copy', { exact: true }).waitFor();
  }
 };
}

await runJourney({
 name: 'session-plan',
 cases: [{ ...planCase(false), viewports: ['desktop'], throttles: ['fast'] }, { ...planCase(true), viewports: ['desktop'], throttles: ['fast'] }],
 allow: [...DEV_INSTANCE_NOISE]
});
