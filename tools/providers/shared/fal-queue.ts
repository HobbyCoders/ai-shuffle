/**
 * One way to run a fal.ai job, for every provider.
 *
 * In the app's worker (tools/worker.ts) a job is submitted, not awaited: the
 * request ID goes back to the app, which stores it and collects the result
 * later (app/core/generation_jobs.py). Used as a library, `runFal` waits for
 * the job, as fal.subscribe does.
 */

import { AsyncLocalStorage } from 'async_hooks';
import { createFalClient, fal } from '@fal-ai/client';
import { falStatus, handleFalError, isFalVerdict } from './fal-helpers.js';

/** 'text': the reply itself is the result, and nothing in it is downloaded. */
export type FalOutputType = 'image' | 'video' | '3d' | 'audio' | 'text';

/** Where a job's files go and how its result reads. Plain data: the app stores it. */
export interface FalTarget {
  type: FalOutputType;
  dir: string;
  /** File name prefix, e.g. "fal-video". */
  prefix: string;
  /** Result fields the request decides, e.g. duration_seconds. */
  extra?: Record<string, unknown>;
  /** For a tool that promises this type: its output is such a file, others are extras; and one 3D model, with links to its other formats. */
  only?: true;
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
  /** The key that priced this job and pays for it. */
  credential: string;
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
const TOO_LATE = 'Preparing this job took too long; nothing was submitted.';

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
  let status = 0;
  const left = () => submitTimeLeft() ?? 0;
  const client = createFalClient({
    credentials: call.credential,
    fetch: async (url: any, init?: any) => {
      if (!left()) throw new Error(TOO_LATE);
      let response: Response;
      try {
        response = await fetch(url, init);
      } catch (error) {
        sent = !NOT_SENT.has(errorCode(error));
        throw error;
      }
      status = response.status;
      // A 408 gives no verdict either: it may come from a gateway that passed the job on.
      sent = response.ok || status >= 500 || status === 408;
      if (status >= 500) throw new Error('No confirmation'); // not returned: the client would send it again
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
    // fal's refusal: the handler reports it as usual.
    if (isFalVerdict(falStatus(error))) throw error;
    if (!sent) {
      if (status) throw new Error(`fal.ai refused the request for now (HTTP ${status}); nothing was submitted.`);
      throw new Error(left() ? 'fal.ai could not be reached; nothing was submitted.' : TOO_LATE);
    }
    // Anything else may be a running, billed job.
    call.unknown = handleFalError({ status }, 'submission');
  }
  throw new SubmitEnded('submitted');
}

/**
 * The fal key of the current call. In the app's worker, only the one its submission
 * came with: the process outlives a change of the key, so its environment says nothing.
 */
export function falKey(): string {
  const call = submitCall.getStore();
  return (call ? call.credential : process.env.FAL_KEY) || '';
}

/** Milliseconds in which the current call may still submit; undefined when nothing limits it. */
export function submitTimeLeft(): number | undefined {
  const call = submitCall.getStore();
  return call && Math.max(0, Math.floor(call.deadline - Date.now()));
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
export async function submitOnly(handler: () => Promise<any>, deadline: number, credential: string): Promise<SubmitOutcome> {
  const call: SubmitCall = { deadline, credential };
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
export function readFailure(error: any, job: FalJobRef): { ok: false; http_status: number; error: string } {
  return { ok: false, http_status: falStatus(error), error: handleFalError(error, { requestId: job.request_id }) };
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
