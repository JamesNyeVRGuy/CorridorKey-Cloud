'use client';

import { Suspense, useEffect, useState, useSyncExternalStore } from 'react';
import Link from 'next/link';
import { useRouter, useSearchParams } from 'next/navigation';
import InferenceForm from '@/components/InferenceForm';
import { authFetch } from '@/lib/api';
import { getActiveOrgId, getStoredUser } from '@/lib/auth';
import {
	useAutoExtractFrames,
	useDefaultOutputConfig,
	useDefaultParams,
} from '@/lib/stores/settings';
import { Button } from '@/components/ui/button';
import { Card, CardColumn, CardGrid, Page, PageHeader, Row, Rows, Tabs, ToggleRow } from '@/components/page';
import AccountSettings from './AccountSettings';

type Tab = 'processing' | 'account';

const subscribeNoop = () => () => {};

const SHORTCUTS = [
	['?', 'Show keyboard shortcuts'],
	['← →', 'Previous / next frame'],
	['Space', 'Play / pause the video preview, after you click it'],
	['W', 'Toggle wipe comparison mode'],
	['1 2 4', 'Zoom fit / 200% / 400%'],
];

function Settings() {
	const router = useRouter();
	const activeTab: Tab = useSearchParams().get('tab') === 'account' ? 'account' : 'processing';
	// Persisted stores and the stored user are only readable on the client;
	// render nothing until hydration is done to avoid a mismatch.
	const mounted = useSyncExternalStore(subscribeNoop, () => true, () => false);
	const [allowSharedNodes, setAllowSharedNodes] = useState(true);
	const [activeOrgId, setActiveOrgId] = useState('');

	const autoExtractFrames = useAutoExtractFrames((s) => s);
	const defaultParams = useDefaultParams((s) => s);
	const defaultOutputConfig = useDefaultOutputConfig((s) => s);

	useEffect(() => {
		async function loadOrgPreferences() {
			try {
				const orgId = getActiveOrgId() || '';
				setActiveOrgId(orgId);
				if (!orgId) return;
				const res = await authFetch(`/api/orgs/${orgId}/preferences`);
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
			await authFetch(`/api/orgs/${activeOrgId}/preferences`, {
				method: 'PUT',
				headers: { 'Content-Type': 'application/json' },
				body: JSON.stringify({ allow_shared_nodes: value }),
			});
		} catch {
			/* ignore */
		}
	}

	if (!mounted) return null;

	const isAdmin = getStoredUser()?.tier === 'platform_admin';

	return (
		<Page>
			<PageHeader
				title="Settings"
				actions={
					isAdmin && (
						<Button asChild variant="outline">
							<Link href="/admin/system">Server settings</Link>
						</Button>
					)
				}
			/>
			<Tabs
				label="Settings sections"
				tabs={[
					{ value: 'processing', label: 'Processing' },
					{ value: 'account', label: 'Account' },
				]}
				value={activeTab}
				onChange={(tab) => router.replace(tab === 'account' ? '/settings?tab=account' : '/settings', { scroll: false })}
			/>

			{activeTab === 'processing' ? (
				<CardGrid>
					<CardColumn>
						<Card title="Processing">
							<Rows>
								<ToggleRow
									label="Extract frames on upload"
									hint="Uploading a video queues frame extraction right away."
									checked={autoExtractFrames}
									onChange={(checked) => useAutoExtractFrames.setState(checked)}
								/>
								<ToggleRow
									label="Allow shared community nodes"
									hint="When off, only your organization's own nodes process your jobs."
									checked={allowSharedNodes}
									onChange={saveSharedNodesPref}
								/>
							</Rows>
						</Card>
						<Card title="Help">
							<Rows>
								<Row label="Guided tour" hint="Take the short walkthrough again.">
									<Button
										variant="outline"
										onClick={() => {
											localStorage.removeItem('ck:tour');
											router.push('/clips');
										}}
									>
										Restart tour
									</Button>
								</Row>
							</Rows>
						</Card>
						<Card title="Keyboard shortcuts">
							<Rows>
								{SHORTCUTS.map(([key, action]) => (
									<Row key={key} label={action}>
										<kbd className="rounded-[5px] border border-(--border) bg-(--surface-4) px-2 py-0.5 font-sans text-[13px]">{key}</kbd>
									</Row>
								))}
							</Rows>
						</Card>
					</CardColumn>
					<Card title="Default parameters" hint="New jobs start with these. You can change them on each clip.">
						<InferenceForm
							params={defaultParams}
							outputConfig={defaultOutputConfig}
							onParamsChange={(p) => useDefaultParams.setState(p)}
							onOutputConfigChange={(oc) => useDefaultOutputConfig.setState(oc)}
							allowSetDefault={true}
						/>
					</Card>
				</CardGrid>
			) : (
				<AccountSettings />
			)}
		</Page>
	);
}

export default function SettingsPage() {
	return (
		<Suspense>
			<Settings />
		</Suspense>
	);
}
