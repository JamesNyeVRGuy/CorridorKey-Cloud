import { create } from 'zustand';
import { authFetch } from '@/lib/api';
import { getActiveOrgId } from '@/lib/auth';

interface CreditsState {
	/** Remaining credit seconds for orgId. null = no limit or unavailable. */
	availableSeconds: number | null;
	/** Org that availableSeconds was fetched for. */
	orgId: string | null;
	/** Whether sign-in (and therefore org credits) is enabled on the server. */
	authEnabled: boolean;
}

export const useCredits = create<CreditsState>(() => ({
	availableSeconds: null,
	orgId: null,
	authEnabled: false,
}));

let requestSeq = 0;

/** Fetch the active org's credit balance and store it. */
export async function refreshCredits(): Promise<void> {
	const seq = ++requestSeq;
	const orgId = getActiveOrgId();
	if (!orgId) {
		if (seq === requestSeq) useCredits.setState({ availableSeconds: null, orgId: null });
		return;
	}
	try {
		const res = await authFetch(`/api/orgs/${orgId}/credits`);
		if (seq !== requestSeq) return;
		if (!res.ok) {
			if (useCredits.getState().orgId !== orgId) {
				useCredits.setState({ availableSeconds: null, orgId });
			}
			return;
		}
		const credits = (await res.json()) as { available_seconds: number | null };
		if (seq !== requestSeq) return;
		useCredits.setState({
			availableSeconds: credits.available_seconds ?? null,
			orgId,
		});
	} catch {
		if (seq === requestSeq && useCredits.getState().orgId !== orgId) {
			useCredits.setState({ availableSeconds: null, orgId });
		}
	}
}
