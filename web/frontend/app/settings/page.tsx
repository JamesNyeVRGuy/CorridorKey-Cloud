'use client';

import { useEffect, useState, useSyncExternalStore } from 'react';
import Link from 'next/link';
import InferenceForm from '@/components/InferenceForm';
import { getActiveOrgId, getStoredUser } from '@/lib/auth';
import {
	useAutoExtractFrames,
	useAutoShard,
	useDefaultOutputConfig,
	useDefaultParams,
} from '@/lib/stores/settings';
import styles from './page.module.css';

type Tab = 'processing' | 'account';

const subscribeNoop = () => () => {};

function cx(...names: (string | false | null | undefined)[]): string {
	return names.filter(Boolean).join(' ');
}

export default function SettingsPage() {
	// Persisted stores and the stored user are only readable on the client;
	// render nothing until hydration is done to avoid a mismatch.
	const mounted = useSyncExternalStore(subscribeNoop, () => true, () => false);
	const [activeTab, setActiveTab] = useState<Tab>('processing');
	const [allowSharedNodes, setAllowSharedNodes] = useState(true);
	const [activeOrgId, setActiveOrgId] = useState('');

	const autoExtractFrames = useAutoExtractFrames((s) => s);
	const autoShard = useAutoShard((s) => s);
	const defaultParams = useDefaultParams((s) => s);
	const defaultOutputConfig = useDefaultOutputConfig((s) => s);

	useEffect(() => {
		async function loadOrgPreferences() {
			try {
				const orgId = getActiveOrgId() || '';
				setActiveOrgId(orgId);
				if (!orgId) return;
				const token = localStorage.getItem('ck:auth_token');
				const res = await fetch(`/api/orgs/${orgId}/preferences`, {
					headers: token ? { Authorization: `Bearer ${token}` } : {},
				});
				if (res.ok) {
					const data = await res.json();
					setAllowSharedNodes(data.allow_shared_nodes ?? true);
				}
			} catch {
				/* ignore */
			}
		}
		loadOrgPreferences();
	}, []);

	async function saveSharedNodesPref(value: boolean) {
		setAllowSharedNodes(value);
		if (!activeOrgId) return;
		try {
			const token = localStorage.getItem('ck:auth_token');
			await fetch(`/api/orgs/${activeOrgId}/preferences`, {
				method: 'PUT',
				headers: { 'Content-Type': 'application/json', ...(token ? { Authorization: `Bearer ${token}` } : {}) },
				body: JSON.stringify({ allow_shared_nodes: value }),
			});
		} catch {
			/* ignore */
		}
	}

	if (!mounted) return null;

	const user = getStoredUser();
	const isAdmin = user?.tier === 'platform_admin';
	const userName = user?.name || '';
	const userEmail = user?.email || '';
	const userTier = user?.tier || '';

	return (
		<div className={styles.page}>
			<div className={styles['page-header']}>
				<h1 className={styles['page-title']}>Settings</h1>
			</div>

			{/* Tabs */}
			<div className={styles.tabs}>
				<button
					type="button"
					className={cx(styles.tab, 'mono', activeTab === 'processing' && styles.active)}
					onClick={() => setActiveTab('processing')}
				>
					Processing
				</button>
				<button
					type="button"
					className={cx(styles.tab, 'mono', activeTab === 'account' && styles.active)}
					onClick={() => setActiveTab('account')}
				>
					Account
				</button>
				{isAdmin && (
					<Link href="/admin/system" className={cx(styles.tab, 'mono', styles['tab-link'])}>
						Server Config &rarr;
					</Link>
				)}
			</div>

			<div className={styles['tab-content']}>
				{activeTab === 'processing' ? (
					<>
						{/* Upload & processing behavior */}
						<section className={styles.card}>
							<h2 className={cx(styles['card-title'], 'mono')}>PROCESSING</h2>
							<label className={styles['toggle-field']}>
								<input
									type="checkbox"
									checked={autoExtractFrames}
									onChange={(e) => useAutoExtractFrames.setState(e.target.checked)}
									className={styles.toggle}
								/>
								<div className={styles['toggle-label']}>
									<span>Auto-extract frames on video upload</span>
									<span className={styles['toggle-hint']}>Uploading a video automatically queues frame extraction.</span>
								</div>
							</label>
							<label className={styles['toggle-field']}>
								<input
									type="checkbox"
									checked={autoShard}
									onChange={(e) => useAutoShard.setState(e.target.checked)}
									className={styles.toggle}
								/>
								<div className={styles['toggle-label']}>
									<span>Auto-shard inference across GPUs</span>
									<span className={styles['toggle-hint']}>Inference jobs automatically split across all available GPUs and nodes.</span>
								</div>
							</label>
							<label className={styles['toggle-field']}>
								<input
									type="checkbox"
									checked={allowSharedNodes}
									onChange={(e) => saveSharedNodesPref(e.target.checked)}
									className={styles.toggle}
								/>
								<div className={styles['toggle-label']}>
									<span>Allow shared community nodes</span>
									<span className={styles['toggle-hint']}>Your jobs can be processed by community-contributed GPU nodes. Disable to only use your org&apos;s private nodes.</span>
								</div>
							</label>
						</section>

						{/* Default parameters */}
						<section className={cx(styles.card, styles['card-tall'])}>
							<h2 className={cx(styles['card-title'], 'mono')}>DEFAULT PARAMETERS</h2>
							<p className={styles['card-desc']}>Pre-fill values for the inference form.</p>
							<InferenceForm
								params={defaultParams}
								outputConfig={defaultOutputConfig}
								onParamsChange={(p) => useDefaultParams.setState(p)}
								onOutputConfigChange={(oc) => useDefaultOutputConfig.setState(oc)}
								allowSetDefault={true}
							/>
						</section>

						{/* Help */}
						<section className={styles.card}>
							<h2 className={cx(styles['card-title'], 'mono')}>HELP</h2>
							<div className={styles['help-row']}>
								<div className={styles['help-info']}>
									<span className={styles['help-label']}>Welcome Guide</span>
									<span className={styles['help-hint']}>Show the pipeline walkthrough again.</span>
								</div>
								<button
									type="button"
									className={cx(styles['btn-secondary'], 'mono')}
									onClick={() => {
										localStorage.removeItem('ck:tour');
										window.location.reload();
									}}
								>
									Restart Tour
								</button>
							</div>
						</section>
					</>
				) : (
					<>
						<section className={styles.card}>
							<h2 className={cx(styles['card-title'], 'mono')}>PROFILE</h2>
							<div className={styles['profile-rows']}>
								<div className={styles['profile-row']}>
									<span className={styles['profile-label']}>Name</span>
									<span className={styles['profile-value']}>{userName || '—'}</span>
								</div>
								<div className={styles['profile-row']}>
									<span className={styles['profile-label']}>Email</span>
									<span className={cx(styles['profile-value'], 'mono')}>{userEmail || '—'}</span>
								</div>
								<div className={styles['profile-row']}>
									<span className={styles['profile-label']}>Tier</span>
									<span className={cx(styles['tier-badge'], 'mono')} data-tier={userTier}>{userTier}</span>
								</div>
							</div>
							<Link href="/profile" className={cx(styles['btn-secondary'], 'mono')}>Edit Profile</Link>
						</section>

						<section className={styles.card}>
							<h2 className={cx(styles['card-title'], 'mono')}>KEYBOARD SHORTCUTS</h2>
							<div className={cx(styles['shortcut-list'], 'mono')}>
								<div className={styles['shortcut-row']}><span className={styles['shortcut-key']}>?</span><span>Show keyboard shortcuts</span></div>
								<div className={styles['shortcut-row']}><span className={styles['shortcut-key']}>← →</span><span>Previous / next frame</span></div>
								<div className={styles['shortcut-row']}><span className={styles['shortcut-key']}>Space</span><span>Play / pause video preview</span></div>
								<div className={styles['shortcut-row']}><span className={styles['shortcut-key']}>W</span><span>Toggle wipe comparison mode</span></div>
								<div className={styles['shortcut-row']}><span className={styles['shortcut-key']}>1-5</span><span>Switch output pass</span></div>
							</div>
						</section>
					</>
				)}
			</div>
		</div>
	);
}
