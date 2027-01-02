'use client';

import { Suspense, useState, useSyncExternalStore, type KeyboardEvent } from 'react';
import Link from 'next/link';
import { useRouter, useSearchParams } from 'next/navigation';
import { AuthError, isInterrupted, login, logout, refreshSession } from '@/lib/auth';
import { consumeAfterAuthPath } from '@/lib/entry';
import AuthLayout from '@/components/auth/AuthLayout';
import { Button } from '@/components/ui/button';
import styles from '@/components/auth/auth.module.css';

const SUSPENDED = 'This account has been suspended.';

function LoginForm() {
	const router = useRouter();
	// Set by /auth/confirm after a successful password reset.
	const resetDone = useSearchParams().get('reset') === 'done';
	const [email, setEmail] = useState('');
	const [password, setPassword] = useState('');
	const [error, setError] = useState('');
	const [loading, setLoading] = useState(false);
	const [resetSent, setResetSent] = useState(false);
	const [resetLoading, setResetLoading] = useState(false);
	const [restoring, setRestoring] = useState(false);
	const interrupted = useSyncExternalStore(() => () => {}, isInterrupted, () => false);

	async function handleContinue() {
		setRestoring(true);
		setError('');
		const state = await refreshSession({ restore: true });
		if (state === 'ok') {
			router.push('/clips');
			return;
		}
		setError(
			state === 'later'
				? 'Could not reach the server. Try again in a moment.'
				: 'You are no longer signed in. Please log in.',
		);
		setRestoring(false);
	}

	async function handleSignOut() {
		setRestoring(true);
		setError('');
		await logout();
		setRestoring(false);
	}

	async function handleLogin() {
		if (!email || !password) {
			setError('Email and password required');
			return;
		}
		setLoading(true);
		setError('');
		try {
			const session = await login(email, password);
			if (session.user.tier === 'pending') {
				router.push(`/pending?email=${encodeURIComponent(email)}`);
			} else {
				router.push(consumeAfterAuthPath());
			}
		} catch (e) {
			if (e instanceof AuthError && e.code === 'email_not_confirmed') {
				router.push(`/pending?email=${encodeURIComponent(e.email || email)}`);
				return;
			}
			if (e instanceof AuthError && e.code === 'banned') {
				setError(SUSPENDED);
				return;
			}
			setError(e instanceof Error ? e.message : 'Login failed');
		} finally {
			setLoading(false);
		}
	}

	async function handleForgotPassword() {
		if (!email) {
			setError('Enter your email address first');
			return;
		}
		setResetLoading(true);
		setError('');
		try {
			const res = await fetch('/api/auth/forgot-password', {
				method: 'POST',
				headers: { 'Content-Type': 'application/json' },
				body: JSON.stringify({ email }),
			});
			if (!res.ok) {
				const data = await res.json().catch(() => ({}));
				setError(data.detail ?? 'Failed to send reset email');
				return;
			}
			setResetSent(true);
		} catch {
			setError('Failed to send reset email');
		} finally {
			setResetLoading(false);
		}
	}

	function onKeyDown(e: KeyboardEvent) {
		if (e.key === 'Enter') handleLogin();
	}

	return (
		<>
			<title>Login — CorridorKey</title>
			<AuthLayout title="Log in">
				{resetDone && <div className={styles['auth-note']}>Password updated. Please log in.</div>}

				{error && <div className={styles['auth-error']}>{error}</div>}

				{(interrupted || restoring) && (
					<div className={styles['auth-form']}>
						<p className={styles['section-hint']}>This browser is still signed in.</p>
						<Button size="xl" onClick={handleContinue} disabled={restoring}>
							Continue
						</Button>
						<Button size="xl" variant="outline" onClick={handleSignOut} disabled={restoring}>
							Sign out
						</Button>
					</div>
				)}

				<div className={styles['auth-form']}>
					<label className={styles['auth-field']}>
						<span className={styles['field-label']}>Email</span>
						<input
							type="email"
							className={styles['auth-input']}
							value={email}
							onChange={(e) => setEmail(e.target.value)}
							placeholder="you@studio.com"
							onKeyDown={onKeyDown}
						/>
					</label>
					<label className={styles['auth-field']}>
						<span className={styles['field-label']}>Password</span>
						<input
							type="password"
							className={styles['auth-input']}
							value={password}
							onChange={(e) => setPassword(e.target.value)}
							placeholder="••••••••"
							onKeyDown={onKeyDown}
						/>
					</label>
					<div className={styles['forgot-row']}>
						{resetSent ? (
							<span className={styles.success}>Reset link sent. Check your email.</span>
						) : (
							<button className={styles['forgot-btn']} onClick={handleForgotPassword} disabled={resetLoading}>
								{resetLoading ? 'Sending...' : 'Forgot password?'}
							</button>
						)}
					</div>
					<Button size="xl" onClick={handleLogin} disabled={loading}>
						{loading ? 'Logging in...' : 'Log in'}
					</Button>
				</div>

				<div className={styles['auth-footer']}>
					<span>
						New here? <Link href="/signup">Create an account</Link>
					</span>
				</div>
			</AuthLayout>
		</>
	);
}

export default function LoginPage() {
	return (
		<Suspense>
			<LoginForm />
		</Suspense>
	);
}
