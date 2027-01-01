'use client';

import { useEffect, useState } from 'react';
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
	const [loading, setLoading] = useState(true);
	const [loadError, setLoadError] = useState(false);
	const [loadAttempt, setLoadAttempt] = useState(0);

	useEffect(() => {
		let cancelled = false;
		setLoading(true);
		setLoadError(false);
		(async () => {
			try {
				const [banner, maint] = await Promise.all([
					adminFetch('/api/admin/banner'),
					adminFetch('/api/admin/maintenance'),
				]);
				if (cancelled) return;
				setBannerMessage(banner.message || '');
				setBannerLevel(banner.level || 'info');
				setBannerExpiry(banner.expires_at || '');
				setMaintenanceStart(maint.starts_at || '');
				setMaintenanceEnd(maint.ends_at || '');
				setMaintenanceReason(maint.reason || '');
				setMaintenanceActive(maint.active || false);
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
			body: JSON.stringify({ message, level: bannerLevel, expires_at: expiry || null }),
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
				starts_at: maintenanceStart || null,
				ends_at: maintenanceEnd || null,
				reason: maintenanceReason,
			}),
		});
		setMaintenanceActive(res.active || false);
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
					<h3 className={styles['card-title']}>Site banner</h3>
					<div className={styles.form}>
						<label className={styles.field}>
							<span className={styles['field-label']}>Message</span>
							<input
								type="text"
								value={bannerMessage}
								onChange={(e) => setBannerMessage(e.target.value)}
								placeholder="e.g. Scheduled maintenance tonight 10pm EST"
								className={styles.input}
							/>
						</label>
						<div className={styles['field-row']}>
							<label className={styles.field}>
								<span className={styles['field-label']}>Level</span>
								<select
									value={bannerLevel}
									onChange={(e) => setBannerLevel(e.target.value as BannerLevel)}
									className={styles.select}
								>
									<option value="info">Info (blue)</option>
									<option value="warning">Warning (yellow)</option>
									<option value="critical">Critical (red)</option>
								</select>
							</label>
							<label className={styles.field}>
								<span className={styles['field-label']}>Expires at</span>
								<input
									type="datetime-local"
									value={bannerExpiry}
									onChange={(e) => setBannerExpiry(e.target.value)}
									className={styles.input}
								/>
							</label>
						</div>
						<div className={styles.actions}>
							<button className={styles['btn-primary']} onClick={saveBanner}>
								Set banner
							</button>
							<button className={styles['btn-secondary']} onClick={clearBanner}>
								Clear
							</button>
						</div>
					</div>
				</div>

				{/* Maintenance */}
				<div className={`${styles['system-card']}${maintenanceActive ? ` ${styles['card-active']}` : ''}`}>
					<div className={styles['card-header']}>
						<h3 className={styles['card-title']}>Maintenance mode</h3>
						{maintenanceActive && <span className={styles['active-badge']}>Active</span>}
					</div>
					<div className={styles.form}>
						<label className={styles.field}>
							<span className={styles['field-label']}>Reason</span>
							<input
								type="text"
								value={maintenanceReason}
								onChange={(e) => setMaintenanceReason(e.target.value)}
								placeholder="e.g. Server upgrade"
								className={styles.input}
							/>
						</label>
						<div className={styles['field-row']}>
							<label className={styles.field}>
								<span className={styles['field-label']}>Starts at</span>
								<input
									type="datetime-local"
									value={maintenanceStart}
									onChange={(e) => setMaintenanceStart(e.target.value)}
									className={styles.input}
								/>
							</label>
							<label className={styles.field}>
								<span className={styles['field-label']}>Ends at</span>
								<input
									type="datetime-local"
									value={maintenanceEnd}
									onChange={(e) => setMaintenanceEnd(e.target.value)}
									className={styles.input}
								/>
							</label>
						</div>
						<div className={styles.actions}>
							<button className={styles['btn-primary']} onClick={() => putMaintenance(true)}>
								Enable
							</button>
							<button className={styles['btn-danger']} onClick={() => putMaintenance(false)}>
								Disable
							</button>
						</div>
					</div>
				</div>
			</div>
		</>
	);
}
