// Keyboard, focus and navigation in the real app: Shift+Enter with a suggestion
// menu open is a new line (#1194), Ctrl+N works from the message editor
// (#1202), New chat pressed right after Send never carries the message into the
// new chat (#1077), a send from a chat opened by link survives boot opening
// that chat again (#1350), Ctrl+N works while the app still loads (#1859), and
// browser Back after a sidebar chat switch returns to the previous chat (#953).
import { runJourney } from './runner.mjs';
import {
	SEEDED,
	chatState,
	expect,
	gotoApp,
	holdBootLoad,
	isPhone,
	openFromSidebar,
	openRailPlace,
	showSidebar,
	waitAddress,
	waitChat,
	waitChatOpen
} from './lib/app.mjs';
import { waitForBootReconciled } from './lib/boot.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

/** Read only by the app's own startup, which waits for it before it settles. */
const BOOT_HOLD = { path: '/api/v1/tags', ms: 20_000 };

await runJourney({
	name: 'keyboard-nav',
	allow: [...DEV_INSTANCE_NOISE],
	// The New-chat-after-Send case holds the cold-cache request with page.route,
	// which cannot see API fetches once the product service worker has claimed
	// the page (it did on a hosted phone run, so the send went straight out).
	browser: async () => ({ context: { serviceWorkers: 'block' } }),
	cases: [ {
		// The page takes the keys once init has restored it, not once every boot
		// load has answered: Ctrl+N on a reloaded Settings page was dropped (#1859).
		name: 'new-chat-key-while-the-app-loads',
		throttles: ['fast'],
		async setup({ page, status }) {
			await gotoApp(page, status);
			await showSidebar(page);
			await openRailPlace(page, 'Settings');
			await page.getByRole('navigation', { name: 'Settings', exact: true }).waitFor();
			await holdBootLoad(page, BOOT_HOLD.path, BOOT_HOLD.ms, { releaseOnSignal: true });
			await page.reload({ waitUntil: 'domcontentloaded' });
			await page.getByRole('navigation', { name: 'Settings', exact: true }).waitFor();
			await page.waitForFunction(() => typeof window.__journeyBootHold?.release === 'function'
				&& performance.getEntriesByName('shuffle:boot.init.end').length > 0);
		},
		async act({ page, mark }) {
			await mark('Ctrl+N while a boot load is held');
			await page.keyboard.press('Control+n');
			await waitChat(page, { surface: 'new' }, { timeout: 5000 });
			expect(await page.evaluate(() => window.__journeyBootHold.releasedAt === null), 'the new chat opened while the app was still loading');
			await mark('the load answers');
			await page.evaluate(() => window.__journeyBootHold.release());
			await waitForBootReconciled(page, { timeout: BOOT_HOLD.ms });
			// Boot's last step puts the address right; the new chat must outlast it.
			await waitAddress(page, '');
			await waitChat(page, { surface: 'new', session: 'none', loading: 'false' }, { timeout: 5000 });
		}
	}, {
		name: 'browser-back-after-a-sidebar-switch',
		viewports: ['desktop'],
		throttles: ['fast'],
		async setup({ page, status }) {
			await gotoApp(page, status);
			await openFromSidebar(page, SEEDED.no_project);
			await waitChatOpen(page);
		},
		async act({ page, mark, variant, log }) {
			const chatA = (await chatState(page)).session;
			await mark('open another chat from the sidebar');
			await openFromSidebar(page, SEEDED.worktree);
			await waitChat(page, { surface: 'active', loading: 'false' }, { timeout: 30_000 });
			await page.waitForFunction((a) => document.querySelector('[data-ui-state="chat"]')?.getAttribute('data-ui-session') !== a, chatA);
			await page.waitForTimeout(800);
			const origin = new URL(page.url()).origin;
			if (isPhone(variant)) {
				// The drawer is a Back step of its own: Back closes it and keeps the chat.
				const chatB = (await chatState(page)).session;
				await mark('open the drawer, then browser Back');
				const drawer = await showSidebar(page);
				await page.waitForTimeout(400);
				await page.goBack();
				await drawer.waitFor({ state: 'hidden', timeout: 5000 }).catch(() => {});
				await page.waitForTimeout(400);
				log(`after Back with the drawer open: ${page.url()} ${JSON.stringify(await chatState(page))}`);
				expect(new URL(page.url()).origin === origin, 'Back with the drawer open stays in the app');
				expect(!(await drawer.isVisible()), 'Back closes the drawer');
				const now = (await chatState(page)).session;
				expect(now === chatB, `and keeps the chat open (expected ${chatB}, got ${now})`);
			}
			await mark('browser Back');
			await page.goBack();
			await page.waitForTimeout(800);
			log(`after Back: ${page.url()}`);
			expect(new URL(page.url()).origin === origin, 'Back stays in the app');
			await waitChat(page, { session: chatA, loading: 'false' }, { timeout: 10_000 });
			if (isPhone(variant)) expect(!(await page.getByRole('complementary', { name: 'Chats' }).isVisible()), 'on a phone the drawer stays closed after Back');
		}
	}]
});
