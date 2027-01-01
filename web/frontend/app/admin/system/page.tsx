'use client';

import { useEffect, useState } from 'react';
import { localInputToUtc, utcToLocalInput } from '@/lib/localTime';
import { adminFetch } from '../adminFetch';
import { useLiveUpdates } from '@/lib/useLiveUpdates';
import { LoadError, LoadingState } from '@/components/AsyncState';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { toast } from '@/lib/stores/toasts';
import { Actions, Badge, Card, CardGrid, Field, Fields, Select } from '@/components/page';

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
				setBannerExpiry(utcToLocalInput(banner.expires_at));
				setMaintenanceStart(utcToLocalInput(maint.starts_at));
				setMaintenanceEnd(utcToLocalInput(maint.ends_at));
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

	/** Runs a change and says whether it worked. */
	function attempt(action: () => Promise<void>, done: string) {
		action().then(
			() => toast.success(done),
			(e) => toast.error(`Could not save: ${e instanceof Error ? e.message : String(e)}`),
		);
	}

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
			<CardGrid>
				<Card title="Site banner" hint="Shown at the top of every page.">
					<Field label="Message">
						<Input
							type="text"
							value={bannerMessage}
							onChange={(e) => setBannerMessage(e.target.value)}
							placeholder="e.g. Scheduled maintenance tonight 10pm EST"
						/>
					</Field>
					<Fields>
						<Field label="Level">
							<Select value={bannerLevel} onChange={(e) => setBannerLevel(e.target.value as BannerLevel)}>
								<option value="info">Info (blue)</option>
								<option value="warning">Warning (yellow)</option>
								<option value="critical">Critical (red)</option>
							</Select>
						</Field>
						<Field label="Expires at">
							<Input type="datetime-local" value={bannerExpiry} onChange={(e) => setBannerExpiry(e.target.value)} />
						</Field>
					</Fields>
					<Actions>
						<Button onClick={() => attempt(saveBanner, 'Banner saved')}>Set banner</Button>
						<Button variant="outline" onClick={() => attempt(clearBanner, 'Banner cleared')}>
							Clear
						</Button>
					</Actions>
				</Card>

				<Card title="Maintenance mode" action={maintenanceActive && <Badge tone="red">Active</Badge>}>
					<Field label="Reason">
						<Input
							type="text"
							value={maintenanceReason}
							onChange={(e) => setMaintenanceReason(e.target.value)}
							placeholder="e.g. Server upgrade"
						/>
					</Field>
					<Fields>
						<Field label="Starts at">
							<Input type="datetime-local" value={maintenanceStart} onChange={(e) => setMaintenanceStart(e.target.value)} />
						</Field>
						<Field label="Ends at">
							<Input type="datetime-local" value={maintenanceEnd} onChange={(e) => setMaintenanceEnd(e.target.value)} />
						</Field>
					</Fields>
					<Actions>
						<Button onClick={() => attempt(() => putMaintenance(true), 'Maintenance mode saved')}>Enable</Button>
						<Button variant="destructive" onClick={() => attempt(() => putMaintenance(false), 'Maintenance mode off')}>
							Disable
						</Button>
					</Actions>
				</Card>
			</CardGrid>
		</>
	);
}
