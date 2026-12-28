/**
 * The desktop chat's frame. It has no bar across the top: the chat's title
 * starts the transcript (ChatHead, drawn by MessageArea), and once that is out
 * of sight a small one lies on the transcript's top edge (ChatEdge, drawn by
 * MainPanel, which owns this object). The phone keeps its bar and has no frame.
 */
export const CHAT_FRAME = Symbol('chat-frame');

/** What the chat says about itself: its title and the quiet line under it. */
export interface ChatPlace {
	sessionId: string | null;
	title: string;
	project: string | null;
	branch: string | null;
	/** The worker, when the chat runs on another device than this one. */
	worker: string | null;
}

export interface ChatFrame {
	readonly active: boolean;
	readonly place: ChatPlace;
	/** Room (px) the top edge takes over the transcript: what a prompt stops under. */
	readonly topRoom: number;
	/** Room (px) the Git pill needs beside a title in its way, else 0. */
	readonly cornerRoom: number;
	/** Too narrow for the pill beside the large title, which sits under it then. */
	readonly tight: boolean;
	/** The large title is on screen. MessageArea's title reports it. */
	titleInView: boolean;
	/** The transcript has left its start, so its rows pass under the top edge. */
	scrolled: boolean;
}

/** The small title's line at the top edge, in px. */
export const EDGE_ROOM = 56;
/** The reading column (--column-width) and the air between it and the pill. */
const COLUMN = 740;
const PILL_EDGE = 16;
/** The pill's top edge: from the chat's own, and from the desktop window's header bar where that is above it. */
const PILL_TOP = 14;
const PILL_UNDER_BAR = 4;
const PILL_HEIGHT = 40;
/** The most the pill takes where it meets the text; it shortens its words there. */
export const PILL_ROOM = 208;
/** From the chat's right edge to where a line beside the pill has to end. */
export const PILL_REACH = PILL_ROOM + PILL_EDGE + 12;

/**
 * Where the pill meets the text. Wide windows have it beside the column and
 * nothing gives way; in a narrower one the top edge covers the pill's height
 * and a title keeps clear of it. The room is the widest pill's, whether there is
 * one now or not: it says something else with every step, and the title and the
 * text under it stay where they are.
 */
export function cornerGeometry(input: { width: number; git: boolean; bar?: number }): { topRoom: number; cornerRoom: number; tight: boolean } {
	const { width, git, bar = 0 } = input;
	const pillTop = bar ? bar + PILL_UNDER_BAR : PILL_TOP;
	const beside = Math.max(0, (width - COLUMN) / 2);
	const reach = git ? PILL_REACH : 0;
	// The small title is on the pill's line, which the header bar moves down.
	const edge = EDGE_ROOM + pillTop - PILL_TOP;
	if (!width || beside >= reach) return { topRoom: edge, cornerRoom: 0, tight: false };
	return { topRoom: Math.max(edge, pillTop + PILL_HEIGHT + 4), cornerRoom: Math.ceil(reach - beside), tight: width - reach < 360 };
}

/** Where the top edge stops being solid (ChatEdge's fade): a title above it is out of sight. */
export const solidEdge = (frame: Pick<ChatFrame, 'topRoom' | 'cornerRoom'>) => frame.topRoom - (frame.cornerRoom ? 0 : 16);

/** The line's words: "Storefront, feat/search, on worker-b". */
export function placeWords(place: ChatPlace): string {
	return [place.project, place.branch, place.worker && `on ${place.worker}`].filter(Boolean).join(', ');
}
