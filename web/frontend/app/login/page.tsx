'use client';

import { Suspense, useState, type KeyboardEvent } from 'react';
import Link from 'next/link';
import { useRouter, useSearchParams } from 'next/navigation';
import { AuthError, login } from '@/lib/auth';
import styles from './page.module.css';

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
				router.push('/clips');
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
			<div className={styles['auth-page']}>
				<div className={styles['auth-card']}>
					{/* eslint-disable-next-line @next/next/no-img-element -- static SVG logo */}
					<img src="/Corridor_Digital_Logo.svg" alt="Corridor Digital" className={styles['auth-logo']} />
					<div className={styles['logo-row']}>
						<h1 className={`${styles['auth-title']} mono`}>CORRIDORKEY</h1>
						<span className={`${styles['beta-badge']} mono`}>BETA</span>
					</div>
					<p className={styles['auth-subtitle']}>Sign in to your account</p>

					{resetDone && (
						<div className={`${styles['auth-note']} mono`}>Password updated, please sign in.</div>
					)}

					{error && <div className={`${styles['auth-error']} mono`}>{error}</div>}

					<div className={styles['auth-form']}>
						<label className={styles['auth-field']}>
							<span className={`${styles['field-label']} mono`}>EMAIL</span>
							<input
								type="email"
								value={email}
								onChange={(e) => setEmail(e.target.value)}
								placeholder="you@studio.com"
								onKeyDown={onKeyDown}
							/>
						</label>
						<label className={styles['auth-field']}>
							<span className={`${styles['field-label']} mono`}>PASSWORD</span>
							<input
								type="password"
								value={password}
								onChange={(e) => setPassword(e.target.value)}
								placeholder="••••••••"
								onKeyDown={onKeyDown}
							/>
						</label>
						<div className={styles['forgot-row']}>
							{resetSent ? (
								<span className={`${styles['reset-sent']} mono`}>Reset link sent — check your email</span>
							) : (
								<button
									className={styles['forgot-btn']}
									onClick={handleForgotPassword}
									disabled={resetLoading}
								>
									{resetLoading ? 'Sending...' : 'Forgot password?'}
								</button>
							)}
						</div>
						<button className={styles['auth-btn']} onClick={handleLogin} disabled={loading}>
							{loading ? 'Signing in...' : 'Sign In'}
						</button>
					</div>

					<div className={styles['auth-footer']}>
						<span>
							Need an account? <Link href="/signup">Sign up</Link>
						</span>
					</div>
				</div>
			</div>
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
