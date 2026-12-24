/**
 * The chats in the drawer's "Needs you" lane, by session id: the ones waiting on
 * the reader, then the ones whose work failed (also in `failed`). The tab title
 * counts prompts only, so it can say less.
 * AppPage works it out and writes it; the phone's app bar, search and new-chat
 * screen read it, because the drawer that lists them is usually closed there.
 */
export const needsYou = $state<{ ids: readonly string[]; failed: readonly string[] }>({ ids: [], failed: [] });

/** The waiting chats other than the one on screen. */
export function needsYouElsewhere(openId: string | null | undefined): readonly string[] {
	return openId ? needsYou.ids.filter((id) => id !== openId) : needsYou.ids;
}
