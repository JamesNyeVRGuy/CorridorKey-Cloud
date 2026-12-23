'use client';

import { useEffect, useMemo, useState } from 'react';
import Link from 'next/link';
import { api } from '@/lib/api';
import type { Job } from '@/lib/api';
import { getStoredUser } from '@/lib/auth';
import { useJobs, refreshJobs, clearDismissed } from '@/lib/stores/jobs';
import { toast } from '@/lib/stores/toasts';
import { useLiveUpdates } from '@/lib/useLiveUpdates';
import { EmptyState, LoadError, LoadingState } from '@/components/AsyncState';
import ConfirmDialog from '@/components/ConfirmDialog';
import JobRow from '@/components/JobRow';
import ProgressBar from '@/components/ProgressBar';
import styles from './page.module.css';

interface ShardGroup {
	group_id: string;
	clip_name: string;
	shards: Job[];
	current_frame: number;
	total_frames: number;
	phase?: Job['phase'];
	phase_current?: number;
	phase_total?: number;
	completed: number;
	running: number;
	failed: number;
}

type Tab = 'running' | 'queue' | 'history';

const jobTypes = [
	{ value: 'all', label: 'All types' },
	{ value: 'inference', label: 'Inference' },
	{ value: 'video_extract', label: 'Extract' },
	{ value: 'video_stitch', label: 'Stitch' },
	{ value: 'preview_reprocess', label: 'Preview' },
];

const jobTypeLabels = new Map(jobTypes.map((t) => [t.value, t.label]));

function groupShards(jobs: Job[]): (Job | ShardGroup)[] {
	const seen = new Set<string>();
	const deduped: Job[] = [];
	for (const job of jobs) {
		if (!seen.has(job.id)) {
			seen.add(job.id);
			deduped.push(job);
		}
	}
	const groups = new Map<string, Job[]>();
	const singles: Job[] = [];
	for (const job of deduped) {
		if (job.shard_group && job.shard_total > 1) {
			const list = groups.get(job.shard_group) ?? [];
			list.push(job);
			groups.set(job.shard_group, list);
		} else {
			singles.push(job);
		}
	}
	const result: (Job | ShardGroup)[] = [];
	for (const [group_id, shards] of groups) {
		const activeShards = shards.filter((j) => j.status === 'running');
		const allFirstPass =
			activeShards.length > 0 && activeShards.every((j) => j.phase === 'first_pass');
		const allUploading =
			activeShards.length > 0 && activeShards.every((j) => j.phase === 'uploading');
		const allKeying =
			activeShards.length > 0 && activeShards.every((j) => j.phase === 'keying');
		const phase: Job['phase'] = allFirstPass
			? 'first_pass'
			: allUploading
				? 'uploading'
				: allKeying
					? 'keying'
					: '';
		result.push({
			group_id,
			clip_name: shards[0].clip_name,
			shards: shards.sort((a, b) => a.shard_index - b.shard_index),
			current_frame: shards.reduce((s, j) => s + j.current_frame, 0),
			total_frames: shards.reduce((s, j) => s + j.total_frames, 0),
			phase,
			phase_current:
				allFirstPass || allUploading
					? activeShards.reduce((s, j) => s + (j.phase_current ?? 0), 0)
					: undefined,
			phase_total:
				allFirstPass || allUploading
					? activeShards.reduce((s, j) => s + (j.phase_total ?? 0), 0)
					: undefined,
			completed: shards.filter((j) => j.status === 'completed').length,
			running: shards.filter((j) => j.status === 'running').length,
			failed: shards.filter((j) => j.status === 'failed').length,
		});
	}
	result.push(...singles);
	return result;
}

function isShardGroup(item: Job | ShardGroup): item is ShardGroup {
	return 'group_id' in item;
}

