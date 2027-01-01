/** My nodes: types from /api/farm/my-nodes and the wording and visibility rules built on them. */

export interface NodeAlert {
	ip: string;
	previous_ip: string;
	at: number;
	both_active: boolean;
}

export interface MyNode {
	token_preview: string;
	label: string;
	org_id: string;
	org_name: string;
	personal: boolean;
	created_at: number;
	/** Unix seconds, 0 when never used. */
	last_used_at: number;
	node_id: string | null;
	node_name: string | null;
	node_status: 'online' | 'busy' | 'offline' | null;
	last_ip: string | null;
	revoked: boolean;
	alert: NodeAlert | null;
}

export interface OpenAlert extends NodeAlert {
	token_preview: string;
	label: string;
	node_name: string | null;
}

export interface TimeFormat {
	locale?: string;
	timeZone?: string;
}

/** Some responses give the preview as the first 8 characters plus "..."; URLs take the bare 8. */
export const barePreview = (preview: string) => preview.replace(/\.+$/, '');

export const tokenPath = (preview: string) => `/api/farm/tokens/${encodeURIComponent(barePreview(preview))}`;

const STATUS_TEXT = { online: 'Online', busy: 'Busy', offline: 'Offline' } as const;

export function nodeStatusText(status: MyNode['node_status']): string {
	return status ? STATUS_TEXT[status] : 'Never connected';
}

export function formatTime(seconds: number, { locale, timeZone }: TimeFormat = {}): string {
	if (!Number.isFinite(seconds) || seconds <= 0) return 'Never';
	return new Date(seconds * 1000).toLocaleString(locale, {
		month: 'short',
		day: 'numeric',
		hour: 'numeric',
		minute: '2-digit',
		...(timeZone ? { timeZone } : {}),
	});
}

export function alertText(alert: NodeAlert, format?: TimeFormat): string {
	const seen = `Used from a new address: ${alert.ip}, ${formatTime(alert.at, format)}`;
	if (!alert.both_active) return seen;
	return `${seen}. It is in use from two addresses at once (${alert.previous_ip} and ${alert.ip}), so it was probably copied.`;
}

const SIGN_IN_PATHS = ['/login', '/signup', '/pending', '/auth/'];

export interface PopupState {
	alertCount: number;
	pathname: string;
	/** "Later" was chosen in this browser session. */
	later: boolean;
	otherDialogOpen: boolean;
}

export function canOpenAlertPopup({ alertCount, pathname, later, otherDialogOpen }: PopupState): boolean {
	if (alertCount < 1 || later || otherDialogOpen) return false;
	return !SIGN_IN_PATHS.some((p) => pathname.startsWith(p));
}
