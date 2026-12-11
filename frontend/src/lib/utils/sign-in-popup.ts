/**
 * The window every sign-in opens: a blank, sized pop-up opened straight from
 * the click (so the browser allows it), then pointed at its page.
 *
 * Blank first matters in the desktop app: it shows a window opened at
 * `about:blank` as the app's own child window and lets that window navigate
 * anywhere, while a window opened directly at a worker `/api/` address is
 * turned into a file download (desktop/src/main/navigation.ts). Not
 * `noopener`: `window.open` then returns null, and the Gmail connector and
 * plugin sign-ins hear back from their callback page through `opener`.
 */
export const SIGN_IN_POPUP_FEATURES = 'popup,width=560,height=740';

/** A blank sign-in window, or null when the browser blocked it. */
export function openSignInPopup(): Window | null {
	return window.open('about:blank', '_blank', SIGN_IN_POPUP_FEATURES);
}
