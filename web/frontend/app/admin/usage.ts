/** One day or month from GET /api/admin/usage. Kinds are in GPU hours. */
export type UsageBucket = {
	/** First day, YYYY-MM-DD in UTC. */
	start: string;
	monthly: number;
	starter: number;
	/** Negative when more was taken back than given. */
	admin: number;
	granted: number;
	node: number;
	used: number;
	failed: number;
	jobs: number;
	failed_jobs: number;
	active_orgs: number;
};

export interface Usage {
	series: (UsageBucket & { signups: number })[];
	this_month: UsageBucket;
	last_month: UsageBucket;
	monthly_grant: { accounts: number; hours_each: number; hours_total: number };
}

export const hours = (n: number) =>
	`${n.toLocaleString(undefined, { maximumFractionDigits: Math.abs(n) < 10 ? 1 : 0 })}h`;
