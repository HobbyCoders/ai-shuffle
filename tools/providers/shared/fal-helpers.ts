/**
 * Shared utilities for fal.ai providers.
 *
 * Handles common operations like downloading generated files from fal.ai URLs
 * to local disk, configuring the fal client, and error handling.
 */

import { fal } from '@fal-ai/client';
import { writeFileSync, mkdirSync, existsSync } from 'fs';
import { join } from 'path';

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

export interface DownloadLimits {
  maxBytes?: number;
  signal?: AbortSignal;
}

/**
 * Download a file from a URL and save it to disk.
 *
 * fal.ai returns temporary URLs for generated content. This downloads
 * the file immediately and saves it locally so it can be served by our API.
 * A file past the given limits is an error and is not saved.
 */
export async function downloadToFile(
  url: string,
  outputDir: string,
  prefix: string,
  extension: string,
  { maxBytes = Infinity, signal }: DownloadLimits = {}
): Promise<{ file_path: string; filename: string } | { error: string }> {
  try {
    const response = await fetch(url, signal ? { signal } : undefined);
    if (!response.ok) {
      return { error: `Failed to download from fal.ai: HTTP ${response.status}` };
    }

    const tooLarge = { error: `The file is larger than ${maxBytes} bytes` };
    if (Number(response.headers.get('content-length')) > maxBytes) {
      await response.body?.cancel();
      return tooLarge;
    }
    const buffer = Buffer.from(await response.arrayBuffer());
    if (buffer.length > maxBytes) return tooLarge;

    if (!existsSync(outputDir)) {
      mkdirSync(outputDir, { recursive: true });
    }

    const timestamp = Date.now();
    const randomSuffix = Math.random().toString(36).substring(2, 8);
    const filename = `${prefix}-${timestamp}-${randomSuffix}.${extension}`;
    const filePath = join(outputDir, filename);

    writeFileSync(filePath, buffer);

    return { file_path: filePath, filename };
  } catch (error) {
    // A disk error names the local path, which a result must not carry to another worker.
    const { code, path } = error as NodeJS.ErrnoException;
    if (path) return { error: `The file could not be written to disk (${code})` };
    return { error: error instanceof Error ? error.message : 'Failed to download file from fal.ai' };
  }
}

// ============================================================================
// Running a model
// ============================================================================

/** What is known about a failed run: fal refused it, or it may still finish and be billed. */
type RunStage = 'refused' | 'unknown';

/**
 * `fal.subscribe`, with a failure marked by whether fal took the run. A
 * request without an answer, or one that fails after fal queued it, has an
 * unknown outcome.
 */
export async function runFal(endpoint: string, input: Record<string, any>): Promise<any> {
  let requestId = '';
  try {
    return await fal.subscribe(endpoint, { input, onEnqueue: (id: string) => { requestId = id; } });
  } catch (error) {
    const status = Number((error as any)?.status ?? 0);
    const refused = !requestId && status >= 400 && status < 500 && status !== 408;
    // fal reports with these why a run it took made nothing.
    const finished = status === 400 || status === 422;
    if (error && typeof error === 'object') {
      Object.assign(error, { runStage: (refused || finished ? 'refused' : 'unknown') satisfies RunStage, falRequestId: requestId });
    }
    throw error;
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

/**
 * Extract a user-friendly but ACTIONABLE error message from fal.ai errors.
 *
 * The fal client throws errors carrying `.status` and `.body` — we mine both so
 * the caller learns *why* a request failed (bad field, unknown endpoint, safety
 * block) instead of a bare HTTP phrase, which previously forced blind retries.
 */
export function handleFalError(error: unknown): string {
  if (error && typeof error === 'object') {
    const err = error as any;
    const status: number | undefined = err.status ?? err.statusCode ?? err.response?.status;
    const body = err.body ?? err.response?.body ?? err.response?.data;
    const detail = extractFalDetail(body);
    const rawMsg: string = typeof err.message === 'string' ? err.message : '';
    const lower = rawMsg.toLowerCase();
    const suffix = detail ? ` Detail: ${detail}` : '';

    if (err.runStage === 'unknown') {
      return `The outcome of this run is unknown: ${rawMsg.slice(0, 300) || 'fal.ai stopped answering'}${status ? ` (HTTP ${status})` : ''}. `
        + 'It may still finish and be billed; its result is then in the request history at fal.ai'
        + `${err.falRequestId ? ` (request ${err.falRequestId})` : ''}.${suffix}`;
    }
    if (status === 404 || lower.includes('not found')) {
      return `fal.ai endpoint not found (404). The endpoint_id is likely wrong — use the searchModels tool to look up the exact ID instead of guessing.${suffix}`;
    }
    if (status === 401 || status === 403 || lower.includes('unauthorized') || lower.includes('401')) {
      return 'fal.ai API key is invalid, expired, or lacks access to this model (401/403).';
    }
    if (status === 429 || lower.includes('rate limit') || lower.includes('429')) {
      return 'fal.ai refused the request because of its rate limit (429); nothing was run. It can be asked again in a moment.';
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
