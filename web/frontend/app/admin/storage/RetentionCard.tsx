'use client';

import { useCallback, useEffect, useState, type FormEvent } from 'react';
import { LoadError, LoadingState } from '@/components/AsyncState';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { toast } from '@/lib/stores/toasts';
import { adminFetch } from '../adminFetch';
import styles from './page.module.css';

interface Policy {
	enabled: boolean;
	delete_mode: string;
	/** Days as typed, so a field can be empty while editing. */
	days: Record<string, string>;
}

const TIER_LABELS: Record<string, string> = {
	pending: 'Pending',
	member: 'Member',
	contributor: 'Contributor',
	org_admin: 'Org admin',
	platform_admin: 'Platform admin',
};

const isWholeNumber = (v: string) => /^-?\d+$/.test(v.trim());

/** How long users' clips are kept, per tier. */
export function RetentionCard() {
	const [policy, setPolicy] = useState<Policy | null>(null);
	const [loadError, setLoadError] = useState(false);
	const [dirty, setDirty] = useState(false);
	const [saving, setSaving] = useState(false);

	const load = useCallback(async () => {
		setLoadError(false);
		try {
			const res = await adminFetch('/api/admin/retention');
			setPolicy({
				enabled: res.enabled ?? true,
				delete_mode: res.delete_mode || 'outputs_only',
				days: Object.fromEntries(Object.entries(res.retention_days ?? {}).map(([tier, d]) => [tier, String(d)])),
			});
		} catch {
			setLoadError(true);
		}
	}, []);

	useEffect(() => {
		void load();
	}, [load]);

	function edit(change: Partial<Policy>) {
		setPolicy((p) => p && { ...p, ...change });
		setDirty(true);
	}

	const valid = policy !== null && Object.values(policy.days).every(isWholeNumber);

	async function save(e: FormEvent) {
		e.preventDefault();
		if (!policy || !valid) return;
		setSaving(true);
		try {
			await adminFetch('/api/admin/retention', {
				method: 'PUT',
				body: JSON.stringify({
					enabled: policy.enabled,
					delete_mode: policy.delete_mode,
					retention_days: Object.fromEntries(Object.entries(policy.days).map(([tier, d]) => [tier, Number(d)])),
				}),
			});
			setDirty(false);
			toast.success('Clip retention saved');
		} catch (err) {
			toast.error(`Could not save: ${err instanceof Error ? err.message : String(err)}`);
		} finally {
			setSaving(false);
		}
	}

	return (
		<section className={styles.card} aria-labelledby="retention-heading">
			<h2 id="retention-heading" className={styles.title}>Clip retention</h2>
			{loadError ? (
				<LoadError
					title="Could not load clip retention"
					message="The admin API did not respond. Check the connection and try again."
					onRetry={load}
				/>
			) : !policy ? (
				<LoadingState label="Loading clip retention" rows={2} />
			) : (
				<form className={styles.retention} onSubmit={save} noValidate>
					<div className={styles.policy}>
						<label className={styles.field}>
							Status
							<select
								className={styles.select}
								value={String(policy.enabled)}
								onChange={(e) => edit({ enabled: e.target.value === 'true' })}
							>
								<option value="true">Enabled</option>
								<option value="false">Disabled</option>
							</select>
						</label>
						<label className={styles.field}>
							What to delete
							<select
								className={styles.select}
								value={policy.delete_mode}
								onChange={(e) => edit({ delete_mode: e.target.value })}
							>
								<option value="outputs_only">Outputs only (keep source)</option>
								<option value="full">The whole clip</option>
							</select>
						</label>
					</div>
					<fieldset className={styles.tiers}>
						<legend>Days to keep clips, by tier (-1 = forever)</legend>
						{Object.entries(policy.days).map(([tier, days]) => (
							<label className={styles.tier} key={tier}>
								{TIER_LABELS[tier] ?? tier}
								<Input
									type="number"
									min={-1}
									step={1}
									value={days}
									onChange={(e) => edit({ days: { ...policy.days, [tier]: e.target.value } })}
									aria-invalid={!isWholeNumber(days)}
								/>
							</label>
						))}
					</fieldset>
					<Button type="submit" variant="outline" className={styles.save} disabled={saving || !dirty || !valid}>
						{saving ? 'Saving…' : 'Save retention'}
					</Button>
				</form>
			)}
		</section>
	);
}
