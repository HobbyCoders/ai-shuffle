/**
 * The composer's circle rules: Talk turns into Send and Stop follows while work
 * runs; the phone keeps the mic beside one circle.
 */
import { afterEach, describe, expect, it } from 'vitest';
import { ARRIVAL_GUARD_MS, composerCircles, DOUBLE_PRESS_MS, createArrivalGuard, createPressTracker, phoneRow, phoneSeats, phoneTextBeside, RELEASE_TO_CLICK_MS, type RowButton } from './composer-wrap';

const idle = { callAvailable: true, hasContent: false, working: false, busy: false };

describe('composerCircles (Talk turns into Send)', () => {
	it('shows Talk while there is nothing to send and a call can start', () => {
		expect(composerCircles(idle)).toEqual(['talk']);
	});

	it('turns Talk into Send once there is sendable content', () => {
		expect(composerCircles({ ...idle, hasContent: true })).toEqual(['send']);
	});

	it('falls back to the resting Send where no call can start', () => {
		expect(composerCircles({ ...idle, callAvailable: false })).toEqual(['send']);
	});

	it('keeps Talk and adds Stop as the last circle while work runs with no draft', () => {
		expect(composerCircles({ ...idle, working: true })).toEqual(['talk', 'stop']);
	});

	it('shows Send then Stop while work runs with a draft (Send queues it)', () => {
		expect(composerCircles({ ...idle, working: true, hasContent: true })).toEqual(['send', 'stop']);
	});

	it('gives the slot to the spinner while a worktree is created or a send waits', () => {
		expect(composerCircles({ ...idle, busy: true })).toEqual(['busy']);
		expect(composerCircles({ ...idle, busy: true, hasContent: true, working: true })).toEqual(['busy']);
	});
});

describe('phoneRow: the mic, then one circle', () => {
	const row = (patch: Partial<Parameters<typeof phoneRow>[0]>) => phoneRow({ ...idle, ...patch });

	it('turns the one circle from Talk to Send to Stop beside the mic', () => {
		expect(row({})).toEqual(['mic', 'talk']);
		expect(row({ hasContent: true })).toEqual(['mic', 'send']);
		expect(row({ working: true })).toEqual(['mic', 'stop']);
		expect(row({ busy: true, hasContent: true })).toEqual(['mic', 'busy']);
	});

	it('keeps the mic beside Send while a draft can be queued: Stop stands left of both', () => {
		expect(row({ working: true, hasContent: true })).toEqual(['stop', 'mic', 'send']);
	});

	it('has the mic in one seat, second from the right, in every state', () => {
		for (const callAvailable of [true, false]) for (const hasContent of [true, false]) for (const working of [true, false]) for (const busy of [true, false]) {
			expect(row({ callAvailable, hasContent, working, busy }).at(-2)).toBe('mic');
		}
	});
});

describe('phoneTextBeside: where the phone writes a draft', () => {
	const TWO = 88;
	const THREE = 132;
	// A box is the screen less 10 px at each side.
	const at = (screen: number, buttons: number, words: number, was: { beside: boolean; draft: boolean; plain?: boolean } = { beside: true, draft: true }) =>
		phoneTextBeside({ area: screen - 20, buttons, words, plain: true, ...was });

	it('keeps at least 100 px for the text, or puts it above the buttons', () => {
		expect(at(320, TWO, 30)).toBe(true);
		expect(at(320, THREE, 30)).toBe(false);
		expect(at(360, THREE, 30)).toBe(true);
		expect(at(360, THREE, 101)).toBe(false);
		expect(at(390, THREE, 130)).toBe(true);
	});

	it('does not flip back and forth at the edge: a draft that went up stays up', () => {
		const up = { beside: false, draft: true };
		// 174 px of room beside mic and Send at 390 px, 130 with Stop there too.
		expect(at(390, TWO, 175)).toBe(false);
		expect(at(390, TWO, 173, up)).toBe(false);
		expect(at(390, THREE, 131)).toBe(false);
		expect(at(390, THREE, 129, up)).toBe(false);
		// Work that ends and starts again leaves it where it is.
		expect(at(390, THREE, 150)).toBe(false);
		expect(at(390, TWO, 150, up)).toBe(false);
	});

	it('gives a new line or a file its own room, however short the words', () => {
		expect(at(390, TWO, 30, { beside: true, draft: true, plain: false })).toBe(false);
	});

	it('comes down when the draft is gone', () => {
		expect(at(320, TWO, 96, { beside: false, draft: false })).toBe(true);
	});
});

