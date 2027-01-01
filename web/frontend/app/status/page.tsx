'use client';

import { useEffect, useState, useSyncExternalStore } from 'react';
import Link from 'next/link';
import Wordmark from '@/components/Wordmark';
import styles from './page.module.css';

interface StatusData {
	timestamp: number;
	status: 'operational' | 'degraded' | 'down';
	components: Record<string, string>;
	nodes_online: number;
	nodes_total: number;
	queue_depth: number;
	jobs_running: number;
	uptime_seconds: number;
	avg_job_seconds: number;
	recent_incidents: { timestamp: number; status: string; type: string; duration_seconds?: number }[];
	last_incident: number | null;
}

interface HistorySnapshot {
	timestamp: number;
	status: string;
	components: Record<string, string>;
	nodes_online: number;
	queue_depth: number;
	jobs_running: number;
}

type SparkKey = 'nodes_online' | 'queue_depth' | 'jobs_running';

const noopSubscribe = () => () => {};
const BADGE_PATH = '/api/status/badge';
const getBadgeUrl = () => `${window.location.origin}${BADGE_PATH}`;
const getBadgeUrlServer = () => BADGE_PATH;

function formatUptime(seconds: number): string {
	const d = Math.floor(seconds / 86400);
	const h = Math.floor((seconds % 86400) / 3600);
	const m = Math.floor((seconds % 3600) / 60);
	if (d > 0) return `${d}d ${h}h ${m}m`;
	if (h > 0) return `${h}h ${m}m`;
	return `${m}m`;
}

function formatTime(ts: number): string {
	return new Date(ts * 1000).toLocaleString(undefined, {
		month: 'short',
		day: 'numeric',
		hour: '2-digit',
		minute: '2-digit',
	});
}

function relativeTime(ts: number): string {
	const diff = Date.now() / 1000 - ts;
	if (diff < 60) return 'just now';
	if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
	if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;
	return `${Math.floor(diff / 86400)}d ago`;
}

// Sparkline path from history
function sparklinePath(data: HistorySnapshot[], key: SparkKey): string {
	if (data.length < 2) return '';
	const values = data.map((d) => d[key] ?? 0);
	const max = Math.max(...values, 1);
	const w = 200;
	const h = 32;
	const step = w / (values.length - 1);
	return values
		.map((v, i) => {
			const x = i * step;
			const y = h - (v / max) * (h - 4) - 2;
			return `${i === 0 ? 'M' : 'L'}${x.toFixed(1)},${y.toFixed(1)}`;
		})
		.join(' ');
}

// Status bar: colored segments for history
function statusColor(s: string): string {
	if (s === 'operational') return 'var(--state-complete)';
	if (s === 'degraded') return 'var(--accent)';
	return 'var(--state-error)';
}

function componentIcon(name: string): string {
	const icons: Record<string, string> = {
		api: '///',
		database: '|||',
		auth: '[=]',
		worker: '>>|',
		disk: '[#]',
	};
	return icons[name] ?? '(?)';
}

function componentLabel(name: string): string {
	return name.charAt(0).toUpperCase() + name.slice(1);
}

