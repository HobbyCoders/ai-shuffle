/** The app positions live-edge followers itself. Native anchoring must not
 * remember a composer's temporary clamp and restore it when Stop adds rows.
 * The strict stop-holds-the-reader journey measures the actual painted row. */
import { expect, it } from 'vitest';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { restingOnNotSentRows } from '../../utils/not-sent-hold';
import { isReaderScrollUp, nextStickToBottom } from '../../stores/session/auto-scroll';

const source = readFileSync(resolve(process.cwd(), 'src/lib/components/chat/MessageArea.svelte'), 'utf8');
const binding = source.match(/style:overflow-anchor=\{([^}]+)\}/)?.[1];

const followStart = source.indexOf('function followGrowthNow() {');
const followBody = source.slice(followStart, source.indexOf('async function pinBelowCurrentReserve()', followStart));
const stopped = { role: 'user', metadata: { not_sent: true } };
const fresh = { role: 'user', metadata: {} };

function followWrites(options: Record<string, unknown>) {
	const env = { following: true, anchor: null, error: null, selected: false, messages: [stopped], last: 3279, scrolling: false, streaming: true, ...options };
	return new Function('restingOnNotSentRows', 'isReaderScrollUp', 'nextStickToBottom', 'env', `
		const containerRef = { scrollTop: 3279, clientHeight: 641 }, tailSpacerRef = {};
		const shouldAutoScroll = env.following, currentTurnAnchorId = env.anchor, selectionBlocksNavigation = env.selected;
		const notSentHold = { messages: env.messages }, $activeSession = { error: env.error, isStreaming: env.streaming };
		const renderedFollowEnd = () => 4156;
		const resolveAnchoredRevealDelta = (top, height, end) => Math.max(0, end - top - height);
		const windowShifting = false, pendingScrollToBottom = false, lastKnownScrollTop = env.last;
		const clampToRestore = null;
		let lastScrollMetrics = { scrollTop: env.last, scrollHeight: 4180, clientHeight: 641 };
		const readerIsScrolling = () => env.scrolling;
		const readScrollMetrics = () => ({ scrollTop: 3279, scrollHeight: 4180, clientHeight: 641 });
		let readerMoved = false;
		const disengageAutoScroll = () => { writes.push(readerMoved ? 'released' : 'released unseen'); };
		const writes = [], setProgrammaticScrollTop = value => writes.push(value);
		${followBody}
		followGrowthNow();
		return writes;
	`)(restingOnNotSentRows, isReaderScrollUp, nextStickToBottom, env);
}

it.each([
	['stopped follower', {}, []],
	['stopped current-turn anchor', { anchor: 'turn' }, []],
	['visible error follow', { error: 'API Error: 500' }, [3515]],
	['fresh stream after older Not-sent history', { messages: [stopped, fresh] }, [3515]],
	['ordinary live growth', { messages: [fresh] }, [3515]],
	['scrolled-up reader', { following: false, messages: [fresh] }, []],
	['reader whose jump up has not reached a scroll event', { messages: [fresh], last: 3539, scrolling: true }, ['released']],
	['reader moved up without input in a chat at rest', { messages: [fresh], last: 3539, streaming: false }, ['released']],
	['view a fold moved up while a turn runs, at the same height', { messages: [fresh], last: 3539 }, [3515]],
	['native text selection', { selected: true, messages: [fresh] }, []]
] as const)('gives automatic overflow ownership to the %s', (_name, options, expected) => {
	expect(followWrites(options)).toEqual(expected);
});