describe('createArrivalGuard on the phone', () => {
	let clock = 0;
	afterEach(() => { clock = 0; });
	const at = (g: ReturnType<typeof createArrivalGuard>, time: number, row: RowButton[], typing = false) => {
		clock = time;
		g.update(phoneSeats(row), false, typing);
	};
	const working = () => {
		const g = createArrivalGuard(() => clock);
		at(g, 0, ['mic', 'stop']);
		return g;
	};

	it('holds back Send where Stop was when words arrive by themselves (dictation, an upload)', () => {
		const g = working();
		at(g, 1000, ['stop', 'mic', 'send']);
		expect(g.ignores('send', 1100)).toBe(true);
		expect(g.ignores('send', 1000 + ARRIVAL_GUARD_MS)).toBe(false);
		// The mic did not move, so it answers at once.
		expect(g.ignores('mic', 1100)).toBe(false);
	});

	it('never holds back Send from someone who typed the words', () => {
		const g = working();
		at(g, 1000, ['stop', 'mic', 'send'], true);
		expect(g.ignores('send', 1050)).toBe(false);
	});

	it('holds back Send where Talk was when words arrive by themselves', () => {
		const g = createArrivalGuard(() => clock);
		at(g, 0, ['mic', 'talk']);
		at(g, 1000, ['mic', 'send']);
		expect(g.ignores('send', 1100)).toBe(true);
		expect(g.ignores('send', 1000 + ARRIVAL_GUARD_MS)).toBe(false);
	});

	it('holds back Stop under the second tap on a Send that was typed and sent at once', () => {
		const g = working();
		at(g, 5000, ['stop', 'mic', 'send'], true);
		expect(g.ignores('send', 5150)).toBe(false);
		at(g, 5160, ['mic', 'stop']);
		expect(g.ignores('stop', 5300)).toBe(true);
		expect(g.ignores('stop', 5160 + ARRIVAL_GUARD_MS)).toBe(false);
	});

	it('holds back Stop where the text was, and where Send was', () => {
		const g = working();
		at(g, 1000, ['stop', 'mic', 'send'], true);
		expect(g.ignores('stop', 1100)).toBe(true);
		expect(g.ignores('stop', 1000 + ARRIVAL_GUARD_MS)).toBe(false);
		at(g, 5000, ['mic', 'stop']);
		expect(g.ignores('stop', 5100)).toBe(true);
		expect(g.ignores('mic', 5100)).toBe(false);
	});

	it('lets a press reach Stop that is back at a queue handoff with a draft waiting', () => {
		const g = working();
		at(g, 1000, ['stop', 'mic', 'send'], true);
		at(g, 5000, ['mic', 'send']);
		at(g, 5150, ['stop', 'mic', 'send']);
		expect(g.ignores('stop', 5170)).toBe(false);
		expect(g.ignores('send', 5170)).toBe(false);
	});
});

