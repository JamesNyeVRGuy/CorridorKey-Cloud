'use client';

import { Suspense, useEffect, useRef, useState, type KeyboardEvent } from 'react';
import Link from 'next/link';
import { useRouter, useSearchParams } from 'next/navigation';
import { login, logout } from '@/lib/auth';
import styles from './page.module.css';

interface TurnstileApi {
	render: (container: HTMLElement, opts: Record<string, unknown>) => string;
	remove: (id: string) => void;
	reset: (id: string) => void;
}

function getTurnstile(): TurnstileApi | undefined {
	return (window as unknown as { turnstile?: TurnstileApi }).turnstile;
}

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
			const payload = inviteToken
				? { email, password, name, invite_token: inviteToken, captcha_token: captchaToken }
				: { email, password, name, company, role, use_case: useCase, captcha_token: captchaToken };
			const res = await fetch(inviteToken ? '/api/auth/signup' : '/api/auth/register', {
				method: 'POST',
				headers: { 'Content-Type': 'application/json' },
				body: JSON.stringify(payload),
			});
			if (!res.ok) {
				const data = await res.json().catch(() => ({ detail: 'Signup failed' }));
				setError(data.detail ?? 'Signup failed');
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

			// Account is created and confirmed; sign in right away. The pending
			// page shows the awaiting-admin-approval state.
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
			<div className={styles['auth-page']}>
				<div className={styles['auth-card']}>
					{/* eslint-disable-next-line @next/next/no-img-element -- static SVG logo */}
					<img src="/Corridor_Digital_Logo.svg" alt="Corridor Digital" className={styles['auth-logo']} />
					<div className={styles['logo-row']}>
						<h1 className={`${styles['auth-title']} mono`}>CORRIDORKEY</h1>
						<span className={`${styles['beta-badge']} mono`}>BETA</span>
					</div>
					<p className={styles['auth-subtitle']}>Create your account</p>

					{error && <div className={`${styles['auth-error']} mono`}>{error}</div>}

					<div className={styles['auth-form']}>
						<label className={styles['auth-field']}>
							<span className={`${styles['field-label']} mono`}>NAME</span>
							<input
								type="text"
								value={name}
								onChange={(e) => setName(e.target.value)}
								placeholder="Your name"
								onKeyDown={onKeyDown}
							/>
						</label>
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

						<div className={styles['profile-section']}>
							<span className={styles['section-hint']}>Optional — helps us review your application faster</span>
							<label className={styles['auth-field']}>
								<span className={`${styles['field-label']} mono`}>COMPANY / STUDIO</span>
								<input
									type="text"
									value={company}
									onChange={(e) => setCompany(e.target.value)}
									placeholder="e.g. Corridor Digital"
									onKeyDown={onKeyDown}
								/>
							</label>
							<label className={styles['auth-field']}>
								<span className={`${styles['field-label']} mono`}>ROLE</span>
								<input
									type="text"
									value={role}
									onChange={(e) => setRole(e.target.value)}
									placeholder="e.g. VFX Artist, Producer, Editor"
									onKeyDown={onKeyDown}
								/>
							</label>
							<label className={styles['auth-field']}>
								<span className={`${styles['field-label']} mono`}>HOW WILL YOU USE CORRIDORKEY?</span>
								<input
									type="text"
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
						<button
							className={styles['auth-btn']}
							onClick={handleSignup}
							disabled={loading || !tosAccepted || (!!turnstileSiteKey && !captchaToken)}
						>
							{loading ? 'Creating account...' : 'Create Account'}
						</button>
					</div>

					<div className={styles['auth-footer']}>
						<span>
							Already have an account? <Link href="/login">Sign in</Link>
						</span>
					</div>
				</div>
			</div>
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
