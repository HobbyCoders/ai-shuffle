import { api } from './client';

/** Worker-local decisions, never inferred from account-hub registration. */
export interface WorkerDeviceConfirmation {
	device_id: string;
	hub_device_id: string;
	paired_client_id: string;
	mobile_record_id: string;
	device_name: string;
	platform: string;
	confirmation: 'pending' | 'approved' | 'denied';
	revoked_at: string | null;
	api_key_expires_at: string | null;
	/** Set while a browser or phone asks to be let in: what it shows, to compare. */
	browser_sign_in?: { match_code: string; client_ip: string; created_at: string; expires_at: string };
}

export function listWorkerDeviceConfirmations(): Promise<WorkerDeviceConfirmation[]> {
	return api.get('/mobile/hub/devices/confirmations', { cache: 'no-store' });
}

/** Names the request the owner looked at: the worker refuses an approval of any other with a 409. */
export function confirmWorkerDevice(device: WorkerDeviceConfirmation, approved: boolean) {
	return api.post<{ confirmation: 'approved' | 'denied' }>(
		`/mobile/hub/devices/${encodeURIComponent(device.device_id)}/confirmation`,
		{
			paired_client_id: device.paired_client_id,
			mobile_record_id: device.mobile_record_id,
			match_code: device.browser_sign_in?.match_code ?? null,
			approved
		}
	);
}