export default function JobsPage() {
	useLiveUpdates(['jobs']);
	const runningJobs = useJobs((s) => s.runningJobs);
	const queuedJobs = useJobs((s) => s.queuedJobs);
	const jobHistory = useJobs((s) => s.jobHistory);
	const loaded = useJobs((s) => s.loaded);
	const error = useJobs((s) => s.error);

	const [confirmCancelOpen, setConfirmCancelOpen] = useState(false);
	const [expandedGroups, setExpandedGroups] = useState<Set<string>>(new Set());
	const [activeTab, setActiveTab] = useState<Tab>('running');

	// Filters
	const [searchQuery, setSearchQuery] = useState('');
	const [typeFilter, setTypeFilter] = useState('all');
	const [statusFilter, setStatusFilter] = useState('all'); // history tab
	const [orgFilter, setOrgFilter] = useState('all');
	const [orgList, setOrgList] = useState<{ org_id: string; name: string }[]>([]);
	// Resolved after mount: reads localStorage, so it must not run during first render.
	const [isAdmin, setIsAdmin] = useState(false);

	// Load orgs for admin filter
	useEffect(() => {
		const admin = getStoredUser()?.tier === 'platform_admin';
		setIsAdmin(admin);
		if (!admin) return;
		let cancelled = false;
		fetch('/api/admin/orgs', {
			headers: { Authorization: `Bearer ${localStorage.getItem('ck:auth_token')}` },
		})
			.then((r) => r.json())
			.then((data) => {
				if (!cancelled) setOrgList(data.orgs ?? []);
			})
			.catch(() => {});
		return () => {
			cancelled = true;
		};
	}, []);

	function clearFilters() {
		setSearchQuery('');
		setTypeFilter('all');
		setStatusFilter('all');
		setOrgFilter('all');
	}

	async function handleConfirmCancelAll() {
		const count = runningJobs.length + queuedJobs.length;
		try {
			await api.jobs.cancelAll();
		} catch (e) {
			toast.error(e instanceof Error ? e.message : String(e));
			throw e;
		}
		toast.success(
			count === 1 ? 'Cancelled 1 active job' : `Cancelled ${count} active jobs`,
		);
		setConfirmCancelOpen(false);
		await refreshJobs();
	}

	function toggleGroup(groupId: string) {
		setExpandedGroups((prev) => {
			const next = new Set(prev);
			if (next.has(groupId)) next.delete(groupId);
			else next.add(groupId);
			return next;
		});
	}

	const filtered = useMemo(() => {
		const matches = (job: Job): boolean => {
			if (searchQuery) {
				const q = searchQuery.toLowerCase();
				if (!job.clip_name.toLowerCase().includes(q) && !job.id.toLowerCase().includes(q))
					return false;
			}
			if (typeFilter !== 'all' && job.job_type !== typeFilter) return false;
			if (activeTab === 'history' && statusFilter !== 'all' && job.status !== statusFilter)
				return false;
			if (isAdmin && orgFilter !== 'all' && job.org_id !== orgFilter) return false;
			return true;
		};
		return {
			running: groupShards(runningJobs.filter(matches)),
			queued: groupShards(queuedJobs.filter(matches)),
			history: groupShards(jobHistory.filter(matches)),
		};
	}, [runningJobs, queuedJobs, jobHistory, searchQuery, typeFilter, statusFilter, orgFilter, isAdmin, activeTab]);

	const activeTabUnfiltered =
		activeTab === 'running' ? runningJobs : activeTab === 'queue' ? queuedJobs : jobHistory;

	const filtersActive =
		searchQuery !== '' ||
		typeFilter !== 'all' ||
		statusFilter !== 'all' ||
		orgFilter !== 'all';

	const showFilterBar = loaded && (activeTabUnfiltered.length > 0 || filtersActive);

	const typesInTab = useMemo(() => {
		const present = new Set(activeTabUnfiltered.map((j) => j.job_type));
		const known = jobTypes.slice(1).filter((t) => present.has(t.value));
		const knownValues = new Set(known.map((t) => t.value));
		const unknown = [...present]
			.filter((v) => !knownValues.has(v))
			.map((v) => ({ value: v, label: v }));
		const options = [jobTypes[0], ...known, ...unknown];
		if (typeFilter !== 'all' && !present.has(typeFilter)) {
			options.push({
				value: typeFilter,
				label: jobTypeLabels.get(typeFilter) ?? typeFilter,
			});
		}
		return options;
	}, [activeTabUnfiltered, typeFilter]);

	const distinctTabTypes = useMemo(
		() => new Set(activeTabUnfiltered.map((j) => j.job_type)).size,
		[activeTabUnfiltered],
	);
	const showTypeSelect = distinctTabTypes >= 2 || typeFilter !== 'all';

	const runningCount = runningJobs.length;
	const queuedCount = queuedJobs.length;
	const totalActive = runningCount + queuedCount;
	const hasActive = totalActive > 0;
	const showBulkCancel =
		loaded && isAdmin && hasActive && (activeTab === 'running' || activeTab === 'queue');

	function renderFilteredEmpty() {
		return (
			<EmptyState
				title="No jobs match your filters"
				hint="Try adjusting or clearing your search and filters."
				action={
					<div className={styles['empty-actions']}>
						<button type="button" className={styles['btn-ghost']} onClick={clearFilters}>
							Clear filters
						</button>
					</div>
				}
			/>
		);
	}

	function renderTabEmpty(tab: Tab) {
		if (tab === 'running') {
			return (
				<EmptyState
					title="No jobs running"
					hint="Start processing a clip from Projects to see active jobs here."
					action={
						<div className={styles['empty-actions']}>
							<Link href="/clips" className={styles['btn-primary']}>
								Browse projects
							</Link>
							{queuedCount > 0 ? (
								<button
									type="button"
									className={styles['btn-link']}
									onClick={() => setActiveTab('queue')}
								>
									View queue ({queuedCount})
								</button>
							) : jobHistory.length > 0 ? (
								<button
									type="button"
									className={styles['btn-link']}
									onClick={() => setActiveTab('history')}
								>
									View job history ({jobHistory.length})
								</button>
							) : null}
						</div>
					}
				/>
			);
		}
		if (tab === 'queue') {
			return (
				<EmptyState
					title="Queue is empty"
					hint="No jobs are waiting to run right now."
					action={
						<div className={styles['empty-actions']}>
							<Link href="/clips" className={styles['btn-primary']}>
								Browse projects
							</Link>
						</div>
					}
				/>
			);
		}
		return (
			<EmptyState
				title="No job history yet"
				hint="Completed, failed, and cancelled jobs will appear here."
				action={
					<div className={styles['empty-actions']}>
						<Link href="/clips" className={styles['btn-primary']}>
							Browse projects
						</Link>
					</div>
				}
			/>
		);
	}

	function renderGroup(
		g: ShardGroup,
		dotStyle: React.CSSProperties,
		info: string,
		withProgress: boolean,
		renderShard: (job: Job, idx: number) => React.ReactNode,
	) {
		const open = expandedGroups.has(g.group_id);
		return (
			<div key={`g-${g.group_id}`}>
				<button
					type="button"
					className={styles['shard-group']}
					data-tour="jobs-shards"
					onClick={() => toggleGroup(g.group_id)}
					aria-expanded={open}
				>
					<div className={styles['shard-group-header']}>
						<span className={styles['type-dot']} style={dotStyle} />
						<span className={`${styles['shard-group-label']} mono`}>SHARDED</span>
						<span className={styles['shard-group-clip']}>{g.clip_name}</span>
						<span className={`${styles['shard-group-info']} mono`}>{info}</span>
						<span className={`${styles['shard-group-expand']} mono`}>{open ? '▲' : '▼'}</span>
					</div>
					{withProgress && (
						<ProgressBar
							current={g.current_frame}
							total={g.total_frames}
							phase={g.phase}
							phaseCurrent={g.phase_current}
							phaseTotal={g.phase_total}
						/>
					)}
				</button>
				{open && g.shards.map((job, j) => renderShard(job, j))}
			</div>
		);
	}

	const tabClass = (t: Tab) => `${styles.tab} ${activeTab === t ? styles.active : ''} mono`;

	return (
		<div className={styles.page}>
			<div className={styles['page-header']} data-tour="jobs-sections">
				<h1 className={styles['page-title']}>Jobs</h1>
				<div className={styles['header-actions']}>
					<button type="button" className={styles['btn-ghost']} onClick={() => refreshJobs()}>
						<svg width="14" height="14" viewBox="0 0 14 14" fill="none">
							<path
								d="M12 7a5 5 0 11-1.5-3.5M12 2v3h-3"
								stroke="currentColor"
								strokeWidth="1.3"
								strokeLinecap="round"
								strokeLinejoin="round"
							/>
						</svg>
						Refresh
					</button>
				</div>
			</div>

			{/* Tabs */}
			<div className={styles.tabs}>
				<button type="button" className={tabClass('running')} onClick={() => setActiveTab('running')}>
					Running
					{runningCount > 0 && <span className={styles['tab-badge']}>{runningCount}</span>}
				</button>
				<button type="button" className={tabClass('queue')} onClick={() => setActiveTab('queue')}>
					Queue
					{queuedCount > 0 && <span className={styles['tab-badge']}>{queuedCount}</span>}
				</button>
				<button type="button" className={tabClass('history')} onClick={() => setActiveTab('history')}>
					History
					{jobHistory.length > 0 && <span className={styles['tab-badge']}>{jobHistory.length}</span>}
				</button>
			</div>

			{/* Filter bar */}
			{showFilterBar && (
				<div className={styles['filter-bar']}>
					<input
						type="text"
						className={`${styles['filter-search']} mono`}
						placeholder="Search clip name or job ID..."
						aria-label="Search jobs by clip name or job ID"
						value={searchQuery}
						onChange={(e) => setSearchQuery(e.target.value)}
					/>
					{showTypeSelect && (
						<select
							className={`${styles['filter-select']} mono`}
							aria-label="Filter by job type"
							value={typeFilter}
							onChange={(e) => setTypeFilter(e.target.value)}
						>
							{typesInTab.map((t) => (
								<option key={t.value} value={t.value}>
									{t.label}
								</option>
							))}
						</select>
					)}
					{activeTab === 'history' && (
						<select
							className={`${styles['filter-select']} mono`}
							aria-label="Filter by status"
							value={statusFilter}
							onChange={(e) => setStatusFilter(e.target.value)}
						>
							<option value="all">All statuses</option>
							<option value="completed">Completed</option>
							<option value="failed">Failed</option>
							<option value="cancelled">Cancelled</option>
						</select>
					)}
					{isAdmin && orgList.length > 0 && (
						<select
							className={`${styles['filter-select']} mono`}
							aria-label="Filter by organization"
							value={orgFilter}
							onChange={(e) => setOrgFilter(e.target.value)}
						>
							<option value="all">All orgs</option>
							{orgList.map((org) => (
								<option key={org.org_id} value={org.org_id}>
									{org.name}
								</option>
							))}
						</select>
					)}
				</div>
			)}

			{/* Tab content */}
			{!loaded ? (
				error ? (
					<LoadError
						title="Could not load jobs"
						message={error}
						onRetry={refreshJobs}
					/>
				) : (
					<LoadingState label="Loading jobs" rows={3} />
				)
			) : (
				<>
					{activeTab === 'running' &&
						(filtered.running.length > 0 ? (
							<div className={styles['job-list']} data-tour="jobs-running">
								{filtered.running.map((item) =>
									isShardGroup(item) ? (
										renderGroup(
											item,
											{
												background:
													item.phase === 'uploading'
														? 'var(--progress-uploading)'
														: item.phase === 'first_pass'
															? 'var(--progress-prepass)'
															: 'var(--state-running)',
												boxShadow: `0 0 6px ${
													item.phase === 'uploading'
														? 'var(--progress-uploading)'
														: item.phase === 'first_pass'
															? 'var(--progress-prepass)'
															: 'var(--state-running)'
												}`,
											},
											`${item.completed}/${item.shards.length} GPUs done`,
											true,
											(job) => <JobRow key={job.id} job={job} showCancel />,
										)
									) : (
										<JobRow key={item.id} job={item} showCancel />
									),
								)}
							</div>
						) : runningCount > 0 ? (
							renderFilteredEmpty()
						) : (
							renderTabEmpty('running')
						))}

					{activeTab === 'queue' &&
						(filtered.queued.length > 0 ? (
							<div className={styles['job-list']} data-tour="jobs-running">
								{filtered.queued.map((item, i) =>
									isShardGroup(item) ? (
										renderGroup(
											item,
											{ background: 'var(--state-queued)' },
											`${item.shards.length} shards queued`,
											false,
											(job, j) => <JobRow key={job.id} job={job} showCancel queueIndex={j} />,
										)
									) : (
										<JobRow key={item.id} job={item} showCancel queueIndex={i} />
									),
								)}
							</div>
						) : queuedCount > 0 ? (
							renderFilteredEmpty()
						) : (
							renderTabEmpty('queue')
						))}

					{activeTab === 'history' && (
						<>
							<div className={styles['history-header']}>
								<button type="button" className={`${styles['clear-btn']} mono`} onClick={clearDismissed}>
									SHOW ALL
								</button>
							</div>
							{filtered.history.length > 0 ? (
								<div className={styles['job-list']} data-tour="jobs-running">
									{filtered.history.map((item) =>
										isShardGroup(item) ? (
											renderGroup(
												item,
												{
													background: item.failed > 0 ? 'var(--state-failed)' : 'var(--state-complete)',
												},
												`${item.completed}/${item.shards.length} done${item.failed > 0 ? `, ${item.failed} failed` : ''}`,
												false,
												(job) => <JobRow key={job.id} job={job} showDismiss />,
											)
										) : (
											<JobRow key={item.id} job={item} showDismiss />
										),
									)}
								</div>
							) : jobHistory.length > 0 ? (
								renderFilteredEmpty()
							) : (
								renderTabEmpty('history')
							)}
						</>
					)}

					{showBulkCancel && (
						<div className={styles['bulk-actions']}>
							<button
								type="button"
								className={styles['btn-danger-text']}
								onClick={() => setConfirmCancelOpen(true)}
							>
								Cancel all active jobs…
							</button>
						</div>
					)}
				</>
			)}

			{confirmCancelOpen && (
				<ConfirmDialog
					title="Cancel all active jobs?"
					body={`This cancels ${runningCount} running and ${queuedCount} queued jobs across all organizations. Filters do not apply.`}
					cancelLabel="Keep jobs"
					confirmLabel={totalActive === 1 ? 'Cancel 1 job' : `Cancel ${totalActive} jobs`}
					danger
					onCancel={() => setConfirmCancelOpen(false)}
					onConfirm={handleConfirmCancelAll}
				/>
			)}
		</div>
	);
}
