import { create } from 'zustand';
import { getActiveOrgId, setActiveOrgId } from '@/lib/auth';

/** Active org store — tracks which org the user is currently working in. */

export interface OrgSummary {
	org_id: string;
	name: string;
	personal: boolean;
}

interface OrgsState {
	/** The user's org list (fetched from /api/orgs). */
	userOrgs: OrgSummary[];
	/** The currently active org_id. */
	activeOrgId: string;
}

/**
 * localStorage is unavailable during SSR/build prerender, so the initializer
 * falls back to '' there; loadUserOrgs() (client-side) revalidates it.
 */
export const useOrgs = create<OrgsState>(() => ({
	userOrgs: [],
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
		useOrgs.setState({ userOrgs: orgs });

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