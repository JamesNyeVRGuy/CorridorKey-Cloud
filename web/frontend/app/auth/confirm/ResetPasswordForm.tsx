'use client';

import { useState } from 'react';
import Link from 'next/link';
import { Button } from '@/components/ui/button';
import styles from '@/components/auth/auth.module.css';

const ERRORS: Record<string, string> = {
	weak_password: 'That password is too weak. Use a longer, harder-to-guess password.',
	invalid_or_expired_link: 'This reset link is invalid or has expired.',
	rate_limited: 'Too many attempts. Please wait a minute and try again.',
};

/** New-password form for a recovery link (single-use reset ticket). Calls /api/auth/reset-password. */
export default function ResetPasswordForm({ resetToken, onSuccess }: { resetToken: string; onSuccess: () => void }) {
	const [newPassword, setNewPassword] = useState('');
	const [confirmPassword, setConfirmPassword] = useState('');
	const [busy, setBusy] = useState(false);
	const [error, setError] = useState('');
	const [expired, setExpired] = useState(false);
	const [warning, setWarning] = useState('');

	async function submit() {
		if (!newPassword) {
			setError('Enter a new password');
			return;
		}
		if (newPassword !== confirmPassword) {
			setError('Passwords do not match');
			return;
		}
		setBusy(true);
		setError('');
		try {
			const res = await fetch('/api/auth/reset-password', {
				method: 'POST',
				headers: { 'Content-Type': 'application/json' },
				body: JSON.stringify({
					reset_token: resetToken,
					new_password: newPassword,
				}),
			});
			if (!res.ok) {
				const data = await res.json().catch(() => ({}));
				if (data.code === 'invalid_or_expired_link') setExpired(true);
				setError(ERRORS[data.code] ?? data.detail ?? 'Could not update password');
				return;
			}
			const data = await res.json().catch(() => ({}));
			if (data.other_sessions_revoked === false) {
				setWarning(
					'Password updated. Other devices may still be signed in. Sign in and change your password again on the profile page to sign them out.',
				);
				return;
			}
			onSuccess();
		} catch {
			setError('Could not update password');
		} finally {
			setBusy(false);
		}
	}

	return (
		<div className={styles['auth-form']}>
			{error && <div className={styles['auth-error']}>{error}</div>}
			{warning ? (
				<>
					<div className={styles['auth-error']} role="alert">
						{warning}
					</div>
					<button className={styles['auth-btn']} onClick={onSuccess}>
						Continue to sign in
					</button>
				</>
			) : expired ? (
				<Link href="/login" className={styles['auth-link']}>
					Request a new reset link
				</Link>
			) : (
				<>
					<label className={styles['auth-field']}>
						<span className={styles['field-label']}>New password</span>
						<input
							type="password"
							className={styles['auth-input']}
							value={newPassword}
							onChange={(e) => setNewPassword(e.target.value)}
							placeholder="••••••••"
						/>
					</label>
					<label className={styles['auth-field']}>
						<span className={styles['field-label']}>Confirm password</span>
						<input
							type="password"
							className={styles['auth-input']}
							value={confirmPassword}
							onChange={(e) => setConfirmPassword(e.target.value)}
							placeholder="••••••••"
							onKeyDown={(e) => e.key === 'Enter' && submit()}
						/>
					</label>
					<Button size="xl" onClick={submit} disabled={busy}>
						{busy ? 'Updating...' : 'Set new password'}
					</Button>
				</>
			)}
		</div>
	);
}
