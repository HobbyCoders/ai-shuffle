/**
 * One way to run a fal.ai job, for every provider.
 *
 * In the app's worker (tools/worker.ts) a job is submitted, not awaited: the
 * request ID goes back to the app, which stores it and collects the result
 * later (app/core/generation_jobs.py). Used as a library, `runFal` waits for
 * the job, as fal.subscribe does.
 */

import { AsyncLocalStorage } from 'async_hooks';
import { ApiError, createFalClient, fal } from '@fal-ai/client';

export type FalOutputType = 'image' | 'video' | '3d' | 'audio';

/** Where a job's files go and how its result reads. Plain data: the app stores it. */
export interface FalTarget {
  type: FalOutputType;
  dir: string;
  /** File name prefix, e.g. "fal-video". */
  prefix: string;
  /** Result fields the request decides, e.g. duration_seconds. */
  extra?: Record<string, unknown>;
}

export interface FalSubmission {
  endpoint: string;
  request_id: string;
  target: FalTarget;
}

interface SubmitCall {
  submission?: FalSubmission;
  /** Set when fal may have accepted the job but gave no request ID. */
  unknown?: string;
  /** Epoch ms after which nothing may be sent: the app has stopped listening. */
  deadline: number;
}

/** What a submit-mode call ended with; `result` is the handler's refusal. */
export type SubmitOutcome =
  | { submitted: FalSubmission }
  | { submit_unknown: true; error: string }
  | { result: any };

const submitCall = new AsyncLocalStorage<SubmitCall>();

/** Long enough to upload source media with the request. */
const SUBMIT_TIMEOUT_MS = 150_000;
const READ_TIMEOUT_MS = 60_000;
/** The request never left this machine. */
const NOT_SENT = new Set(['ECONNREFUSED', 'ENOTFOUND', 'EAI_AGAIN']);

/** Thrown to leave a handler once its job is submitted (or its outcome is unknown). */
class SubmitEnded extends Error {}

function errorCode(error: any): string {
  return String(error?.cause?.code ?? error?.code ?? '');
}

/**
 * Submit once. The client retries a 502/503/504 answer, but fal may have
 * accepted the job behind one, and a second request would be a second charge:
 * only a 429, which is a refusal, stays retryable.
 */
async function submit(call: SubmitCall, endpoint: string, input: Record<string, any>, target: FalTarget): Promise<never> {
  if (call.submission || call.unknown) throw new SubmitEnded('One call submits one job.');
  let sent = false;
  const left = () => Math.max(0, Math.floor(call.deadline - Date.now()));
  const client = createFalClient({
    credentials: process.env.FAL_KEY,
    fetch: async (url: any, init?: any) => {
      if (!left()) throw new Error('Preparing this job took too long; nothing was submitted.');
      let response: Response;
      try {
        response = await fetch(url, init);
      } catch (error) {
        sent = !NOT_SENT.has(errorCode(error));
        throw error;
      }
      sent = response.ok || response.status >= 500;
      if (response.status >= 500) {
        throw new Error(`fal.ai answered HTTP ${response.status}`);
      }
      return response;
    },
  });
  try {
    const queued = await client.queue.submit(endpoint, {
      input,
      abortSignal: AbortSignal.timeout(Math.min(SUBMIT_TIMEOUT_MS, left())),
    } as any);
    if (typeof queued?.request_id === 'string' && queued.request_id) {
      call.submission = { endpoint, request_id: queued.request_id, target };
    } else {
      call.unknown = 'fal.ai answered without a request ID';
    }
  } catch (error) {
    // A 4xx answer, or a request that never left, is a refusal: the handler
    // reports it as usual. Anything else may be a running, billed job.
    if (!sent || (error instanceof ApiError && error.status < 500)) throw error;
    call.unknown = error instanceof Error ? error.message : String(error);
  }
  throw new SubmitEnded('submitted');
}

/** Run a job and return fal's result, or submit it when the app is collecting. */
export async function runFal(endpoint: string, input: Record<string, any>, target: FalTarget): Promise<any> {
  const call = submitCall.getStore();
  if (call) return submit(call, endpoint, input, target);
  return fal.subscribe(endpoint, { input } as any);
}

/**
 * Run a tool handler up to its submission. Handlers turn every exception into
 * an error result, so the outcome is read from the call, not from what they return.
 */
export async function submitOnly(handler: () => Promise<any>, deadline: number): Promise<SubmitOutcome> {
  const call: SubmitCall = { deadline };
  let result: any;
  try {
    result = await submitCall.run(call, handler);
  } catch (error) {
    if (!call.submission && !call.unknown) throw error;
  }
  if (call.submission) return { submitted: call.submission };
  if (call.unknown) return { submit_unknown: true, error: call.unknown };
  return { result };
}

export interface FalJobRef {
  endpoint: string;
  request_id: string;
  credential: string;
}

function reader(job: FalJobRef) {
  // The credential arrives per call: one worker process collects for the owner
  // and for API users, so nothing is configured globally.
  return createFalClient({ credentials: job.credential }).queue;
}

/** A failed read, for the app to retry or settle by status. 0 is no answer. */
export function readFailure(error: any, message: string): { ok: false; http_status: number; error: string } {
  return { ok: false, http_status: Number(error?.status) || 0, error: message };
}

export async function jobStatus(job: FalJobRef) {
  const answer: any = await reader(job).status(job.endpoint, {
    requestId: job.request_id,
    abortSignal: AbortSignal.timeout(READ_TIMEOUT_MS),
  } as any);
  // A job that failed is COMPLETED too, with fal's reason in `error`.
  return { ok: true as const, status: String(answer?.status ?? ''), ...(answer?.error && { error: String(answer.error) }) };
}

export async function jobResult(job: FalJobRef): Promise<any> {
  return reader(job).result(job.endpoint, {
    requestId: job.request_id,
    abortSignal: AbortSignal.timeout(READ_TIMEOUT_MS),
  } as any);
}
