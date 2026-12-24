/**
 * The chats waiting on the reader right now, by session id: the ones the tab
 * title counts (`needsYouCount`), in the order the reader's list has them.
 * AppPage works it out and writes it; the phone's app bar, search and new-chat
 * screen read it, because the drawer that lists them is usually closed there.
 */
export const needsYou = $state<{ ids: readonly string[] }>({ ids: [] });

/** The waiting chats other than the one on screen. */
export function needsYouElsewhere(openId: string | null | undefined): readonly string[] {
	return openId ? needsYou.ids.filter((id) => id !== openId) : needsYou.ids;
}
