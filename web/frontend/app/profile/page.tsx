'use client';

import { useEffect, useState } from 'react';
import Link from 'next/link';
import { useRouter } from 'next/navigation';
import { getStoredUser, storeTokens, type AuthUser } from '@/lib/auth';
import styles from './page.module.css';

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
			<div className={styles['profile-page']}>
				{loading ? (
					<div className={styles.loading}>Loading...</div>
				) : user ? (
					<>
						<div className={styles['profile-header']}>
							<h1 className={styles['page-title']}>Profile</h1>
						</div>

						{/* Account Info */}
						<div className={styles.section}>
							<h2 className={styles['section-title']}>Account</h2>
							<div className={styles['info-grid']}>
								<div className={styles['info-row']}>
									<span className={styles['info-label']}>Email</span>
									<span className={styles['info-value']}>{user.email}</span>
								</div>
								<div className={styles['info-row']}>
									<span className={styles['info-label']}>Tier</span>
									<span className={styles['tier-badge']} data-tier={user.tier}>
										{user.tier}
									</span>
								</div>
							</div>
						</div>

						{/* Display Name */}
						<div className={styles.section}>
							<h2 className={styles['section-title']}>Display name</h2>
							<div className={styles['name-form']}>
								{nameError && <div className={styles['form-error']}>{nameError}</div>}
								{nameSuccess && <div className={styles['form-success']}>{nameSuccess}</div>}
								<div className={styles['name-row']}>
									<input
										type="text"
										className={styles['name-input']}
										value={editName}
										onChange={(e) => setEditName(e.target.value)}
										placeholder="Your display name"
										maxLength={100}
									/>
									<button
										className={`${styles.btn} ${styles['btn-primary']}`}
										onClick={saveName}
										disabled={savingName}
									>
										{savingName ? '...' : 'Save'}
									</button>
								</div>
								<p className={styles['name-hint']}>
									This name is shown in place of your email across the platform.
								</p>
							</div>
						</div>

						{/* Change Password */}
						<div className={styles.section}>
							<h2 className={styles['section-title']}>Change password</h2>
							<div className={styles['password-form']}>
								{passwordError && <div className={styles['form-error']}>{passwordError}</div>}
								{passwordSuccess && <div className={styles['form-success']}>{passwordSuccess}</div>}
								{passwordWarning && <div className={styles['form-error']} role="alert">{passwordWarning}</div>}
								<label className={styles['form-field']}>
									<span className={styles['field-label']}>Current password</span>
									<input
										type="password"
										autoComplete="current-password"
										value={currentPassword}
										onChange={(e) => setCurrentPassword(e.target.value)}
										placeholder="••••••••"
									/>
								</label>
								<label className={styles['form-field']}>
									<span className={styles['field-label']}>New password</span>
									<input
										type="password"
										autoComplete="new-password"
										value={newPassword}
										onChange={(e) => setNewPassword(e.target.value)}
										placeholder="••••••••"
									/>
								</label>
								<label className={styles['form-field']}>
									<span className={styles['field-label']}>Confirm password</span>
									<input
										type="password"
										autoComplete="new-password"
										value={confirmPassword}
										onChange={(e) => setConfirmPassword(e.target.value)}
										placeholder="••••••••"
									/>
								</label>
								<button
									className={`${styles.btn} ${styles['btn-primary']}`}
									onClick={changePassword}
									disabled={changingPassword}
								>
									{changingPassword ? 'Changing...' : 'Change password'}
								</button>
							</div>
						</div>

						{/* Organizations */}
						<div className={styles.section}>
							<h2 className={styles['section-title']}>
								Organizations <span className={styles.count}>{orgs.length}</span>
							</h2>
							{orgs.length === 0 ? (
								<p className={styles['empty-text']}>No organization memberships.</p>
							) : (
								<div className={styles['org-list']}>
									{orgs.map((org) => (
										<Link
											key={org.org_id}
											href="/orgs"
											className={styles['org-card']}
											onClick={() => localStorage.setItem('ck:selected_org', org.org_id)}
										>
											<div className={styles['org-info']}>
												<span className={styles['org-name']}>{org.name}</span>
												{org.personal ? (
													<span className={`${styles['org-type']} ${styles.personal}`}>Personal</span>
												) : (
													<span className={`${styles['org-type']} ${styles.team}`}>Team</span>
												)}
											</div>
											{!org.personal && org.owner_id !== user.id && (
												<button
													className={`${styles.btn} ${styles['btn-subtle']}`}
													onClick={() => leaveOrg(org.org_id)}
													disabled={leavingOrg === org.org_id}
												>
													Leave
												</button>
											)}
										</Link>
									))}
								</div>
							)}
						</div>
					</>
				) : null}
			</div>
		</>
	);
}
