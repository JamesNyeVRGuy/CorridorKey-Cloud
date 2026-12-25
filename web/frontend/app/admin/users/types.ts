/** Shapes from the auth v2 admin contract (/api/admin/users, /api/admin/users/overview). */
export interface UserRecord {
	user_id: string;
	email: string;
	tier: string;
	name: string;
	company: string;
	role: string;
	use_case: string;
	signed_up_at: number;
	banned: boolean;
	banned_at: number | null;
	banned_by: string | null;
	ban_reason: string | null;
	orgs?: { org_id: string; name: string }[];
}

export interface FlagReason {
	code: string;
	detail: string;
	related_user_ids: string[];
}

export interface Overview {
	counts: { total: number; pending: number; banned: number; new_7d: number };
	top_users: { user: UserRecord; jobs: number; frames: number; credits_used: number }[];
	new_accounts: UserRecord[];
	flagged: { user: UserRecord; reasons: FlagReason[] }[];
}

export function displayName(u: { name?: string; email: string }): string {
	return u.name?.trim() || u.email;
}

export function timeAgo(ts: number | null | undefined): string {
	if (!ts) return '—';
	const seconds = Math.floor(Date.now() / 1000 - ts);
	if (seconds < 60) return 'just now';
	if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
	if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ago`;
	return `${Math.floor(seconds / 86400)}d ago`;
}
