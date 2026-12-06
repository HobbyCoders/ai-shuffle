import { cleanup, render } from '@testing-library/svelte';
import { afterEach, describe, expect, it, vi } from 'vitest';
import * as markdown from '$lib/utils/chat-markdown';
import AssistantMessage, { finishedMessageCache } from './AssistantMessage.svelte';
import { clearTables } from '$lib/utils/table-export';
import { clearCommandBlocks } from '$lib/terminal/commands';

afterEach(() => { cleanup(); finishedMessageCache.clear(); vi.restoreAllMocks(); vi.unstubAllEnvs(); });

describe('finished message render ratchet', () => {
 it('does not reuse rewritten content, streaming bodies, or stale table/command registrations', () => {
  const parse = vi.spyOn(markdown, 'renderChatMarkdown');
  const content = '| Before | After |\n|---|---|\n| 1 | 2 |\n\n```sh\necho safe\n```';
  render(AssistantMessage, { content, streaming: false }); cleanup();
  render(AssistantMessage, { content, streaming: false }); cleanup();
  expect(parse).toHaveBeenCalledTimes(1);
  clearTables(); clearCommandBlocks();
  render(AssistantMessage, { content, streaming: false }); cleanup();
  expect(parse).toHaveBeenCalledTimes(2);
  render(AssistantMessage, { content: content + '\nChanged', streaming: false }); cleanup();
  expect(parse).toHaveBeenCalledTimes(3);
  const size = finishedMessageCache.stats().entries;
  render(AssistantMessage, { content: 'Still arriving', streaming: true }); cleanup();
  expect(finishedMessageCache.stats().entries).toBe(size);
 });
});
