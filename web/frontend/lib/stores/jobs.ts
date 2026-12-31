import { create } from 'zustand';
import type { Job } from '@/lib/api';
import { api } from '@/lib/api';

const DISMISSED_KEY = 'ck:dismissed_jobs';
let markDismissedSeen: ((ids: Iterable<string>) => void) | undefined;

export function registerDismissedJobsSeen(marker: (ids: Iterable<string>) => void) {
	markDismissedSeen = marker;
}

function loadDismissed(): Set<string> {
	try {
		const raw = localStorage.getItem(DISMISSED_KEY);
		return raw ? new Set(JSON.parse(raw)) : new Set();
	} catch {
		return new Set();
	}
}

function saveDismissed(ids: Set<string>) {
	// Keep only last 500 to avoid unbounded localStorage growth
	const arr = [...ids].slice(-500);
	localStorage.setItem(DISMISSED_KEY, JSON.stringify(arr));
}

interface JobsState {
	currentJob: Job | null;
	runningJobs: Job[];
	queuedJobs: Job[];
	jobHistory: Job[];
	jobStartedAt: number | null;
	loaded: boolean;
	error: string | null;
}

export const useJobs = create<JobsState>(() => ({
	currentJob: null,
	runningJobs: [],
	queuedJobs: [],
	jobHistory: [],
	jobStartedAt: null,
	loaded: false,
	error: null,
}));

/** Dismiss a job from local history (server still keeps it). */
export function dismissJob(jobId: string) {
	const dismissed = loadDismissed();
	dismissed.add(jobId);
	saveDismissed(dismissed);
	// Update the store immediately
	useJobs.setState((s) => ({ jobHistory: s.jobHistory.filter((j) => j.id !== jobId) }));
}

/** Clear all dismissed jobs (show everything again). */
export function clearDismissed() {
	markDismissedSeen?.(loadDismissed());
	localStorage.removeItem(DISMISSED_KEY);
	refreshJobs();
}

/** Number of active (running + queued) jobs. Components should read this via a
 *  selector, e.g. `useJobs((s) => s.runningJobs.length + s.queuedJobs.length)`. */
export function activeJobCount(): number {
	const s = useJobs.getState();
	return s.runningJobs.length + s.queuedJobs.length;
}

let refreshPending = false;

export async function refreshJobs() {
	if (refreshPending) return;
	refreshPending = true;
	try {
		const res = await api.jobs.list();
		const prev = useJobs.getState().currentJob;

		// Track when a new job starts running
		let jobStartedAt: number | null = null;
		if (res.current && (!prev || prev.id !== res.current.id)) {
			jobStartedAt = Date.now();
		}

		// Filter out locally dismissed jobs
		const dismissed = loadDismissed();

		useJobs.setState({
			currentJob: res.current,
			runningJobs: res.running ?? (res.current ? [res.current] : []),
			queuedJobs: res.queued,
			jobHistory: dismissed.size > 0 ? res.history.filter((j: Job) => !dismissed.has(j.id)) : res.history,
			jobStartedAt,
			loaded: true,
			error: null,
		});
	} catch (e) {
		// Keep loaded data on background refresh failures; record error for
		// pages that have not loaded yet.
		useJobs.setState({ error: e instanceof Error ? e.message : String(e) });
	} finally {
		refreshPending = false;
	}
}

/**
 * Update a job from a WebSocket message.
 * Returns true if the job was found and updated, false if not.
 */
export function updateJobFromWS(jobId: string, updates: Partial<Job>): boolean {
	let found = false;

	// Check running jobs
	useJobs.setState((s) => ({
		runningJobs: s.runningJobs.map((j) => {
			if (j.id === jobId) {
				found = true;
				return { ...j, ...updates };
			}
			return j;
		}),
	}));

	// Also update currentJob for backward compat
	useJobs.setState((s) => {
		if (s.currentJob && s.currentJob.id === jobId) {
			found = true;
			return { currentJob: { ...s.currentJob, ...updates } };
		}
		return {};
	});

	if (!found) {
		useJobs.setState((s) => ({
			queuedJobs: s.queuedJobs.map((j) => {
				if (j.id === jobId) {
					found = true;
					return { ...j, ...updates };
				}
				return j;
			}),
		}));
	}

	if (!found) {
		useJobs.setState((s) => ({
			jobHistory: s.jobHistory.map((j) => {
				if (j.id === jobId) {
					found = true;
					return { ...j, ...updates };
				}
				return j;
			}),
		}));
	}

	return found;
}
