'use client';

import { useState, type KeyboardEvent } from 'react';
import Link from 'next/link';
import { useRouter } from 'next/navigation';
import { login, logout } from '@/lib/auth';
import styles from './page.module.css';

export default function LoginPage() {
	const router = useRouter();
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
			if (session.user.tier === 'rejected') {
				setError('Your account has been rejected. Contact an administrator.');
				logout();
			} else if (session.user.tier === 'pending') {
				router.push('/pending');
			} else {
				router.push('/clips');
			}
		} catch (e) {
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
								<button className={styles['forgot-btn']} onClick={handleForgotPassword} disabled={resetLoading}>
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
							Have an invite? <Link href="/signup">Sign up</Link>
						</span>
					</div>
				</div>
			</div>
		</>
	);
}
