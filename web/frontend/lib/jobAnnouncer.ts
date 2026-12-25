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
	const shownRunning = new Set<string>();
	const announced = new Set<string>();

	/** Toast a finished job unless it was already announced. Other states are ignored. */
	function announce(id: string, status: string, error?: string | null) {
		if (announced.has(id)) return;
		if (status === 'completed') toast.success(`Job completed: ${id}`);
		else if (status === 'failed') toast.error(`Job failed: ${error ?? id}`);
		else if (status === 'cancelled') toast.warning(`Job cancelled: ${id}`);
		else return;
		announced.add(id);
	}

	/** Feed every job now on display: announces those last shown as running. */
	function observe(jobs: Iterable<AnnouncedJob>) {
		for (const job of jobs) {
			if (job.status === 'running') shownRunning.add(job.id);
			else if (shownRunning.has(job.id)) announce(job.id, job.status, job.error_message);
		}
	}

	return { announce, observe };
}
