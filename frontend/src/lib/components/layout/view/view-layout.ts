/** How a desktop page is laid out (ViewShell), for what is drawn inside it. */
export type ViewMode =
	/** Nothing is open: the list is the page. */
	| 'index'
	/** An item is open with the list as a slim column beside it. */
	| 'split'
	/** An item has a narrow card to itself. */
	| 'item'
	/** A page without a list. */
	| 'page'
	/** The list stands in the app's side panel, and the card is the open item's alone. */
	| 'docked';

export interface ViewLayout {
	/** Null on the phone. */
	readonly mode: ViewMode | null;
	/** Leave the open item for the list; null where the list is there for good. */
	readonly back: (() => void) | null;
}

export const VIEW_LAYOUT_CONTEXT = 'view-layout';
