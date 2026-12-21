'use client';

import { useEffect, useMemo, useState } from 'react';
import { api } from '@/lib/api';
import type { Job } from '@/lib/api';
import { getStoredUser } from '@/lib/auth';
import { useJobs, refreshJobs, clearDismissed } from '@/lib/stores/jobs';
import JobRow from '@/components/JobRow';
import ProgressBar from '@/components/ProgressBar';
import styles from './page.module.css';

interface ShardGroup {
	group_id: string;
	clip_name: string;
	shards: Job[];
	current_frame: number;
	total_frames: number;
	completed: number;
	running: number;
	failed: number;
}

type Tab = 'running' | 'queue' | 'history';

const jobTypes = [
	{ value: 'all', label: 'All types' },
	{ value: 'inference', label: 'Inference' },
	{ value: 'gvm_alpha', label: 'GVM Alpha' },
	{ value: 'videomama_alpha', label: 'VideoMaMa' },
	{ value: 'video_extract', label: 'Extract' },
	{ value: 'video_stitch', label: 'Stitch' },
	{ value: 'preview_reprocess', label: 'Preview' },
];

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
		result.push({
			group_id,
			clip_name: shards[0].clip_name,
			shards: shards.sort((a, b) => a.shard_index - b.shard_index),
			current_frame: shards.reduce((s, j) => s + j.current_frame, 0),
			total_frames: shards.reduce((s, j) => s + j.total_frames, 0),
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
	const runningJobs = useJobs((s) => s.runningJobs);
	const queuedJobs = useJobs((s) => s.queuedJobs);
	const jobHistory = useJobs((s) => s.jobHistory);

	const [cancelling, setCancelling] = useState(false);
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

	async function cancelAll() {
		setCancelling(true);
		try {
			await api.jobs.cancelAll();
			await refreshJobs();
		} finally {
			setCancelling(false);
		}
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

	const hasActive = runningJobs.length > 0 || queuedJobs.length > 0;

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
					{withProgress && <ProgressBar current={g.current_frame} total={g.total_frames} />}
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
					<button className={styles['btn-ghost']} onClick={() => refreshJobs()}>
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
					{hasActive && (
						<button
							className={`${styles['btn-ghost']} ${styles['btn-danger']}`}
							onClick={cancelAll}
							disabled={cancelling}
						>
							Cancel All
						</button>
					)}
				</div>
			</div>

			{/* Tabs */}
			<div className={styles.tabs}>
				<button className={tabClass('running')} onClick={() => setActiveTab('running')}>
					Running
					{runningJobs.length > 0 && <span className={styles['tab-badge']}>{runningJobs.length}</span>}
				</button>
				<button className={tabClass('queue')} onClick={() => setActiveTab('queue')}>
					Queue
					{queuedJobs.length > 0 && <span className={styles['tab-badge']}>{queuedJobs.length}</span>}
				</button>
				<button className={tabClass('history')} onClick={() => setActiveTab('history')}>
					History
					{jobHistory.length > 0 && <span className={styles['tab-badge']}>{jobHistory.length}</span>}
				</button>
			</div>

			{/* Filter bar */}
			<div className={styles['filter-bar']}>
				<input
					type="text"
					className={`${styles['filter-search']} mono`}
					placeholder="Search clip name or job ID..."
					value={searchQuery}
					onChange={(e) => setSearchQuery(e.target.value)}
				/>
				<select
					className={`${styles['filter-select']} mono`}
					value={typeFilter}
					onChange={(e) => setTypeFilter(e.target.value)}
				>
					{jobTypes.map((t) => (
						<option key={t.value} value={t.value}>
							{t.label}
						</option>
					))}
				</select>
				{activeTab === 'history' && (
					<select
						className={`${styles['filter-select']} mono`}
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

			{/* Tab content */}
			{activeTab === 'running' &&
				(filtered.running.length > 0 ? (
					<div className={styles['job-list']} data-tour="jobs-running">
						{filtered.running.map((item) =>
							isShardGroup(item) ? (
								renderGroup(
									item,
									{ background: 'var(--state-running)', boxShadow: '0 0 6px var(--state-running)' },
									`${item.completed}/${item.shards.length} GPUs done`,
									true,
									(job) => <JobRow key={job.id} job={job} showCancel />,
								)
							) : (
								<JobRow key={item.id} job={item} showCancel />
							),
						)}
					</div>
				) : (
					<div className={styles['empty-tab']}>
						<p className={`${styles['empty-text']} mono`}>No running jobs</p>
					</div>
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
				) : (
					<div className={styles['empty-tab']}>
						<p className={`${styles['empty-text']} mono`}>Queue is empty</p>
					</div>
				))}

			{activeTab === 'history' && (
				<>
					<div className={styles['history-header']}>
						<button className={`${styles['clear-btn']} mono`} onClick={clearDismissed}>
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
					) : (
						<div className={styles['empty-tab']}>
							<p className={`${styles['empty-text']} mono`}>No job history</p>
						</div>
					)}
				</>
			)}
		</div>
	);
}
