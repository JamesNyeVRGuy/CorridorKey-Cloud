/** One finished-job toast per job, whether the news came by socket or by polling. */

export interface AnnouncedJob {
	id: string;
	status: string;
	error_message?: string | null;
}

export interface JobToasts {
	success(message: string): void;
	error(message: string): void;
	warning(message: string): void;
}

export function createJobAnnouncer(toast: JobToasts) {
	const announced = new Set<string>();
	let baselined = false;
	const isTerminal = (status: string) => status === 'completed' || status === 'failed' || status === 'cancelled';

	/** Toast a finished job unless it was already announced. Other states are ignored. */
	function announce(id: string, status: string, error?: string | null) {
		if (announced.has(id)) return;
		if (status === 'completed') toast.success(`Job completed: ${id}`);
		else if (status === 'failed') toast.error(`Job failed: ${error ?? id}`);
		else if (status === 'cancelled') toast.warning(`Job cancelled: ${id}`);
		else return;
		announced.add(id);
	}

	function markSeen(ids: Iterable<string>) {
		for (const id of ids) announced.add(id);
	}

	/** Seed existing history quietly, then announce every newly observed terminal job. */
	function observe(jobs: Iterable<AnnouncedJob>) {
		if (!baselined) {
			baselined = true;
			for (const job of jobs) if (isTerminal(job.status)) announced.add(job.id);
			return;
		}
		for (const job of jobs) if (isTerminal(job.status)) announce(job.id, job.status, job.error_message);
	}

	return { announce, observe, markSeen };
}
