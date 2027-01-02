/** My nodes: types from /api/farm/my-nodes and the wording and visibility rules built on them. */

export interface NodeAlert {
	ip: string;
	previous_ip: string;
	at: number;
	both_active: boolean;
	/** New addresses not yet confirmed, newest first, at most 5. */
	addresses: { ip: string; at: number }[];
	/** How many more there are than `addresses` lists. */
	more: number;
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

/** The server names the node only while it still belongs to this token. */
export const usesNode = (token: MyNode) => token.node_id !== null && token.node_name !== null;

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

const hasSeveral = (alert: NodeAlert) => alert.addresses.length + alert.more > 1;

/** One line per address when there are several; show it with `white-space: pre-line`. */
export function alertText(alert: NodeAlert, format?: TimeFormat): string {
	const address = ({ ip, at }: { ip: string; at: number }) => `${ip}, ${formatTime(at, format)}`;
	const copied = `It is in use from two addresses at once (${alert.previous_ip} and ${alert.ip}), so it was probably copied.`;
	if (!hasSeveral(alert)) {
		const seen = `Used from a new address: ${address(alert.addresses[0] ?? alert)}`;
		return alert.both_active ? `${seen}. ${copied}` : seen;
	}
	const lines = ['Used from new addresses:', ...alert.addresses.map(address)];
	if (alert.more > 0) lines.push(`and ${alert.more} more`);
	if (alert.both_active) lines.push(copied);
	lines.push('Confirm only if all of these are yours.');
	return lines.join('\n');
}

export const confirmAlertLabel = (alert: NodeAlert) => (hasSeveral(alert) ? 'These were all me' : 'This was me');

export const REROLL_WARNING = [
	'The current token stops working right away. Update CK_AUTH_TOKEN on the node with the new one.',
	'If the node is working on a job, wait until it is done: the job would start again elsewhere.',
].join(' ');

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
