'use client';

import { useEffect, useRef, useState } from 'react';
import Link from 'next/link';
import { useRouter } from 'next/navigation';
import { logout, storeTokens } from '@/lib/auth';
import styles from './page.module.css';

const ERROR_TEXT: Record<string, string> = {
	email_not_confirmed: 'Your email address has not been confirmed yet. The link may have expired.',
	banned: 'This account has been suspended.',
};

export default function ConfirmPage() {
	const router = useRouter();
	const started = useRef(false);
	const [error, setError] = useState('');

	useEffect(() => {
		if (started.current) return;
		started.current = true;

		async function confirm() {
			const params = new URLSearchParams(window.location.hash.replace(/^#/, ''));
			const accessToken = params.get('access_token');
			const refresh = params.get('refresh_token');
			// Drop the tokens from the address bar and history.
			window.history.replaceState(null, '', window.location.pathname);

			if (!accessToken || !refresh) {
				setError(params.get('error_description') ?? 'This confirmation link is invalid or has expired.');
				return;
			}
			try {
				storeTokens(accessToken, refresh);
				const res = await fetch('/api/auth/confirmed', {
					method: 'POST',
					headers: { Authorization: `Bearer ${accessToken}` },
				});
				const data = await res.json().catch(() => ({}));
				if (!res.ok) {
					logout();
					setError(ERROR_TEXT[data.code] ?? data.detail ?? 'We could not confirm your email.');
					return;
				}
				storeTokens(accessToken, refresh, data.user);
				router.replace('/clips');
			} catch {
				logout();
				setError('We could not confirm your email. Please try again.');
			}
		}
		confirm();
	}, [router]);

	return (
		<>
			<title>Confirming Email — CorridorKey</title>
			<div className={styles['auth-page']}>
				<div className={styles['auth-card']}>
					{/* eslint-disable-next-line @next/next/no-img-element -- static SVG logo */}
					<img src="/Corridor_Digital_Logo.svg" alt="Corridor Digital" className={styles['auth-logo']} />
					<div className={styles['logo-row']}>
						<h1 className={`${styles['auth-title']} mono`}>CORRIDORKEY</h1>
						<span className={`${styles['beta-badge']} mono`}>BETA</span>
					</div>
					{error ? (
						<>
							<h2 className={styles['pending-title']}>Confirmation Failed</h2>
							<p className={styles['pending-text']}>{error}</p>
							<Link href="/pending" className={styles['resend-btn']}>
								Resend confirmation email
							</Link>
						</>
					) : (
						<>
							<h2 className={styles['pending-title']}>Confirming your email...</h2>
							<p className={styles['pending-text']}>One moment while we activate your account.</p>
						</>
					)}
					<div className={styles['auth-footer']}>
						<Link href="/login">Back to sign in</Link>
					</div>
				</div>
			</div>
		</>
	);
}
