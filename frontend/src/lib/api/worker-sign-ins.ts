/**
 * Each worker's own provider sign-ins, seen and repaired from any worker.
 *
 * Claude Code's subscription sign-in and Antigravity's stored Google sign-in
 * live on the machine where they were made. These calls read them on every
 * worker and run one sign-in step on the chosen worker: its own
 * `claude auth login` terminal, or its own Antigravity sign-in. API keys and
 * other subscriptions are shared settings and need none of this.
 */
import { api } from './client';
import type { ClaudeCliLoginState } from './claude-cli';

export interface WorkerClaudeSignIn {
	installed: boolean;
	signed_in: boolean | null;
	email: string | null;
	plan: string | null;
	status_available: boolean;
	/** That worker can run `claude auth login` in its own terminal. */
	terminal: boolean;
	login_running: boolean;
}

export interface WorkerAgySignIn {
	provider_id: string;
	/** What Google's binary last answered on that worker. */
	signed_in: boolean;
	pending_login: boolean;
}

export interface WorkerSignInStatus {
	claude: WorkerClaudeSignIn | null;
	antigravity_installed: boolean | null;
	antigravity: WorkerAgySignIn[];
}

export type SignInOutcome = 'ok' | 'offline' | 'unsupported' | 'refused' | 'uncertain';

export interface AgyLoginState {
	login_id: string | null;
	provider_id: string | null;
	state: string;
	url: string | null;
	message: string | null;
}

export interface SignInResult {
	outcome: SignInOutcome;
	message: string | null;
	status: WorkerSignInStatus | null;
	terminal: ClaudeCliLoginState | null;
	agy: AgyLoginState | null;
}

export interface WorkerSignIns extends SignInResult {
	device_id: string;
	device_name: string;
	is_self: boolean;
	online: boolean;
}

export type SignInStep =
	| { operation: 'status' }
	| { operation: 'claude-login'; step: 'start' | 'read' | 'cancel'; offset?: number }
	| { operation: 'claude-login'; step: 'send'; text: string; offset: number }
	| { operation: 'agy-login'; step: 'start' | 'state' | 'cancel'; provider_id: string; login_id?: string }
	| { operation: 'agy-login'; step: 'complete'; provider_id: string; login_id: string; code: string }
	| { operation: 'agy-check'; provider_id: string };

/** `fresh` asks each worker's CLI again instead of a reading up to a minute old. */
export const getWorkerSignIns = (fresh = false) =>
	api.get<{ workers: WorkerSignIns[] }>(`/settings/worker-sign-ins${fresh ? '?fresh=true' : ''}`, { cache: 'no-store' });

export const signInStep = (deviceId: string, step: SignInStep) =>
	api.post<SignInResult>(`/settings/worker-sign-ins/${encodeURIComponent(deviceId)}`, step);

/** Why a step reached no answer, in the user's words; null when it did. */
export function outcomeMessage(result: Pick<SignInResult, 'outcome' | 'message'>, worker: string): string | null {
	switch (result.outcome) {
		case 'ok':
			return null;
		case 'offline':
			return `${worker} is offline. Nothing was sent.`;
		case 'unsupported':
			return `${worker} runs an older AI Shuffle. Update it to sign in from here.`;
		case 'refused':
			return result.message || `${worker} refused the request.`;
		default:
			return `No answer from ${worker}. It may have run; check again.`;
	}
}

/** A failed step as an Error for the sign-in views. */
export async function signInStepOrThrow(deviceId: string, worker: string, step: SignInStep): Promise<SignInResult> {
	const result = await signInStep(deviceId, step);
	const problem = outcomeMessage(result, worker);
	if (problem) throw new Error(problem);
	return result;
}
