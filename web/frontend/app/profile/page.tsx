'use client';

import { useEffect, useState } from 'react';
import Link from 'next/link';
import { useRouter } from 'next/navigation';
import { getStoredUser, storeTokens, type AuthUser } from '@/lib/auth';
import { loadUserOrgs } from '@/lib/stores/orgs';
import { LoadingState } from '@/components/AsyncState';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Card, CardColumn, CardGrid, Field, Hint, InlineForm, Message, OrgTypeBadge, Page, PageHeader, Row, Rows, TierBadge } from '@/components/page';

interface OrgInfo {
	org_id: string;
	name: string;
	owner_id: string;
	personal: boolean;
	created_at: number;
}

async function authFetch(path: string, opts?: RequestInit) {
	const token = localStorage.getItem('ck:auth_token');
	const headers: Record<string, string> = { 'Content-Type': 'application/json' };
	if (token) headers['Authorization'] = `Bearer ${token}`;
	const res = await fetch(path, { ...opts, headers });
	if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || res.statusText);
	return res.json();
}

export default function ProfilePage() {
	const router = useRouter();
	const [user, setUser] = useState<AuthUser | null>(null);
	const [orgs, setOrgs] = useState<OrgInfo[]>([]);
	const [loading, setLoading] = useState(true);

	// Display name
	const [editName, setEditName] = useState('');
	const [nameError, setNameError] = useState('');
	const [nameSuccess, setNameSuccess] = useState('');
	const [savingName, setSavingName] = useState(false);

	// Password change
	const [currentPassword, setCurrentPassword] = useState('');
	const [newPassword, setNewPassword] = useState('');
	const [confirmPassword, setConfirmPassword] = useState('');
	const [passwordError, setPasswordError] = useState('');
	const [passwordSuccess, setPasswordSuccess] = useState('');
	const [passwordWarning, setPasswordWarning] = useState('');
	const [changingPassword, setChangingPassword] = useState(false);

	// Leave org
	const [leavingOrg, setLeavingOrg] = useState<string | null>(null);

	async function loadOrgs() {
		try {
			const res = await authFetch('/api/orgs');
			setOrgs(res.orgs);
		} catch {
			setOrgs([]);
		}
	}

	async function saveName() {
		setNameError('');
		setNameSuccess('');
		const trimmed = editName.trim();
		if (!trimmed) {
			setNameError('Name cannot be empty');
			return;
		}
		setSavingName(true);
		try {
			await authFetch('/api/auth/me', {
				method: 'PATCH',
				body: JSON.stringify({ name: trimmed }),
			});
			setNameSuccess('Name updated');
			// Update stored user
			if (user) {
				const updated = { ...user, name: trimmed };
				setUser(updated);
				localStorage.setItem('ck:auth_user', JSON.stringify(updated));
			}
		} catch (e) {
			setNameError(e instanceof Error ? e.message : 'Failed to update name');
		} finally {
			setSavingName(false);
		}
	}

	async function changePassword() {
		setPasswordError('');
		setPasswordSuccess('');
		setPasswordWarning('');

		if (!currentPassword || !newPassword || !confirmPassword) {
			setPasswordError('All fields are required');
			return;
		}
		if (newPassword !== confirmPassword) {
			setPasswordError('Passwords do not match');
			return;
		}
		if (newPassword.length < 8) {
			setPasswordError('Password must be at least 8 characters');
			return;
		}
		if (newPassword === currentPassword) {
			setPasswordError('New password must be different from your current password');
			return;
		}

		setChangingPassword(true);
		try {
			// Password change via server proxy
			const token = localStorage.getItem('ck:auth_token');
			const res = await fetch('/api/auth/password', {
				method: 'PUT',
				headers: {
					'Content-Type': 'application/json',
					Authorization: `Bearer ${token}`,
				},
				body: JSON.stringify({
					current_password: currentPassword,
					password: newPassword,
				}),
			});
			if (!res.ok) {
				const err = await res.json().catch(() => ({}));
				throw new Error(err.detail || err.error_description || err.msg || 'Failed to change password');
			}
			const data = await res.json().catch(() => ({}));
			if (data?.access_token && data?.refresh_token) {
				storeTokens(data.access_token, data.refresh_token);
			}
			setPasswordSuccess('Password changed successfully');
			if (data?.other_sessions_revoked === false) {
				setPasswordWarning(
					'Other devices may still be signed in. Sign out on those devices, or ask an administrator to end your sessions.',
				);
			}
			setCurrentPassword('');
			setNewPassword('');
			setConfirmPassword('');
		} catch (e) {
			setPasswordError(e instanceof Error ? e.message : 'Failed to change password');
		} finally {
			setChangingPassword(false);
		}
	}

	async function leaveOrg(orgId: string) {
		if (!user) return;
		setLeavingOrg(orgId);
		try {
			await authFetch(`/api/orgs/${encodeURIComponent(orgId)}/members/${encodeURIComponent(user.id)}`, {
				method: 'DELETE',
			});
			await loadOrgs();
			void loadUserOrgs();
		} catch {
			// silently fail
		} finally {
			setLeavingOrg(null);
		}
	}

	useEffect(() => {
		let cancelled = false;
		(async () => {
			const stored = getStoredUser();
			if (!stored) {
				router.push('/login');
				return;
			}
			let current = stored;
			setUser(current);
			setEditName(current.name || '');
			// Fetch latest name from server
			try {
				const me = await authFetch('/api/auth/me');
				if (me.name) {
					current = { ...current, name: me.name };
					if (!cancelled) {
						setEditName(me.name);
						setUser(current);
					}
					localStorage.setItem('ck:auth_user', JSON.stringify(current));
				}
			} catch {
				/* ignore */
			}
			try {
				const res = await authFetch('/api/orgs');
				if (!cancelled) setOrgs(res.orgs);
			} catch {
				if (!cancelled) setOrgs([]);
			}
			if (!cancelled) setLoading(false);
		})();
		return () => {
			cancelled = true;
		};
	}, [router]);

	return (
		<>
			<title>Profile — CorridorKey</title>
			<Page>
				{loading ? (
					<LoadingState label="Loading profile" />
				) : user ? (
					<>
						<PageHeader title="Profile" />
						<CardGrid>
							<CardColumn>
								<Card title="Account">
									<Rows>
										<Row label="Email">{user.email}</Row>
										<Row label="Tier">
											<TierBadge tier={user.tier} />
										</Row>
									</Rows>
								</Card>

								<Card title="Display name" hint="Shown in place of your email across the site.">
									{nameError && <Message>{nameError}</Message>}
									{nameSuccess && <Message tone="good">{nameSuccess}</Message>}
									<InlineForm onSubmit={() => void saveName()}>
										<Input
											type="text"
											aria-label="Display name"
											value={editName}
											onChange={(e) => setEditName(e.target.value)}
											placeholder="Your display name"
											maxLength={100}
										/>
										<Button type="submit" disabled={savingName}>
											{savingName ? 'Saving…' : 'Save'}
										</Button>
									</InlineForm>
								</Card>

								<Card title="Organizations">
									{orgs.length === 0 ? (
										<Hint>You are not in any organization.</Hint>
									) : (
										<Rows>
											{orgs.map((org) => (
												<Row
													key={org.org_id}
													label={
														<Link href={`/orgs/${org.org_id}`} className="font-semibold hover:underline">
															{org.name}
														</Link>
													}
												>
													<OrgTypeBadge personal={org.personal} />
													{!org.personal && org.owner_id !== user.id && (
														<Button
															variant="outline"
															size="sm"
															onClick={() => void leaveOrg(org.org_id)}
															disabled={leavingOrg === org.org_id}
														>
															Leave
														</Button>
													)}
												</Row>
											))}
										</Rows>
									)}
								</Card>
							</CardColumn>

							<Card title="Change password">
								{passwordError && <Message>{passwordError}</Message>}
								{passwordSuccess && <Message tone="good">{passwordSuccess}</Message>}
								{passwordWarning && <Message>{passwordWarning}</Message>}
								<form
									className="flex flex-col gap-4"
									onSubmit={(e) => {
										e.preventDefault();
										void changePassword();
									}}
								>
									<Field label="Current password">
										<Input
											type="password"
											autoComplete="current-password"
											value={currentPassword}
											onChange={(e) => setCurrentPassword(e.target.value)}
										/>
									</Field>
									<Field label="New password">
										<Input
											type="password"
											autoComplete="new-password"
											value={newPassword}
											onChange={(e) => setNewPassword(e.target.value)}
										/>
									</Field>
									<Field label="Confirm password">
										<Input
											type="password"
											autoComplete="new-password"
											value={confirmPassword}
											onChange={(e) => setConfirmPassword(e.target.value)}
										/>
									</Field>
									<Button type="submit" className="self-start" disabled={changingPassword}>
										{changingPassword ? 'Changing…' : 'Change password'}
									</Button>
								</form>
							</Card>
						</CardGrid>
					</>
				) : null}
			</Page>
		</>
	);
}
