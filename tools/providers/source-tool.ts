/**
 * The tools that work on a file: edit, reference, animate, extend, transform.
 *
 * The app decides everything about such a call and prices exactly that
 * (EditSource in app/services/generation_sources.py): the model, the input
 * that takes the file and every other value. Nothing here chooses a model, an
 * input or a default; this only puts the files where the request says.
 */

import { readFileSync } from 'fs';
import { fal } from '@fal-ai/client';
import { saveFalResult } from './fal-generic.js';
import { handleFalError } from './shared/fal-helpers.js';
import { falKey, runFal, type FalTarget } from './shared/fal-queue.js';

export interface SourceRequest {
  /** The fal.ai endpoint to run. */
  model: string;
  /** Its input that takes the file. */
  source_field: string;
  /** Whether that input takes a list of files. */
  source_list?: boolean;
  /** Everything else that is sent, as the model declares it. */
  input?: Record<string, unknown>;
}

const MIME: Record<string, string> = {
  jpg: 'image/jpeg', jpeg: 'image/jpeg', png: 'image/png', gif: 'image/gif', webp: 'image/webp',
  mp4: 'video/mp4', webm: 'video/webm', mov: 'video/quicktime',
};

function dataUri(path: string, type: FalTarget['type']): string {
  const mime = MIME[path.toLowerCase().split('.').pop() ?? ''] ?? (type === 'video' ? 'video/mp4' : 'image/jpeg');
  return `data:${mime};base64,${readFileSync(path).toString('base64')}`;
}

/** The request body: the priced input, with the files in the field that takes them. */
export function withSources({ input, source_field, source_list }: SourceRequest, files: string[]): Record<string, unknown> {
  return { ...input, [source_field]: source_list ? files : files[0] };
}

/** What is wrong with a call before anything is sent, or null. */
export function requestProblem(request: SourceRequest, files: unknown[]): string | null {
  if (!files.length || files.some((file) => typeof file !== 'string' || !file)) return 'A source file is required.';
  if (!request.model || !request.source_field) return 'The request names no model or no input for the source file. Nothing was submitted.';
  if (!falKey()) return 'No fal.ai credential available to this worker. Configure fal_api_key in Settings > Integrations.';
  return null;
}

export async function runOnFiles(
  request: SourceRequest,
  paths: string[],
  target: FalTarget,
  finish: (result: any, target: FalTarget, model: string) => Promise<any> = saveFalResult,
): Promise<any> {
  const problem = requestProblem(request, paths);
  if (problem) return { success: false, error: problem };
  const files: string[] = [];
  for (const path of paths) {
    try {
      files.push(dataUri(path, target.type === '3d' ? 'image' : target.type));
    } catch {
      return { success: false, error: `Source file not found or unreadable: ${path}` };
    }
  }
  try {
    fal.config({ credentials: falKey() });
    return await finish(await runFal(request.model, withSources(request, files), target), target, request.model);
  } catch (error) {
    return { success: false, error: handleFalError(error) };
  }
}
