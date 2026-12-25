/**
 * Shared utilities for fal.ai providers.
 *
 * Handles common operations like downloading generated files from fal.ai URLs
 * to local disk, configuring the fal client, and error handling.
 */

import { fal } from '@fal-ai/client';
import { createWriteStream, mkdirSync, renameSync, rmSync } from 'fs';
import { join } from 'path';
import { Readable } from 'stream';
import { pipeline } from 'stream/promises';

// ============================================================================
// Client Configuration
// ============================================================================

let configured = false;

/**
 * Configure the fal.ai client with credentials.
 * Uses FAL_KEY env var (matches fal SDK convention).
 * Safe to call multiple times — only configures once.
 */
export function configureFal(): void {
  if (configured) return;

  const key = process.env.FAL_KEY;
  if (key) {
    fal.config({ credentials: key });
  }
  configured = true;
}

// ============================================================================
// File Download
// ============================================================================

const DOWNLOAD_TIMEOUT_MS = 10 * 60_000;

export interface DownloadOptions {
  maxBytes?: number;
  signal?: AbortSignal;
  /** File name without its extension; made up when absent. */
  name?: string;
}

/**
 * Download a file from a URL and save it to disk.
 *
 * fal.ai returns temporary URLs for generated content. This downloads
 * the file immediately and saves it locally so it can be served by our API.
 * Models can be hundreds of megabytes, so the file is streamed, and it gets
 * its name only once complete. A file past the given limits is an error.
 */
export async function downloadToFile(
  url: string,
  outputDir: string,
  prefix: string,
  extension: string,
  { maxBytes = Infinity, signal, name }: DownloadOptions = {}
): Promise<{ file_path: string; filename: string } | { error: string }> {
  let part = '';
  const tooLarge = `The file is larger than ${maxBytes} bytes`;
  try {
    const response = await fetch(url, { signal: signal ?? AbortSignal.timeout(DOWNLOAD_TIMEOUT_MS) });
    if (!response.ok || !response.body) {
      await response.body?.cancel();
      return { error: `Failed to download from fal.ai: HTTP ${response.status}` };
    }
    if (Number(response.headers.get('content-length')) > maxBytes) {
      await response.body.cancel();
      return { error: tooLarge };
    }

    mkdirSync(outputDir, { recursive: true });
    const filename = `${name ?? `${prefix}-${Date.now()}-${Math.random().toString(36).substring(2, 8)}`}.${extension}`;
    const filePath = join(outputDir, filename);
    part = `${filePath}.part`;
    let size = 0;
    await pipeline(Readable.fromWeb(response.body as any), async function* (chunks) {
      for await (const chunk of chunks) {
        size += chunk.length;
        if (size > maxBytes) throw new Error(tooLarge);
        yield chunk;
      }
    }, createWriteStream(part));
    renameSync(part, filePath);

    return { file_path: filePath, filename };
  } catch (error) {
    if (part) rmSync(part, { force: true });
    // Only our own words: a disk error names the local path, which a result must
    // not carry to another worker, and the network's could invite another run.
    const { code, path, message } = error as NodeJS.ErrnoException;
    if (path) return { error: `The file could not be written to disk (${code})` };
    return { error: message === tooLarge ? tooLarge : 'The download from fal.ai did not finish' };
  }
}

// ============================================================================
// Error Handling
// ============================================================================

/**
 * Pull the human-readable detail out of a fal.ai error body.
 *
 * fal validation errors (HTTP 422) return `{ detail: [{ loc, msg, type }, ...] }`,
 * which says exactly which field was rejected and why. Other errors may return a
 * string body or `{ message }` / `{ error }`. Without surfacing this, every failure
 * collapses to a useless "Unprocessable Entity".
 */
function extractFalDetail(body: unknown): string {
  if (!body) return '';
  if (typeof body === 'string') return body.slice(0, 600);

  const b = body as any;
  const detail = b.detail ?? b.message ?? b.error;

  if (detail === undefined || detail === null) {
    try { return JSON.stringify(b).slice(0, 600); } catch { return ''; }
  }
  if (typeof detail === 'string') return detail.slice(0, 600);
  if (Array.isArray(detail)) {
    return detail
      .map((d: any) => {
        if (typeof d === 'string') return d;
        const loc = Array.isArray(d.loc) ? d.loc.join('.') : (d.loc ?? '');
        const msg = d.msg ?? d.message ?? d.type ?? JSON.stringify(d);
        return loc ? `${loc}: ${msg}` : msg;
      })
      .join('; ')
      .slice(0, 700);
  }
  try { return JSON.stringify(detail).slice(0, 600); } catch { return ''; }
}

/** What a failed call to fal was: any request, the submission of a job, or a read of a submitted one. */
export type FalCall = 'request' | 'submission' | { requestId: string };

/** A 4xx answer that says nothing about what was asked: a timeout or a rate limit. */
const NO_VERDICT = new Set([408, 425, 429]);
/** On a read of a submitted job these are about the key or the queue, not the job. */
const NOT_THE_JOB = new Set([401, 403, 404]);

export const falStatus = (error: any): number => Number(error?.status ?? error?.statusCode ?? error?.response?.status) || 0;

