/**
 * Where one provider account's usage lives on Settings > Usage. The section
 * carries `data-setting-anchor={usageAnchor(item)}`, so search results and the
 * provider panes' "Usage" links land on it.
 */
import type { SettingsTarget } from '$lib/settings/types';

export const usageAnchor = (item: string): string => `usage.account.${item}`;

export const usageTarget = (item: string): SettingsTarget => ({ category: 'usage', anchor: usageAnchor(item) });
