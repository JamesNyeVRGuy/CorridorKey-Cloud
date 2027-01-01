'use client';

import { useEffect, useState } from 'react';
import { localInputToUtc, utcToLocalInput } from '@/lib/localTime';
import { adminFetch } from '../adminFetch';
import { useLiveUpdates } from '@/lib/useLiveUpdates';
import { LoadError, LoadingState } from '@/components/AsyncState';
import styles from './page.module.css';

type BannerLevel = 'info' | 'warning' | 'critical';

export default function AdminSystemPage() {
	useLiveUpdates(['system']);
	const [bannerMessage, setBannerMessage] = useState('');
	const [bannerLevel, setBannerLevel] = useState<BannerLevel>('info');
	const [bannerExpiry, setBannerExpiry] = useState('');
	const [maintenanceStart, setMaintenanceStart] = useState('');
	const [maintenanceEnd, setMaintenanceEnd] = useState('');
	const [maintenanceReason, setMaintenanceReason] = useState('');
	const [maintenanceActive, setMaintenanceActive] = useState(false);
	const [retentionEnabled, setRetentionEnabled] = useState(true);
	const [retentionDays, setRetentionDays] = useState<Record<string, number | null>>({});
	const [deleteMode, setDeleteMode] = useState('outputs_only');
	const [loading, setLoading] = useState(true);
	const [loadError, setLoadError] = useState(false);
	const [loadAttempt, setLoadAttempt] = useState(0);

	useEffect(() => {
		let cancelled = false;
		setLoading(true);
		setLoadError(false);
		(async () => {
			try {
				const [banner, maint, retention] = await Promise.all([
					adminFetch('/api/admin/banner'),
					adminFetch('/api/admin/maintenance'),
					adminFetch('/api/admin/retention'),
				]);
				if (cancelled) return;
				setBannerMessage(banner.message || '');
				setBannerLevel(banner.level || 'info');
				setBannerExpiry(utcToLocalInput(banner.expires_at));
				setMaintenanceStart(utcToLocalInput(maint.starts_at));
				setMaintenanceEnd(utcToLocalInput(maint.ends_at));
				setMaintenanceReason(maint.reason || '');
				setMaintenanceActive(maint.active || false);
				setRetentionEnabled(retention.enabled ?? true);
				setRetentionDays(retention.retention_days || {});
				setDeleteMode(retention.delete_mode || 'outputs_only');
			} catch {
				if (!cancelled) setLoadError(true);
			} finally {
				if (!cancelled) setLoading(false);
			}
		})();
		return () => { cancelled = true; };
	}, [loadAttempt]);

	async function putBanner(message: string, expiry: string) {
		await adminFetch('/api/admin/banner', {
			method: 'PUT',
			body: JSON.stringify({ message, level: bannerLevel, expires_at: localInputToUtc(expiry) }),
		});
	}
	async function saveBanner() {
		await putBanner(bannerMessage, bannerExpiry);
	}
	async function clearBanner() {
		setBannerMessage('');
		setBannerExpiry('');
		await putBanner('', '');
	}

	async function putMaintenance(enabled: boolean) {
		const res = await adminFetch('/api/admin/maintenance', {
			method: 'PUT',
			body: JSON.stringify({
				enabled,
				starts_at: localInputToUtc(maintenanceStart),
				ends_at: localInputToUtc(maintenanceEnd),
				reason: maintenanceReason,
			}),
		});
		setMaintenanceActive(res.active || false);
	}

	async function saveRetention() {
		await adminFetch('/api/admin/retention', {
			method: 'PUT',
			body: JSON.stringify({ enabled: retentionEnabled, retention_days: retentionDays, delete_mode: deleteMode }),
		});
	}

	if (loading) {
		return (
			<>
				<title>System — Admin — CorridorKey</title>
				<LoadingState label="Loading system settings" />
			</>
		);
	}

	if (loadError) {
		return (
			<>
				<title>System — Admin — CorridorKey</title>
				<LoadError
					title="Could not load system settings"
					message="The admin API did not respond. Check the connection and try again."
					onRetry={() => setLoadAttempt((n) => n + 1)}
				/>
			</>
		);
	}

	return (
		<>
			<title>System — Admin — CorridorKey</title>
			<div className={styles['system-grid']}>
				{/* Banner */}
				<div className={styles['system-card']}>
					<h3 className={`${styles['card-title']} mono`}>SITE BANNER</h3>
					<div className={styles.form}>
						<label className={styles.field}>
							<span className={`${styles['field-label']} mono`}>MESSAGE</span>
							<input
								type="text"
								value={bannerMessage}
								onChange={(e) => setBannerMessage(e.target.value)}
								placeholder="e.g. Scheduled maintenance tonight 10pm EST"
								className={`${styles.input} mono`}
							/>
						</label>
						<div className={styles['field-row']}>
							<label className={styles.field}>
								<span className={`${styles['field-label']} mono`}>LEVEL</span>
								<select
									value={bannerLevel}
									onChange={(e) => setBannerLevel(e.target.value as BannerLevel)}
									className={`${styles.select} mono`}
								>
									<option value="info">Info (blue)</option>
									<option value="warning">Warning (yellow)</option>
									<option value="critical">Critical (red)</option>
								</select>
							</label>
							<label className={styles.field}>
								<span className={`${styles['field-label']} mono`}>EXPIRES AT</span>
								<input
									type="datetime-local"
									value={bannerExpiry}
									onChange={(e) => setBannerExpiry(e.target.value)}
									className={`${styles.input} mono`}
								/>
							</label>
						</div>
						<div className={styles.actions}>
							<button className={`${styles['btn-primary']} mono`} onClick={saveBanner}>
								SET BANNER
							</button>
							<button className={`${styles['btn-secondary']} mono`} onClick={clearBanner}>
								CLEAR
							</button>
						</div>
					</div>
				</div>

				{/* Maintenance */}
				<div className={`${styles['system-card']}${maintenanceActive ? ` ${styles['card-active']}` : ''}`}>
					<div className={styles['card-header']}>
						<h3 className={`${styles['card-title']} mono`}>MAINTENANCE MODE</h3>
						{maintenanceActive && <span className={`${styles['active-badge']} mono`}>ACTIVE</span>}
					</div>
					<div className={styles.form}>
						<label className={styles.field}>
							<span className={`${styles['field-label']} mono`}>REASON</span>
							<input
								type="text"
								value={maintenanceReason}
								onChange={(e) => setMaintenanceReason(e.target.value)}
								placeholder="e.g. Server upgrade"
								className={`${styles.input} mono`}
							/>
						</label>
						<div className={styles['field-row']}>
							<label className={styles.field}>
								<span className={`${styles['field-label']} mono`}>STARTS AT</span>
								<input
									type="datetime-local"
									value={maintenanceStart}
									onChange={(e) => setMaintenanceStart(e.target.value)}
									className={`${styles.input} mono`}
								/>
							</label>
							<label className={styles.field}>
								<span className={`${styles['field-label']} mono`}>ENDS AT</span>
								<input
									type="datetime-local"
									value={maintenanceEnd}
									onChange={(e) => setMaintenanceEnd(e.target.value)}
									className={`${styles.input} mono`}
								/>
							</label>
						</div>
						<div className={styles.actions}>
							<button className={`${styles['btn-primary']} mono`} onClick={() => putMaintenance(true)}>
								ENABLE
							</button>
							<button className={`${styles['btn-danger']} mono`} onClick={() => putMaintenance(false)}>
								DISABLE
							</button>
						</div>
					</div>
				</div>

				{/* Clip retention */}
				<div className={`${styles['system-card']} ${styles.wide}`}>
					<h3 className={`${styles['card-title']} mono`}>CLIP RETENTION</h3>
					<div className={styles.form}>
						<div className={styles['field-row']}>
							<label className={styles.field}>
								<span className={`${styles['field-label']} mono`}>STATUS</span>
								<select
									value={String(retentionEnabled)}
									onChange={(e) => setRetentionEnabled(e.target.value === 'true')}
									className={`${styles.select} mono`}
								>
									<option value="true">Enabled</option>
									<option value="false">Disabled</option>
								</select>
							</label>
							<label className={styles.field}>
								<span className={`${styles['field-label']} mono`}>DELETE MODE</span>
								<select
									value={deleteMode}
									onChange={(e) => setDeleteMode(e.target.value)}
									className={`${styles.select} mono`}
								>
									<option value="outputs_only">Outputs only (keep source)</option>
									<option value="full">Full delete</option>
								</select>
							</label>
						</div>
						<div className={styles['retention-grid']}>
							{Object.entries(retentionDays).map(([tier, days]) => (
								<label className={styles['retention-row']} key={tier}>
									<span className={`${styles['tier-label']} mono`} data-tier={tier}>
										{tier}
									</span>
									<input
										type="number"
										value={days ?? ''}
										min="-1"
										onChange={(e) =>
											setRetentionDays((prev) => ({ ...prev, [tier]: e.target.value === '' ? null : Number(e.target.value) }))
										}
										className={`${styles['input-sm']} mono`}
									/>
									<span className={`${styles['retention-hint']} mono`}>
										{days !== null && days < 0 ? 'never' : `${days}d`}
									</span>
								</label>
							))}
						</div>
						<div className={styles.actions}>
							<button className={`${styles['btn-primary']} mono`} onClick={saveRetention}>
								SAVE
							</button>
						</div>
					</div>
				</div>
			</div>
		</>
	);
}