describe('createArrivalGuard (#1632)', () => {
	let clock = 0;
	const guard = () => createArrivalGuard(() => clock);
	afterEach(() => { clock = 0; });

	it('ignores a press on Talk just after it took the place Stop left', () => {
		const g = guard();
		g.update(['mic', 'talk', 'stop'], false);
		clock = 1000;
		g.update(['mic', 'talk'], false);
		expect(g.ignores('talk', 1120)).toBe(true);
		// Made before the change was drawn: aimed at Stop.
		expect(g.ignores('talk', 990)).toBe(true);
		expect(g.ignores('talk', 1000 + ARRIVAL_GUARD_MS)).toBe(false);
		// The mic slid over too, into Talk's old place.
		expect(g.ignores('mic', 1120)).toBe(true);
	});

	it('ignores the rest of a double click on Stop that took Send\'s place, even when the user caused it', () => {
		const g = guard();
		g.update(['mic', 'send'], false);
		clock = 300;
		// The user's own send: settled, so a single press on Stop counts.
		g.update(['mic', 'stop'], true);
		expect(g.ignores('stop', 400)).toBe(false);
		expect(g.ignores('stop', 400, 2)).toBe(true);
		expect(g.ignores('stop', 300 + DOUBLE_PRESS_MS, 2)).toBe(false);
		// A double click on a Stop that was already there is meant for it.
		clock = 5000;
		g.update(['mic', 'stop'], true);
		expect(g.ignores('stop', 5050, 2)).toBe(false);
	});

	it('arms nothing where a seat was empty: the row growing leaves the mic alone', () => {
		// Work starting in another tab: mic · Talk becomes mic · Talk · Stop.
		const g = guard();
		g.update(['mic', 'talk'], false);
		clock = 1000;
		g.update(['mic', 'talk', 'stop'], false);
		// The mic moved into a seat no button held: a tap there meant nothing else.
		expect(g.ignores('mic', 1100)).toBe(false);
		expect(g.ignores('mic', 1100, 2)).toBe(false);
		// Talk took the mic's seat and Stop took Talk's: replacements stay guarded.
		expect(g.ignores('talk', 1100)).toBe(true);
		expect(g.ignores('stop', 1100)).toBe(true);
	});

	it('never guards a typed Send, the first row, or a change the user made', () => {
		const g = guard();
		g.update(['mic', 'talk'], false);
		expect(g.ignores('talk', 1)).toBe(false);
		clock = 100;
		g.update(['mic', 'send', 'stop'], false, true);
		expect(g.ignores('send', 150)).toBe(false);
		expect(g.ignores('stop', 150)).toBe(true);
		// Typing settles the row: the user is looking at it.
		clock = 200;
		g.update(['mic', 'talk', 'stop'], true);
		expect(g.ignores('talk', 210)).toBe(false);
		expect(g.ignores('stop', 210)).toBe(false);
	});

	it('keeps an arrival through updates that change nothing', () => {
		const g = guard();
		g.update(['mic', 'send'], false);
		clock = 100;
		g.update(['mic', 'stop'], false);
		clock = 300;
		g.update(['mic', 'stop'], false);
		expect(g.ignores('stop', 350)).toBe(true);
		expect(g.ignores('stop', 100 + ARRIVAL_GUARD_MS)).toBe(false);
	});
});

describe('createPressTracker (#1632)', () => {
	const stop = { name: 'stop' };
	const talk = { name: 'talk' };

	it('gives a click the press of its own pointer, once', () => {
		const t = createPressTracker<object>();
		t.down(1, 1350, talk);
		t.down(7, 1360, stop);
		expect(t.take(1, 1450, talk)).toEqual({ at: 1350, target: talk });
		expect(t.take(1, 1460, talk)).toBeNull();
		expect(t.take(7, 1470, stop)).toEqual({ at: 1360, target: stop });
	});

	it('keeps only the latest press of a pointer and forgets a cancelled one', () => {
		const t = createPressTracker<object>();
		t.down(1, 100, stop);
		t.down(1, 900, talk);
		expect(t.take(1, 950, talk)).toEqual({ at: 900, target: talk });
		t.down(2, 1000, talk);
		t.cancel(2);
		expect(t.take(2, 1100, talk)).toBeNull();
	});

	it('keeps a press however long it is held, until its release', () => {
		const t = createPressTracker<object>();
		t.down(1, 1100, talk);
		// Other pointers coming and going do not drop a live press.
		t.down(2, 9000, stop);
		t.up(2, 9050);
		t.down(3, 9000 + RELEASE_TO_CLICK_MS + 5000, stop);
		t.up(1, 1100 + 30_000);
		expect(t.take(1, 1100 + 30_000, talk)).toEqual({ at: 1100, target: talk, releasedAt: 1100 + 30_000 });
	});

	it('keeps two pointers down at once apart, and a reused pointer id takes its new press', () => {
		const t = createPressTracker<object>();
		t.down(1, 100, talk);
		t.down(2, 150, stop);
		t.up(2, 200);
		expect(t.take(2, 200, stop)).toEqual({ at: 150, target: stop, releasedAt: 200 });
		t.up(1, 400);
		expect(t.take(1, 400, talk)).toEqual({ at: 100, target: talk, releasedAt: 400 });
		// A mouse or pen reuses its id: a new press replaces the old one.
		t.down(1, 1000, stop);
		t.down(1, 2000, talk);
		expect(t.take(1, 2050, talk)).toEqual({ at: 2000, target: talk });
	});

	it('matches a click without a pointer id only to the latest press on the same button', () => {
		const t = createPressTracker<object>();
		t.down(3, 100, stop);
		expect(t.take(undefined, 200, talk)).toBeNull();
		expect(t.take(undefined, 200, stop)).toEqual({ at: 100, target: stop });
		expect(t.take(undefined, 300, stop)).toBeNull();
	});
});

