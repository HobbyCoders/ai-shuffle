/**
 * The transcript is a `role="log"` live region. While a reply streams it must
 * be marked busy, or screen readers announce every streamed token. Mounting
 * MessageArea pulls in the whole session graph, so this pins the markup.
 */
import { describe, it, expect } from 'vitest';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';

const source = readFileSync(resolve(process.cwd(), 'src/lib/components/chat/MessageArea.svelte'), 'utf8');

/**
 * A failed turn (provider 500, rate limit, a cut stream) shows the chat's error
 * banner. It used to be a bare `<div>` with an unlabelled "×" about 10px wide:
 * screen readers neither announced the error nor named its dismiss control,
 * and a phone could barely hit it (found by the provider-errors journey).
 */
describe('MessageArea error banner', () => {
	const banner = source.slice(source.indexOf('{#snippet errorBanner('), source.indexOf('{/snippet}', source.indexOf('{#snippet errorBanner(')));
	const css = source.slice(source.indexOf('<style>'));

	it('leaves Stop following the failure, not its banner (#1341)', () => {
		// A banner that stepped aside for its turn's Error row still owns the held
		// queue slot; keying these on the banner let Stop's rows push that slot
		// down on phone (long-cli-error-stop journey).
		const follow = source.slice(source.indexOf('function followGrowthNow()'), source.indexOf('async function pinBelowCurrentReserve()'));
		expect(follow).toContain('restingOnNotSentRows(notSentHold.messages) && !$activeSession.error) return;');
		const stay = source.slice(source.indexOf('async function stayWhereNotSentRowsLeftTheReader()'), source.indexOf('const notSentRowsArrival'));
		expect(stay).toContain('if ($activeSession.error && shouldAutoScroll && !pendingScrollToBottom)');
		expect(`${follow}${stay}`).not.toContain('bannerError');
	});
});