/** Whether fal refused the request, or said that the job failed. */
export function isFalVerdict(status: number, call: FalCall = 'request'): boolean {
  return status >= 400 && status < 500 && !NO_VERDICT.has(status) && !(typeof call === 'object' && NOT_THE_JOB.has(status));
}

/** An error of the connection, or a reply that could not be read. Ours, and a disk's, have no `cause`. */
function isNetworkError(error: any): boolean {
  return Boolean(error?.cause) || error instanceof SyntaxError || error?.message === 'fetch failed'
    || ['AbortError', 'TimeoutError'].includes(error?.name);
}

/** Our own words for a call that ended without fal's verdict. */
function noVerdict(status: number, call: FalCall): string {
  if (typeof call === 'object') {
    return `fal.ai did not answer about this job (${status ? `HTTP ${status}, ` : ''}request ${call.requestId})`;
  }
  if (call === 'submission') {
    return status ? `fal.ai answered HTTP ${status} without confirming the job` : 'fal.ai did not answer';
  }
  if (status === 429) return 'fal.ai refused the request because of its rate limit (429).';
  return `fal.ai gave no usable answer${status ? ` (HTTP ${status})` : ''}.`;
}

/**
 * Extract a user-friendly but ACTIONABLE error message from fal.ai errors.
 *
 * The fal client throws errors carrying `.status` and `.body` — we mine both so
 * the caller learns *why* a request failed (bad field, unknown endpoint, safety
 * block) instead of a bare HTTP phrase, which previously forced blind retries.
 *
 * fal's words are shown only when they are its verdict. After anything else the
 * job may exist and be paid for, and "please try again" would buy it twice.
 */
export function handleFalError(error: unknown, call: FalCall = 'request'): string {
  if (error && typeof error === 'object') {
    const err = error as any;
    const status = falStatus(err);
    if (!isFalVerdict(status, call) && (status || call !== 'request' || isNetworkError(err))) return noVerdict(status, call);
    const body = err.body ?? err.response?.body ?? err.response?.data;
    const detail = extractFalDetail(body);
    const rawMsg: string = typeof err.message === 'string' ? err.message : '';
    const lower = rawMsg.toLowerCase();
    const suffix = detail ? ` Detail: ${detail}` : '';

    if (status === 404 || lower.includes('not found')) {
      return `fal.ai endpoint not found (404). The endpoint_id is likely wrong — use the searchModels tool to look up the exact ID instead of guessing.${suffix}`;
    }
    if (status === 401 || status === 403 || lower.includes('unauthorized') || lower.includes('401')) {
      return 'fal.ai API key is invalid, expired, or lacks access to this model (401/403).';
    }
    if (/safety|blocked|nsfw|content[ _-]?polic/i.test(`${lower} ${detail}`)) {
      return `Generation was blocked by content safety filters. Try a different prompt.${suffix}`;
    }
    if (status === 422) {
      return `fal.ai rejected the input (422 Unprocessable Entity).${detail ? ` ${detail}` : ' No detail was provided — likely an invalid or missing input field, or a content-safety block.'}`;
    }
    if (rawMsg) {
      return `fal.ai error${status ? ` (${status})` : ''}: ${rawMsg}${suffix}`;
    }
    if (detail) {
      return `fal.ai error${status ? ` (${status})` : ''}: ${detail}`;
    }
  }

  return 'Unknown fal.ai error occurred';
}

// ============================================================================
// Schema-driven extra params
// ============================================================================

/**
 * Parse a JSON object of schema-driven model params from an env var.
 *
 * The backend injects user-configured parameters for the selected model as a
 * JSON string (e.g. IMAGE_MODEL_PARAMS). Returns {} when unset or invalid so
 * callers can always spread the result safely.
 */
export function parseModelParamsEnv(name: string): Record<string, unknown> {
  const raw = process.env[name];
  if (!raw) return {};
  try {
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : {};
  } catch {
    return {};
  }
}

/**
 * Merge user-configured params underneath the provider's explicitly built input.
 *
 * Extra params act as defaults/extra knobs; the fields the provider sets for
 * this call (prompt, image_size, etc.) always win. Blank extra values are
 * dropped so we never override a model's own defaults with "".
 */
export function applyExtraParams(
  built: Record<string, any>,
  extra?: Record<string, unknown>
): Record<string, any> {
  if (!extra) return built;
  const base: Record<string, any> = {};
  for (const [k, v] of Object.entries(extra)) {
    if (v !== undefined && v !== null && v !== '') base[k] = v;
  }
  return { ...base, ...built };
}

// ============================================================================
// Output Directory Helpers
// ============================================================================

export function getGeneratedImagesDir(): string {
  return process.env.GENERATED_IMAGES_DIR || join(process.cwd(), 'generated-images');
}

export function getGeneratedVideosDir(): string {
  return process.env.GENERATED_VIDEOS_DIR || join(process.cwd(), 'generated-videos');
}

export function getGeneratedModelsDir(): string {
  return process.env.GENERATED_MODELS_DIR || join(process.cwd(), 'generated-models');
}
