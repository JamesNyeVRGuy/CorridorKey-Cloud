'use client';

import { Suspense, useEffect, useRef, useState, type KeyboardEvent } from 'react';
import Link from 'next/link';
import { useRouter, useSearchParams } from 'next/navigation';
import { login } from '@/lib/auth';
import { consumeAfterAuthPath } from '@/lib/entry';
import AuthLayout from '@/components/auth/AuthLayout';
import { Button } from '@/components/ui/button';
import styles from '@/components/auth/auth.module.css';

interface TurnstileApi {
	render: (container: HTMLElement, opts: Record<string, unknown>) => string;
	remove: (id: string) => void;
	reset: (id: string) => void;
}

function getTurnstile(): TurnstileApi | undefined {
	return (window as unknown as { turnstile?: TurnstileApi }).turnstile;
}

const ERROR_TEXT: Record<string, string> = {
	email_taken: 'An account with this email already exists. Try signing in instead.',
	captcha_failed: 'CAPTCHA verification failed. Please try again.',
	weak_password: 'That password is too weak. Use a longer, harder-to-guess password.',
	rate_limited: 'Too many attempts. Please wait a minute and try again.',
};

function SignupForm() {
	const router = useRouter();
	const inviteToken = useSearchParams().get('invite') ?? '';
	const [email, setEmail] = useState('');
	const [password, setPassword] = useState('');
	const [name, setName] = useState('');
	const [company, setCompany] = useState('');
	const [role, setRole] = useState('');
	const [useCase, setUseCase] = useState('');
	const [error, setError] = useState('');
	const [loading, setLoading] = useState(false);
	const [tosAccepted, setTosAccepted] = useState(false);

	// Cloudflare Turnstile (CAPTCHA)
	const [turnstileSiteKey, setTurnstileSiteKey] = useState('');
	const [captchaToken, setCaptchaToken] = useState('');
	const [turnstileContainer, setTurnstileContainer] = useState<HTMLDivElement | null>(null);
	const turnstileWidgetId = useRef<string | null>(null);

	// Override body overflow:hidden from globals.css while on this page.
	useEffect(() => {
		const prev = document.body.style.overflow;
		document.body.style.setProperty('overflow', 'auto', 'important');
		return () => {
			document.body.style.overflow = prev;
		};
	}, []);

	useEffect(() => {
		(async () => {
			try {
				const res = await fetch('/api/auth/status');
				if (res.ok) {
					const data = await res.json();
					setTurnstileSiteKey(data.turnstile_site_key || '');
				}
			} catch {
				/* ignore */
			}
		})();
	}, []);

	// Render the Turnstile widget once we have the site key AND the container.
	useEffect(() => {
		if (!turnstileSiteKey || !turnstileContainer) return;
		const w = getTurnstile();
		if (!w) return;
		// Remove any previously rendered widget (re-render on reset).
		if (turnstileWidgetId.current !== null) {
			try {
				w.remove(turnstileWidgetId.current);
			} catch {
				/* ignore */
			}
		}
		turnstileWidgetId.current = w.render(turnstileContainer, {
			sitekey: turnstileSiteKey,
			theme: 'dark',
			callback: (token: string) => setCaptchaToken(token),
			'expired-callback': () => setCaptchaToken(''),
			'error-callback': () => setCaptchaToken(''),
		});
	}, [turnstileSiteKey, turnstileContainer]);

	async function handleSignup() {
		if (!tosAccepted) {
			setError('You must accept the Terms of Service to create an account.');
			return;
		}
		if (!email || !password) {
			setError('Email and password required');
			return;
		}
		if (turnstileSiteKey && !captchaToken) {
			setError('Please complete the CAPTCHA verification.');
			return;
		}
		setLoading(true);
		setError('');
		try {
			const payload: Record<string, string> = { email, password, name, captcha_token: captchaToken };
			if (inviteToken) payload.invite_token = inviteToken;
			if (company) payload.company = company;
			if (role) payload.role = role;
			if (useCase) payload.use_case = useCase;
			const res = await fetch('/api/auth/signup', {
				method: 'POST',
				headers: { 'Content-Type': 'application/json' },
				body: JSON.stringify(payload),
			});
			if (!res.ok) {
				const data = await res.json().catch(() => ({}));
				setError(ERROR_TEXT[data.code] ?? data.detail ?? 'Signup failed');
				// Reset the Turnstile widget so the user can retry.
				if (turnstileWidgetId.current !== null) {
					try {
						getTurnstile()?.reset(turnstileWidgetId.current);
					} catch {
						/* ignore */
					}
					setCaptchaToken('');
				}
				return;
			}

			const data = await res.json().catch(() => ({}));
			if (data.status === 'confirmation_required') {
				router.push(`/pending?email=${encodeURIComponent(data.email || email)}`);
				return;
			}
			// status "active": the account is confirmed, sign in right away.
			try {
				await login(email, password);
				router.push(consumeAfterAuthPath());
			} catch {
				router.push('/login');
			}
		} catch (e) {
			setError(e instanceof Error ? e.message : 'Signup failed');
		} finally {
			setLoading(false);
		}
	}

	function onKeyDown(e: KeyboardEvent) {
		if (e.key === 'Enter') handleSignup();
	}

	return (
		<>
			<title>Sign Up — CorridorKey</title>
			<AuthLayout title="Create your account">
				{error && <div className={styles['auth-error']}>{error}</div>}

				<div className={styles['auth-form']}>
					<label className={styles['auth-field']}>
						<span className={styles['field-label']}>Name</span>
						<input
							type="text"
							className={styles['auth-input']}
							value={name}
							onChange={(e) => setName(e.target.value)}
							placeholder="Your name"
							onKeyDown={onKeyDown}
						/>
					</label>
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

					<div className={styles['auth-optional']}>
						<span className={styles['section-hint']}>Optional: tell us a bit about yourself</span>
						<label className={styles['auth-field']}>
							<span className={styles['field-label']}>Company / studio</span>
							<input
								type="text"
								className={styles['auth-input']}
								value={company}
								onChange={(e) => setCompany(e.target.value)}
								placeholder="e.g. Corridor Digital"
								onKeyDown={onKeyDown}
							/>
						</label>
						<label className={styles['auth-field']}>
							<span className={styles['field-label']}>Role</span>
							<input
								type="text"
								className={styles['auth-input']}
								value={role}
								onChange={(e) => setRole(e.target.value)}
								placeholder="e.g. VFX Artist, Producer, Editor"
								onKeyDown={onKeyDown}
							/>
						</label>
						<label className={styles['auth-field']}>
							<span className={styles['field-label']}>How will you use CorridorKey?</span>
							<input
								type="text"
								className={styles['auth-input']}
								value={useCase}
								onChange={(e) => setUseCase(e.target.value)}
								placeholder="e.g. Green screen compositing for short films"
								onKeyDown={onKeyDown}
							/>
						</label>
					</div>

					<label className={styles['tos-check']}>
						<input type="checkbox" checked={tosAccepted} onChange={(e) => setTosAccepted(e.target.checked)} />
						<span>I agree to not redistribute content processed through this platform</span>
					</label>
					{turnstileSiteKey && <div className={styles['turnstile-wrap']} ref={setTurnstileContainer}></div>}
					<Button
						size="xl"
						onClick={handleSignup}
						disabled={loading || !tosAccepted || (!!turnstileSiteKey && !captchaToken)}
					>
						{loading ? 'Creating account...' : 'Create account'}
					</Button>
				</div>

				<div className={styles['auth-footer']}>
					<span>
						Already have an account? <Link href="/login">Log in</Link>
					</span>
				</div>
			</AuthLayout>
		</>
	);
}

export default function SignupPage() {
	return (
		<Suspense>
			<SignupForm />
		</Suspense>
	);
}
