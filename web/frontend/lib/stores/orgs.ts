import { create } from 'zustand';
import { getActiveOrgId, setActiveOrgId } from '@/lib/auth';

/** Active org store — tracks which org the user is currently working in. */

export interface OrgSummary {
	org_id: string;
	name: string;
	personal: boolean;
}

export interface DeletedOrgSummary {
	org_id: string;
	name: string;
	deleted_at: number;
	purge_at: number;
}

interface OrgsState {
	/** The user's org list (fetched from /api/orgs). */
	userOrgs: OrgSummary[];
	/** Soft-deleted team orgs owned by the user that can still be restored. */
	deletedOrgs: DeletedOrgSummary[];
	/** Server-configured grace period before deleted org clips are purged. */
	deleteGraceDays: number | null;
	/** The currently active org_id. */
	activeOrgId: string;
}

/**
 * localStorage is unavailable during SSR/build prerender, so the initializer
 * falls back to '' there; loadUserOrgs() (client-side) revalidates it.
 */
export const useOrgs = create<OrgsState>(() => ({
	userOrgs: [],
	deletedOrgs: [],
	deleteGraceDays: null,
	activeOrgId: typeof window !== 'undefined' ? (getActiveOrgId() ?? '') : '',
}));

/** Switch the active org. Persists to localStorage and updates the store. */
export function switchOrg(orgId: string): void {
	setActiveOrgId(orgId);
	useOrgs.setState({ activeOrgId: orgId });
}

/** Load user's orgs from the API and ensure activeOrgId is valid. */
export async function loadUserOrgs(fetchFn: typeof fetch = fetch): Promise<void> {
	try {
		const token = localStorage.getItem('ck:auth_token');
		const headers: Record<string, string> = {};
		if (token) headers['Authorization'] = `Bearer ${token}`;
		const res = await fetchFn('/api/orgs', { headers });
		if (!res.ok) return;
		const data = await res.json();
		const orgs: OrgSummary[] = (data.orgs ?? []).map((o: Record<string, unknown>) => ({
			org_id: o.org_id as string,
			name: o.name as string,
			personal: o.personal as boolean,
		}));
		const deletedOrgs: DeletedOrgSummary[] = Array.isArray(data.deleted_orgs)
			? (data.deleted_orgs as Record<string, unknown>[]).map((o) => ({
					org_id: o.org_id as string,
					name: o.name as string,
					deleted_at: o.deleted_at as number,
					purge_at: o.purge_at as number,
				}))
			: [];
		const deleteGraceDays =
			typeof data.org_delete_grace_days === 'number' && Number.isFinite(data.org_delete_grace_days)
				? data.org_delete_grace_days
				: null;
		useOrgs.setState({ userOrgs: orgs, deletedOrgs, deleteGraceDays });

		// Validate active org — if not set or no longer a member, default to personal
		const current = getActiveOrgId();
		const valid = orgs.some((o) => o.org_id === current);
		if (!valid && orgs.length > 0) {
			const personal = orgs.find((o) => o.personal) ?? orgs[0];
			switchOrg(personal.org_id);
		} else if (current) {
			useOrgs.setState({ activeOrgId: current });
		}
	} catch {
		// ignore — orgs page handles errors
	}
}