// The actual Automation notice deep-links to Claude in Settings, with every phone Back step.
import { runJourney } from './runner.mjs';
import { expect, gotoApp, openRailPlace, showSidebar } from './lib/app.mjs';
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
   await openRailPlace(page,'Automations');
   const create=page.getByRole('button',{name:'New automation',exact:true}).first();
   const notice=page.getByRole('button',{name:'Open Claude settings',exact:true});
   await notice.or(create).filter({visible:true}).first().waitFor();
   if(!await notice.isVisible()) await create.click();
   await notice.click();
   const target=page.locator('[data-setting-anchor="providers.claudeAccounts"]');
   await target.waitFor({state:'visible',timeout:15000});
   expect(await page.locator('.settings-shell[data-view="detail"]').count()===1,'target detail is not the hidden Settings index');
   expect(await target.isVisible(),'Claude account rows are actually rendered');
   // The phone app's Back is in the bar at the thumb, beside the menu on every page.
   const bar=page.locator(mobileShell ? '.page-dock' : '.topbar');
   const menu=bar.getByRole('button',{name:mobileShell ? 'Open menu' : /^Chats/});
   await mark(`${visit}: Back reaches Providers`);
   await bar.getByRole('button',{name:'Back to Providers',exact:true}).click();
   await page.getByRole('heading',{name:'Providers',exact:true}).waitFor();
   if (!mobileShell) expect(await menu.count()===0,'no jumping global menu on the detail');
   await mark(`${visit}: Back reaches the Settings index`);
   await bar.getByRole('button',{name:'Back to Settings',exact:true}).click();
   await page.getByRole('navigation',{name:'Settings',exact:true}).waitFor();
   expect(await menu.count()===1,'menu is one Back away at the index');
  }
 }
}]});
