/** Actual sidebar clicks (on the phone, from its home screen), or cached dispatch. */
import { arm, snapshot, waitUsable } from './chat-journeys.mjs';

export async function switchJourney(p, id, { sidebar = true } = {}) {
	if (sidebar) {
		if (p.platform === 'mobile') {
			const back = p.page.locator('.tb-home');
			if (await back.isVisible()) await back.click();
		}
		const row = p.page.locator(`[data-session-card="${id}"] .scard`);
		await row.waitFor({ state: 'visible', timeout: 10000 });
		await arm(p, 'switch');
		await row.click();
	} else {
		await arm(p, 'return');
		await p.page.evaluate((id) => window.dispatchEvent(new CustomEvent('open-session', {
			detail: { sessionId: id }
		})), id);
	}
	await waitUsable(p);
	return snapshot(p);
}
