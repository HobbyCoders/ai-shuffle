/**
 * Owner password and "trusted LAN, no login" (backend: app/api/owner_login.py).
 */
import { api } from './client';

export interface OwnerStatus {
	/** An owner password exists on this worker. */
	password_set: boolean;
	/** This browser may create the first password (no password yet, direct local network). */
	setup_allowed: boolean;
	/** The blocking "set an owner password" step applies. */
	required: boolean;
	/** "Trusted LAN, no login" is on. */
	trusted_lan: boolean;
	/** This browser can sign in with the password here. */
	login_available: boolean;
	/** This browser can sign in with the HobbyCoders account here (older workers omit it). */
	account_sign_in?: boolean;
	/** It could, once this worker has an owner password. */
	account_sign_in_needs_password?: boolean;
	/** The worker was started by the desktop app. */
	desktop_handoff: boolean;
	min_length: number;
}

function isOwnerStatus(value: unknown): value is OwnerStatus {
	if (!value || typeof value !== 'object') return false;
	const v = value as Record<string, unknown>;
	return ['password_set', 'setup_allowed', 'required', 'trusted_lan', 'login_available']
		.every((key) => typeof v[key] === 'boolean');
}

/**
 * The owner status, or why it is missing: `unsupported` when the worker
 * predates owner passwords (no route, or a reply without the owner fields),
 * `unreachable` when no reply arrived at all (offline, refused, DNS), and
 * `error` with the HTTP status when the worker answered with any other error
 * (403, 429, 5xx).
 */
export type OwnerStatusFailure =
	| { ok: false; reason: 'unsupported' | 'unreachable' }
	| { ok: false; reason: 'error'; code: number };

export type OwnerStatusResult = { ok: true; status: OwnerStatus } | OwnerStatusFailure;

export async function fetchOwnerStatus(): Promise<OwnerStatusResult> {
	let body: unknown;
	try {
		body = await api.get<unknown>('/owner/status', { cache: 'no-store' });
	} catch (e: unknown) {
		const code = e && typeof e === 'object' && 'status' in e ? (e as { status: unknown }).status : null;
		if (code === 404 || code === 405) return { ok: false, reason: 'unsupported' };
		if (typeof code === 'number' && code > 0) return { ok: false, reason: 'error', code };
		return { ok: false, reason: 'unreachable' };
	}
	return isOwnerStatus(body) ? { ok: true, status: body } : { ok: false, reason: 'unsupported' };
}

/** Null when the worker does not answer or predates owner passwords. */
export async function getOwnerStatus(): Promise<OwnerStatus | null> {
	const result = await fetchOwnerStatus();
	return result.ok ? result.status : null;
}

export function createOwnerPassword(password: string): Promise<{ status: string }> {
	return api.post('/owner/password', { password });
}

export function changeOwnerPassword(currentPassword: string, password: string): Promise<{ status: string }> {
	return api.post('/owner/password', { password, current_password: currentPassword });
}

export function ownerLogin(password: string): Promise<{ status: string }> {
	return api.post('/owner/login', { password });
}

export function setTrustedLan(enabled: boolean): Promise<{ trusted_lan: boolean }> {
	return api.put('/owner/trusted-lan', { enabled });
}
