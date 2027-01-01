const ORG_TIERS = new Set(['contributor', 'org_admin', 'platform_admin']);

/** Whether the Orgs tab belongs in the account's navigation. */
export function canShowOrgsNav(
	tier: string | null | undefined,
	orgs: readonly { personal: boolean }[],
	deletedOrgs: readonly unknown[] = [],
): boolean {
	if (tier != null && ORG_TIERS.has(tier)) return true;
	return orgs.some((org) => !org.personal) || deletedOrgs.length > 0;
}
