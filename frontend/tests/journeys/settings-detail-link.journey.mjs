// The actual Automation notice deep-links to Claude in Settings, with every phone Back step.
import { runJourney } from './runner.mjs';
import { expect, gotoApp, openPlace, showSidebar } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';
const mobileShell = process.argv.includes('--mobile-shell');
await runJourney({ name: 'settings-detail-link', allow: DEV_INSTANCE_NOISE, cases: [{
 name: mobileShell ? 'native-cold-and-retained-target' : 'cold-and-retained-target',
 viewports: ['phone'],
 throttles: ['fast'],
 async setup({page,status}) {
  if (mobileShell) { await gotoApp(page,status,'/mobile/'); expect(new URL(page.url()).pathname === '/mobile/', 'real mobile bundle'); }
  else await gotoApp(page,status);
 },
 async act({page,mark}) {
  for (const visit of ['cold','retained']) {
   await mark(`${visit}: to the chat list`);
   await showSidebar(page);
   await mark(`${visit} Settings target from an Automation detail`);
   await openPlace(page,'Automations');
   const create=page.getByRole('button',{name:'New automation',exact:true}).first();
   const notice=page.getByRole('button',{name:'Open Claude settings',exact:true});
   await notice.or(create).filter({visible:true}).first().waitFor();
   if(!await notice.isVisible()) await create.click();
   await notice.click();
   const target=page.locator('[data-setting-anchor="providers.claudeAccounts"]');
   await target.waitFor({state:'visible',timeout:15000});
   expect(await page.locator('.settings-shell[data-view="detail"]').count()===1,'target detail is not the hidden Settings index');
   expect(await target.isVisible(),'Claude account rows are actually rendered');
   // Back is in the bar at the thumb in the phone app, and above the title in a
   // narrow window. The menu is on every page, beside Back or in the panel's pill.
   const bar=page.locator(mobileShell ? '.page-dock' : '.st-back-row').filter({visible:true});
   const menu=page.locator(mobileShell ? '.page-dock' : '[data-panel-control]').getByRole('button',{name:'Open menu',exact:true});
   const menuAt=async()=>JSON.stringify(await menu.boundingBox());
   const place=await menuAt();
   await mark(`${visit}: Back reaches Providers`);
   await bar.getByRole('button',{name:'Back to Providers',exact:true}).click();
   await page.getByRole('heading',{name:'Providers',exact:true}).waitFor();
   if (!mobileShell) expect(await menuAt()===place,'the menu does not jump on the detail');
   await mark(`${visit}: Back reaches the Settings index`);
   await bar.getByRole('button',{name:'Back to Settings',exact:true}).click();
   await page.getByRole('navigation',{name:'Settings',exact:true}).waitFor();
   expect(await menu.count()===1,'the menu is there at the index');
   if (!mobileShell) expect(await menuAt()===place,'the menu does not jump at the index');
  }
 }
}]});
