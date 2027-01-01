const ORG_TIERS = new Set(['contributor', 'org_admin', 'platform_admin']);

/** Whether the account is in a team. Everyone also has a personal org, which the UI doesn't mention. */
export function hasTeamOrg(orgs: readonly { personal?: boolean }[]): boolean {
	return orgs.some((org) => !org.personal);
}

/** Whether the Orgs tab belongs in the account's navigation. */
export function canShowOrgsNav(
	tier: string | null | undefined,
	orgs: readonly { personal: boolean }[],
	deletedOrgs: readonly unknown[] = [],
): boolean {
	if (tier != null && ORG_TIERS.has(tier)) return true;
	return hasTeamOrg(orgs) || deletedOrgs.length > 0;
}