export default function StatusPage() {
	const [status, setStatus] = useState<StatusData | null>(null);
	const [history, setHistory] = useState<HistorySnapshot[]>([]);
	const [error, setError] = useState('');
	const [lastFetch, setLastFetch] = useState(0);
	// Ticks every second so the "last updated" display re-renders
	const [now, setNow] = useState(0);
	const badgeUrl = useSyncExternalStore(noopSubscribe, getBadgeUrl, getBadgeUrlServer);

	useEffect(() => {
		async function fetchStatus() {
			try {
				const [statusRes, historyRes] = await Promise.all([
					fetch('/api/status').then((r) => r.json()),
					fetch('/api/status/history?limit=60').then((r) => r.json()),
				]);
				setStatus(statusRes);
				setHistory(historyRes.snapshots ?? []);
				setError('');
				const t = Date.now();
				setLastFetch(t);
				setNow(t);
			} catch (e) {
				setError(e instanceof Error ? e.message : 'Failed to fetch status');
			}
		}

		fetchStatus();
		const interval = setInterval(fetchStatus, 30000);
		const tickInterval = setInterval(() => setNow(Date.now()), 1000);
		return () => {
			clearInterval(interval);
			clearInterval(tickInterval);
		};
	}, []);

	const ago = lastFetch > 0 ? Math.max(0, Math.floor((now - lastFetch) / 1000)) : 0;

	function spark(key: SparkKey, color: string) {
		if (history.length <= 1) return null;
		return (
			<svg className={styles.metricSpark} viewBox="0 0 200 32" preserveAspectRatio="none">
				<path d={sparklinePath(history, key)} fill="none" stroke={color} strokeWidth="1.5" />
			</svg>
		);
	}

	return (
		<div className={styles.statusPage}>
			<title>CorridorKey — System Status</title>
			<div className={styles.statusChrome}>
				<header className={styles.statusHeader}>
					<div className={styles.headerLeft}>
						<Link href="/" className={styles.logoLink}>
							<Wordmark />
						</Link>
						<span className={styles.headerSep}>/</span>
						<span className={styles.headerTitle}>System status</span>
					</div>
					<div className={styles.headerRight}>
						{lastFetch > 0 && (
							<>
								<span className={`${styles.refreshDot} ${ago > 45 ? styles.stale : ''}`} />
								<span className={styles.refreshText}>{ago < 5 ? 'Live' : `${ago}s ago`}</span>
							</>
						)}
					</div>
				</header>

				{error && !status ? (
					<div className={styles.errorBanner}>{error}</div>
				) : !status ? (
					<div className={styles.loadingState}>
						<div className={styles.loadingPulse} />
						<span>Connecting...</span>
					</div>
				) : (
					<>
						<section className={styles.heroStatus} data-status={status.status}>
							<div className={styles.statusBeacon} data-status={status.status}>
								<div className={styles.beaconRing} />
								<div className={styles.beaconCore} />
							</div>
							<div className={styles.statusTextBlock}>
								<h1 className={styles.statusLabel}>{status.status.charAt(0).toUpperCase() + status.status.slice(1)}</h1>
								<p className={styles.statusSub}>
									{status.status === 'operational'
										? 'All systems functioning normally'
										: status.status === 'degraded'
											? 'Some components are experiencing issues'
											: 'Platform is currently unavailable'}
								</p>
							</div>
						</section>

						{history.length > 1 && (
							<section className={styles.timelineSection}>
								<div className={styles.sectionLabel}>Last {history.length} snapshots</div>
								<div className={styles.timelineBar}>
									{history.map((snap, i) => (
										<div
											key={i}
											className={styles.timelineSegment}
											style={{ background: statusColor(snap.status), width: `${100 / history.length}%` }}
											title={`${new Date(snap.timestamp * 1000).toLocaleTimeString()} — ${snap.status}`}
										/>
									))}
								</div>
								<div className={styles.timelineLabels}>
									<span>{history.length > 0 ? relativeTime(history[0].timestamp) : ''}</span>
									<span>now</span>
								</div>
							</section>
						)}

						<section className={styles.componentsSection}>
							<div className={styles.sectionLabel}>Components</div>
							<div className={styles.componentsGrid}>
								{Object.entries(status.components).map(([name, state]) => (
									<div className={styles.componentCard} data-state={state} key={name}>
										<div className={styles.compIcon}>{componentIcon(name)}</div>
										<div className={styles.compInfo}>
											<span className={styles.compName}>{componentLabel(name)}</span>
											<span className={styles.compState}>{state.toUpperCase()}</span>
										</div>
										<div className={styles.compDot} data-state={state} />
									</div>
								))}
							</div>
						</section>

						<section className={styles.metricsSection}>
							<div className={styles.sectionLabel}>Metrics</div>
							<div className={styles.metricsGrid}>
								<div className={styles.metricCard}>
									<div className={styles.metricValue}>
										{status.uptime_seconds > 0 ? formatUptime(status.uptime_seconds) : '--'}
									</div>
									<div className={styles.metricLabel}>Uptime</div>
									<div className={styles.metricIcon}>UP</div>
								</div>
								<div className={styles.metricCard}>
									<div className={styles.metricValue}>
										{status.nodes_online}
										<span className={styles.metricDim}>/{status.nodes_total}</span>
									</div>
									<div className={styles.metricLabel}>Nodes online</div>
									{spark('nodes_online', 'var(--state-complete)')}
								</div>
								<div className={styles.metricCard}>
									<div className={styles.metricValue}>{status.queue_depth}</div>
									<div className={styles.metricLabel}>Queue depth</div>
									{spark('queue_depth', 'var(--accent)')}
								</div>
								<div className={styles.metricCard}>
									<div className={styles.metricValue}>{status.jobs_running}</div>
									<div className={styles.metricLabel}>Jobs running</div>
									{spark('jobs_running', 'var(--secondary)')}
								</div>
								<div className={styles.metricCard}>
									<div className={styles.metricValue}>
										{status.avg_job_seconds > 0 ? `${status.avg_job_seconds.toFixed(1)}s` : '--'}
									</div>
									<div className={styles.metricLabel}>Avg job time (1h)</div>
									<div className={styles.metricIcon}>Avg</div>
								</div>
							</div>
						</section>

						<section className={styles.incidentsSection}>
							<div className={styles.sectionLabel}>Recent incidents</div>
							{status.recent_incidents.length === 0 ? (
								<div className={styles.noIncidents}>No recent incidents</div>
							) : (
								<div className={styles.incidentsList}>
									{status.recent_incidents.map((incident, i) => (
										<div className={styles.incidentRow} data-type={incident.type} key={i}>
											<div className={styles.incidentMarker} data-type={incident.type} />
											<div className={styles.incidentInfo}>
												<span className={styles.incidentType}>
													{incident.type === 'recovery' ? 'Resolved' : 'Degradation'}
												</span>
												<span className={styles.incidentTime}>{formatTime(incident.timestamp)}</span>
											</div>
											{!!incident.duration_seconds && (
												<span className={styles.incidentDuration}>{formatUptime(incident.duration_seconds)}</span>
											)}
										</div>
									))}
								</div>
							)}
						</section>

						<section className={styles.badgeSection}>
							<div className={styles.sectionLabel}>Status badge</div>
							<div className={styles.badgePreview}>
								<img src="/api/status/badge" alt="Status badge" className={styles.badgeImg} />
							</div>
							<div className={styles.badgeCode}>
								<div className={styles.codeLabel}>Markdown</div>
								<code className="mono">{`![Status](${badgeUrl})`}</code>
							</div>
							<div className={styles.badgeCode}>
								<div className={styles.codeLabel}>HTML</div>
								<code className="mono">{`<img src="${badgeUrl}" alt="CorridorKey Status">`}</code>
							</div>
						</section>

						<footer className={styles.statusFooter}>
							<span>CorridorKey — Neural Green Screen Keyer</span>
							<span className={styles.footerSep}>&bull;</span>
							<span>Auto-refreshes every 30s</span>
						</footer>
					</>
				)}
			</div>
		</div>
	);
}
