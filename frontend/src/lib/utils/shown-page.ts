/**
 * The agent's ShowPage call: a page the app stored for this chat, drawn where
 * the call happened by the same preview a linked .html file gets.
 */
import type { ChatMessage } from '$lib/stores/types';
import { storedPageHref } from './htmlPreview';

type ToolRow = Pick<ChatMessage, 'type' | 'toolName' | 'toolStatus' | 'toolResult' | 'toolInput'>;

/** The two names the engines record; another MCP server's ShowPage is not ours. */
const SHOW_PAGE = new Set(['mcp__builtins__ShowPage', 'mcp__fluid_bundled__mcp__builtins__ShowPage']);
/** An engine may hand the result back wrapped, so its quotes may be escaped. */
const PAGE_ID = /\\?"page_id\\?"\s*:\s*\\?"([0-9a-f]{64})\\?"/;

export interface ShownPage {
	/** Null while the call runs: the preview holds the page's place. */
	href: string | null;
	filename: string;
}

/** The page's name as a file: what the viewer shows and a download is called. */
function pageFilename(title: unknown): string {
	const name = typeof title === 'string'
		? title.replace(/[\u0000-\u001f\u007f<>:"/\\|?*]+/g, ' ').replace(/\s+/g, ' ').trim().slice(0, 80).replace(/[. ]+$/, '')
		: '';
	return `${name || 'Page'}.html`;
}

/**
 * The page a tool row shows, or null for any other row. A call that failed, or
 * ended with no page, is null too: it stays an ordinary tool row.
 */
export function shownPage(message: ToolRow): ShownPage | null {
	if (message.type !== 'tool_use' || !SHOW_PAGE.has(message.toolName ?? '')) return null;
	const filename = pageFilename(message.toolInput?.title);
	if ((message.toolStatus ?? 'running') === 'running') return { href: null, filename };
	if (message.toolStatus === 'error') return null;
	const id = PAGE_ID.exec(message.toolResult ?? '')?.[1];
	return id ? { href: storedPageHref(id), filename } : null;
}