describe('createArrivalGuard: Stop back in its own seat', () => {
	let clock = 0;
	afterEach(() => { clock = 0; });
	/** The rows shown at each time, on one guard. */
	const shown = (...steps: [number, Parameters<ReturnType<typeof createArrivalGuard>['update']>[0]][]) => {
		const g = createArrivalGuard(() => clock);
		for (const [at, row] of steps) {
			clock = at;
			g.update(row, false);
		}
		return g;
	};
	// A queue handoff: the turn ends at 1000, the queued one starts 150 ms later.
	const handoff = () => shown([0, ['mic', 'talk', 'stop']], [1000, ['mic', 'talk']], [1150, ['mic', 'talk', 'stop']]);

	it('lets a press reach Stop 20 ms and 300 ms after it came back at a queue handoff', () => {
		const g = handoff();
		expect(g.ignores('stop', 1170)).toBe(false);
		expect(g.ignores('stop', 1450)).toBe(false);
		// Only Stop: Talk, back in the seat the mic had for those 150 ms, waits.
		expect(g.ignores('talk', 1170)).toBe(true);
		expect(g.ignores('talk', 1150 + ARRIVAL_GUARD_MS)).toBe(false);
	});

	it('holds back a double tap whose first press was ignored on the button in between, whatever its click count', () => {
		const g = shown([0, ['mic', 'talk', 'stop']], [1000, ['mic', 'talk']]);
		expect(g.ignores('talk', 1050)).toBe(true);
		g.noteIgnored('talk', 1050);
		clock = 1150;
		g.update(['mic', 'talk', 'stop'], false);
		expect(g.ignores('stop', 1170)).toBe(true);
		// The second press, ignored too, does not move the window on.
		g.noteIgnored('stop', 1170);
		expect(g.ignores('stop', 1049 + DOUBLE_PRESS_MS)).toBe(true);
		expect(g.ignores('stop', 1050 + DOUBLE_PRESS_MS)).toBe(false);
	});

	it('guards Stop when it takes a seat another button held: Send leaves, Stop arrives', () => {
		// Send held the seat; Talk shows for a moment; Stop is new to the seat.
		const g = shown([0, ['mic', 'send']], [5000, ['mic', 'talk']], [5100, ['mic', 'stop']]);
		expect(g.ignores('stop', 5120)).toBe(true);
		expect(g.ignores('stop', 5100 + ARRIVAL_GUARD_MS)).toBe(false);
	});

	it('guards Talk each time the turn ends, however fast turns end and start', () => {
		// Stop · Talk 150 ms · Stop 150 ms · Talk: Stop was a target all along,
		// so the second Talk is an arrival with a full wait of its own.
		const g = shown([0, ['mic', 'talk', 'stop']], [1000, ['mic', 'talk']], [1150, ['mic', 'talk', 'stop']], [1300, ['mic', 'talk']]);
		expect(g.ignores('talk', 1320)).toBe(true);
		expect(g.ignores('mic', 1320)).toBe(true);
		expect(g.ignores('talk', 1000 + ARRIVAL_GUARD_MS + 50)).toBe(true);
		expect(g.ignores('talk', 1300 + ARRIVAL_GUARD_MS)).toBe(false);
		// And Stop, back once more 100 ms later, is still the button aimed at.
		clock = 1400;
		g.update(['mic', 'talk', 'stop'], false);
		expect(g.ignores('stop', 1420)).toBe(false);
	});

	it('forgets who held a seat once the row is placed again', () => {
		const g = createArrivalGuard(() => clock);
		g.update(['mic', 'talk', 'stop'], false);
		clock = 1000;
		g.update(['mic', 'talk'], true);
		clock = 1100;
		g.update(['mic', 'talk', 'stop'], false);
		expect(g.ignores('stop', 1120)).toBe(true);
	});
});
