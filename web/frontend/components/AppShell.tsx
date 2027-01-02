'use client';

import Link from 'next/link';
import { usePathname, useRouter } from 'next/navigation';
import { useCallback, useEffect, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import { liveSocket, pageVisibility, type WSMessage } from '@/lib/ws';
import { skipResync } from '@/lib/liveSocket';
import { startPolling } from '@/lib/poller';
import { announceJobFinish } from '@/lib/stores/jobToasts';
import { useLiveStatus } from '@/lib/useLiveUpdates';
import { refreshClips } from '@/lib/stores/clips';
import { refreshJobs, updateJobFromWS, useJobs } from '@/lib/stores/jobs';
import { formatUploadPassLabel } from '@/lib/uploadProgress';
import { refreshDevice, useSystem } from '@/lib/stores/system';
import { refreshNodes, useNodes } from '@/lib/stores/nodes';
import { useOrgs, switchOrg, loadUserOrgs } from '@/lib/stores/orgs';
import { refreshCredits, useCredits } from '@/lib/stores/credits';
import { formatCreditsLeft } from '@/lib/credits';
import { canShowOrgsNav, hasTeamOrg } from '@/lib/orgAccess';
import { toast } from '@/lib/stores/toasts';
import { ensureSession, finishSignOut, logout, getStoredUser, hasSession, initAuth } from '@/lib/auth';
import GuidedTour from '@/components/GuidedTour';
import AddressAlertPopup from '@/components/AddressAlertPopup';
import VramMeter from '@/components/VramMeter';
import Wordmark from '@/components/Wordmark';
import ToastContainer from '@/components/ToastContainer';
import KeyboardHelp from '@/components/KeyboardHelp';
import { useNavDrawer } from '@/components/nav/useNavDrawer';
import {
	Select,
	SelectContent,
	SelectItem,
	SelectTrigger,
	SelectValue,
} from '@/components/ui/select';
import styles from './AppShell.module.css';

const publicPaths = [
	'/login',
	'/signup',
	'/pending',
	'/auth/confirm',
	'/status',
	'/terms',
	'/privacy',
];

// No cx/clsx helper exists in this codebase (see ContextMenu.tsx) — module-local
// conditional className joiner, same idiom.
function cx(...names: (string | false | null | undefined)[]): string {
	return names.filter(Boolean).join(' ');
}

interface NavItem {
	href: string;
	label: string;
	icon: string;
}

function NavIcon({ icon }: { icon: string }) {
	switch (icon) {
		case 'film':
			return (
				<svg width="16" height="16" viewBox="0 0 16 16" fill="none">
					<rect x="2" y="3" width="12" height="10" rx="1.5" stroke="currentColor" strokeWidth="1.2" />
					<path
						d="M5 3v10M11 3v10M2 6.5h3M11 6.5h3M2 9.5h3M11 9.5h3"
						stroke="currentColor"
						strokeWidth="1.0"
					/>
				</svg>
			);
		case 'layers':
			return (
				<svg width="16" height="16" viewBox="0 0 16 16" fill="none">
					<path
						d="M2 8l6 3.5L14 8M2 10.5l6 3.5 6-3.5M2 5.5L8 9l6-3.5L8 2 2 5.5z"
						stroke="currentColor"
						strokeWidth="1.2"
						strokeLinejoin="round"
					/>
				</svg>
			);
		case 'server':
			return (
				<svg width="16" height="16" viewBox="0 0 16 16" fill="none">
					<rect x="2" y="2" width="12" height="4" rx="1" stroke="currentColor" strokeWidth="1.2" />
					<rect x="2" y="10" width="12" height="4" rx="1" stroke="currentColor" strokeWidth="1.2" />
					<path d="M2 8h12" stroke="currentColor" strokeWidth="1.0" strokeDasharray="2 1.5" />
					<circle cx="5" cy="4" r="0.8" fill="currentColor" />
					<circle cx="5" cy="12" r="0.8" fill="currentColor" />
				</svg>
			);
		case 'sliders':
			return (
				<svg width="16" height="16" viewBox="0 0 16 16" fill="none">
					<line x1="2" y1="4" x2="14" y2="4" stroke="currentColor" strokeWidth="1.2" />
					<line x1="2" y1="8" x2="14" y2="8" stroke="currentColor" strokeWidth="1.2" />
					<line x1="2" y1="12" x2="14" y2="12" stroke="currentColor" strokeWidth="1.2" />
					<circle cx="5" cy="4" r="1.5" fill="var(--surface-2)" stroke="currentColor" strokeWidth="1.2" />
					<circle cx="10" cy="8" r="1.5" fill="var(--surface-2)" stroke="currentColor" strokeWidth="1.2" />
					<circle cx="7" cy="12" r="1.5" fill="var(--surface-2)" stroke="currentColor" strokeWidth="1.2" />
				</svg>
			);
		case 'org':
			return (
				<svg width="16" height="16" viewBox="0 0 16 16" fill="none">
					<circle cx="8" cy="5" r="2.5" stroke="currentColor" strokeWidth="1.2" />
					<path d="M3 14c0-2.8 2.2-5 5-5s5 2.2 5 5" stroke="currentColor" strokeWidth="1.2" />
				</svg>
			);
		case 'shield':
			return (
				<svg width="16" height="16" viewBox="0 0 16 16" fill="none">
					<path
						d="M8 1.5L3 3.5v4c0 3.5 2.5 5.5 5 6.5 2.5-1 5-3 5-6.5v-4L8 1.5z"
						stroke="currentColor"
						strokeWidth="1.2"
						strokeLinejoin="round"
					/>
				</svg>
			);
		default:
			return null;
	}
}

export default function AppShell({ children }: { children: ReactNode }) {
	const pathname = usePathname();
	const router = useRouter();

	const [mounted, setMounted] = useState(false);
	const [authChecked, setAuthChecked] = useState(false);
	const [authEnabled, setAuthEnabled] = useState(false);
	const [banner, setBanner] = useState<{ message: string; level: string } | null>(null);
	const { active: live, connected } = useLiveStatus();
	const {
		open: navOpen,
		close: closeNav,
		toggle: toggleNav,
		menuButtonRef,
		navRef,
	} = useNavDrawer(pathname);

	const storesInitialized = useRef(false);
	const storesFetchedAt = useRef(0);

	const userOrgs = useOrgs((s) => s.userOrgs);
	const deletedOrgs = useOrgs((s) => s.deletedOrgs);
	const userOrgIds = new Set(userOrgs.map((org) => org.org_id));
	const activeOrgId = useOrgs((s) => s.activeOrgId);
	const activeOrg = userOrgs.find((org) => org.org_id === activeOrgId);
	const availableSeconds = useCredits((s) => s.availableSeconds);
	const creditsLabel = formatCreditsLeft(availableSeconds);
	const lastOrgIdRef = useRef(activeOrgId);
	const runningJobs = useJobs((s) => s.runningJobs);
	const activeJobCount = useJobs((s) => s.runningJobs.length + s.queuedJobs.length);
	const nodes = useNodes((s) => s.nodes);
	const device = useSystem((s) => s.device);
	const vramNodes = authEnabled ? nodes.filter((node) => !!node.org_id && userOrgIds.has(node.org_id)) : nodes;

	// The original app was client-rendered only (adapter-static fallback). In Next.js
	// "/" is prerendered, so gate every render-path read of localStorage behind
	// `mounted` to avoid a hydration mismatch.
	useEffect(() => {
		setMounted(true);
		void finishSignOut();
	}, []);

	const signedIn = mounted && hasSession();
	const user = mounted ? getStoredUser() : null;

	const isPublicPage =
		pathname === '/' || publicPaths.some((p) => pathname.startsWith(p));

	useEffect(() => {
		if (!mounted || isPublicPage || !signedIn) return;
		// Images and video cannot renew the sign-in themselves, so do it well before it ends.
		const renew = () => { void ensureSession(15 * 60_000); };
		const renewIfVisible = () => { if (!pageVisibility.isHidden()) renew(); };
		renew();
		const timer = window.setInterval(renew, 10 * 60_000);
		const stopListening = pageVisibility.onVisibilityChange(renewIfVisible);
		return () => {
			window.clearInterval(timer);
			stopListening();
		};
	}, [mounted, isPublicPage, signedIn]);

	const navItems: NavItem[] = [
		{ href: '/clips', label: 'Clips', icon: 'film' },
		{ href: '/jobs', label: 'Jobs', icon: 'layers' },
		{ href: '/nodes', label: 'Nodes', icon: 'server' },
		{ href: '/settings', label: 'Settings', icon: 'sliders' },
	];
	if (authEnabled && canShowOrgsNav(user?.tier, userOrgs, deletedOrgs))
		navItems.push({ href: '/orgs', label: 'Orgs', icon: 'org' });
	if (authEnabled && user?.tier === 'platform_admin')
		navItems.push({ href: '/admin', label: 'Admin', icon: 'shield' });

	// Clip detail needs every pixel for the viewer: the desktop sidebar shrinks
	// to an icon rail there and expands over the page on hover or focus.
	const railNav = /^\/clips\/[^/]+/.test(pathname);

	function isActive(href: string): boolean {
		return pathname === href || pathname.startsWith(href + '/');
	}

	const fetchBanner = useCallback(async (signal: AbortSignal) => {
		try {
			const res = await fetch('/api/banner', { signal });
			if (res.ok) {
				const data = await res.json();
				if (!signal.aborted) setBanner(data.message ? data : null);
			}
		} catch {
			/* ignore */
		}
	}, []);

	// Everything that socket events keep current, refetched over REST. The
	// `jobs` topic covers jobs, clips and credits; `nodes` covers nodes.
	const refreshLiveStores = useCallback(
		(jobs: boolean, nodes: boolean) => {
			if (jobs) {
				refreshJobs();
				refreshClips();
				refreshCredits();
			}
			if (nodes) refreshNodes();
		},
		[],
	);

	const handleMessage = useCallback(
		(msg: WSMessage) => {
			if (msg.type === 'job:progress') {
				const d = msg.data as {
					job_id: string;
					clip_name: string;
					current: number;
					total: number;
					phase?: '' | 'downloading' | 'first_pass' | 'keying' | 'uploading';
					phase_current?: number;
					phase_total?: number;
				};
				const updates: Partial<import('@/lib/api').Job> = {
					current_frame: d.current,
					total_frames: d.total,
					status: 'running',
				};
				if (d.phase !== undefined) updates.phase = d.phase;
				if (d.phase_current !== undefined) updates.phase_current = d.phase_current;
				if (d.phase_total !== undefined) updates.phase_total = d.phase_total;
				const found = updateJobFromWS(d.job_id, updates);
				// Job not in stores yet — fetch it
				if (!found) refreshJobs();
			} else if (msg.type === 'job:status') {
				const d = msg.data as { job_id: string; status: string; error?: string };
				updateJobFromWS(d.job_id, { status: d.status, error_message: d.error ?? null });
				announceJobFinish(d.job_id, d.status, d.error);
				refreshJobs();
				refreshClips();
				if (d.status === 'completed' || d.status === 'failed') refreshCredits();
			} else if (msg.type === 'job:upload_progress') {
				const d = msg.data as { job_id: string; pass_name: string };
				updateJobFromWS(d.job_id, { upload_pass: d.pass_name });
			} else if (msg.type === 'job:warning') {
				const d = msg.data as { message: string };
				toast.warning(d.message);
			} else if (msg.type === 'vram:update') {
				const d = msg.data as {
					total: number;
					allocated: number;
					free: number;
					reserved: number;
					name: string;
				};
				useSystem.setState({ vram: { ...d, available: true } });
			} else if (msg.type === 'clip:state_changed') {
				refreshClips();
			} else if (msg.type === 'node:update' || msg.type === 'node:offline') {
				// Re-fetch from /api/farm which applies org filtering,
				// instead of blindly pushing unfiltered WS data into the store
				refreshNodes();
			}
		},
		[],
	);

	const initAppStores = useCallback(() => {
		if (storesInitialized.current) return;
		storesInitialized.current = true;
		refreshDevice();
		loadUserOrgs();
		storesFetchedAt.current = Date.now();
		refreshLiveStores(true, true);
	}, [refreshLiveStores]);

	// Listening is free; pages that show live state open the socket (useLiveUpdates).
	useEffect(() => {
		const unsubscribeMessage = liveSocket.onMessage(handleMessage);
		const unsubscribeSync = liveSocket.onSync((gained, first) => {
			if (!skipResync(first, storesFetchedAt.current)) {
				refreshLiveStores(gained.has('jobs'), gained.has('nodes'));
			}
		});
		return () => {
			unsubscribeMessage();
			unsubscribeSync();
		};
	}, [handleMessage, refreshLiveStores]);

	// What the page's socket topics do not cover (everything, on pages without the
	// socket) is polled, to keep the sidebar, activity bar and toasts current.
	useEffect(() => {
		if (!authChecked || isPublicPage) return;
		const poll = () => {
			const topics = liveSocket.getTopics();
			refreshLiveStores(!topics.has('jobs'), !topics.has('nodes'));
		};
		return startPolling({ poll, ...pageVisibility });
	}, [authChecked, isPublicPage, refreshLiveStores]);

	useEffect(() => {
		useSystem.setState({ wsConnected: connected });
	}, [connected]);

	useEffect(() => {
		if (lastOrgIdRef.current === activeOrgId) return;
		lastOrgIdRef.current = activeOrgId;
		if (!authChecked || isPublicPage || !authEnabled || !activeOrgId) return;
		useCredits.setState({ availableSeconds: null, orgId: activeOrgId });
		void refreshCredits();
	}, [activeOrgId, authChecked, isPublicPage, authEnabled]);

	// Re-check when navigating from public page (login/signup) to app page
	useEffect(() => {
		const isPublic =
			pathname === '/' || publicPaths.some((p) => pathname.startsWith(p));
		if (!isPublic && hasSession() && authChecked && !storesInitialized.current) {
			initAppStores();
		}
	}, [pathname, authChecked, initAppStores]);

	useEffect(() => {
		let cancelled = false;

		const currentPath = window.location.pathname;
		const token = hasSession();
		const isPublic =
			currentPath === '/' || publicPaths.some((p) => currentPath.startsWith(p));

		// Quick path: if we have a token and we're on app pages, show the shell
		// immediately without waiting for the auth status check. The API interceptor
		// handles 401s if the token turns out to be invalid.
		if (token && !isPublic) {
			setAuthChecked(true);
		}

		// Fetch banner once on all pages; abort it if the shell unmounts.
		const bannerController = new AbortController();
		fetchBanner(bannerController.signal);

		// Check auth status and persist GoTrue URL (CRKY-63)
		void (async () => {
			try {
				const { enabled } = await initAuth();
				if (cancelled) return;
				setAuthEnabled(enabled);
				useCredits.setState({ authEnabled: enabled });
				if (enabled) {
					if (!token && !isPublic) {
						// No token on an app page — redirect to login
						router.replace('/login');
						return;
					}
					if (
						token &&
						isPublic &&
						currentPath !== '/pending' &&
						!currentPath.startsWith('/auth/confirm') &&
						!currentPath.startsWith('/status') &&
						!currentPath.startsWith('/terms') &&
						!currentPath.startsWith('/privacy') &&
						currentPath !== '/' // the landing page redirects on its own
					) {
						// Already logged in but on login/signup — go to the app
						router.replace('/clips');
						return;
					}
				}
			} catch {
				// Auth endpoint not available — assume auth disabled
			}
			if (cancelled) return;

			setAuthChecked(true);

			// Only load stores on app pages, not login/signup/pending
			if (isPublic) return;

			initAppStores();
		})();

		return () => {
			cancelled = true;
			bannerController.abort();
		};
	}, [router, initAppStores, fetchBanner]);

	async function handleLogout() {
		await logout();
		// Full reload on purpose: it drops every in-memory store (jobs, clips, orgs) and the websocket.
		// eslint-disable-next-line @next/next/no-location-assign-relative-destination
		window.location.href = '/login';
	}

	function handleOrgSwitch(orgId: string) {
		lastOrgIdRef.current = orgId;
		switchOrg(orgId);
		// Refresh all data-dependent stores for the new org context
		refreshClips();
		refreshJobs();
		if (authEnabled) {
			useCredits.setState({ availableSeconds: null, orgId });
			void refreshCredits();
		}
	}

	if (isPublicPage) {
		return (
			<>
				{children}
				<ToastContainer />
				<KeyboardHelp />
			</>
		);
	}

	return (
		<>
			{authChecked && (
				<div className={styles['layout-root']}>
					<header className={styles['mobile-topbar']} inert={navOpen}>
						<Link href="/clips" className={styles['topbar-logo']}>
							<Wordmark />
						</Link>
						<button
							ref={menuButtonRef}
							type="button"
							className={styles['menu-btn']}
							aria-label={navOpen ? 'Close navigation' : 'Open navigation'}
							aria-expanded={navOpen}
							aria-controls="app-nav"
							onClick={toggleNav}
							data-tour="nav-menu"
						>
							<svg width="20" height="20" viewBox="0 0 20 20" fill="none" aria-hidden="true">
								<path d="M3 5h14M3 10h14M3 15h14" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" />
							</svg>
						</button>
					</header>
					{banner?.message && (
						<div
							className={cx(
								styles['site-banner'],
								banner.level === 'warning' ? styles['banner-warning'] : '',
								banner.level === 'critical' ? styles['banner-critical'] : '',
							)}
						>
							<span className={styles['banner-text']}>{banner.message}</span>
						</div>
					)}
					<div className={cx(styles.shell, railNav && styles['has-rail'])}>
						{navOpen && <div className={styles['nav-backdrop']} onClick={closeNav} aria-hidden="true" />}
						<nav
							id="app-nav"
							ref={navRef}
							aria-label="Primary"
							className={cx(styles.sidebar, navOpen && styles.open, railNav && styles.rail)}
						>
							<div className={styles['sidebar-top']}>
								<Link href="/clips" className={styles.logo} onClick={closeNav}>
									<span className={styles['logo-mark']} aria-hidden="true">
										CK
									</span>
									<Wordmark className={styles['logo-product']} />
								</Link>

								{authEnabled && userOrgs.length > 1 ? (
									<div className={styles['org-switcher']}>
										<Select value={activeOrgId} onValueChange={handleOrgSwitch}>
											<SelectTrigger
												className="w-full min-w-0 rounded-(--radius-sm) border-(--border-control) bg-(--surface-3) px-2.5 text-xs text-(--text-primary) transition-[border-color,background-color,box-shadow] hover:border-(--text-secondary) hover:bg-(--surface-4) data-[size=default]:h-(--control-h) *:data-[slot=select-value]:min-w-0 *:data-[slot=select-value]:truncate [&>svg]:transition-transform data-[state=open]:[&>svg]:rotate-180"
												aria-label="Switch organization"
												title={activeOrg?.name}
											>
												<SelectValue placeholder="Switch organization" />
											</SelectTrigger>
											<SelectContent
												sideOffset={4}
												className="z-[600] max-h-[min(18rem,var(--radix-select-content-available-height))] w-(--radix-select-trigger-width) max-w-[calc(100vw-2rem)] rounded-(--radius-sm) border-(--border-control)/50 bg-popover shadow-xl"
											>
												{userOrgs.map((org) => (
													<SelectItem
														key={org.org_id}
														value={org.org_id}
														title={org.name}
														className="min-h-(--control-h) cursor-pointer py-1.5 pr-8 pl-2.5 text-xs text-(--text-secondary) focus:bg-accent focus:text-(--text-primary) data-[state=checked]:text-(--text-primary) [&>span:last-child]:min-w-0 [&>span:last-child]:overflow-hidden [&_svg]:text-primary"
													>
														<span className="block truncate">{org.name}</span>
													</SelectItem>
												))}
											</SelectContent>
										</Select>
									</div>
								) : (
									authEnabled &&
									hasTeamOrg(userOrgs) && (
										<div className={styles['org-label']}>{userOrgs[0]?.name}</div>
									)
								)}

								<div className={styles['nav-links']}>
									{navItems.map((item) => (
										<Link
											key={item.href}
											href={item.href}
											className={cx(styles['nav-link'], isActive(item.href) && styles.active)}
										aria-current={isActive(item.href) ? 'page' : undefined}
															onClick={closeNav}
									>
											<span className={styles['nav-icon']}>
												<NavIcon icon={item.icon} />
											</span>
											<span className="nav-label">{item.label}</span>
											{item.href === '/jobs' && activeJobCount > 0 && (
												<span className={styles['nav-badge']}>{activeJobCount}</span>
											)}
											{item.href === '/nodes' && nodes.length > 0 && (
												<span className={styles['nav-badge']}>{nodes.length}</span>
											)}
										</Link>
									))}
								</div>
							</div>

							<div className={styles['sidebar-bottom']}>
								{vramNodes.length > 0 && <VramMeter nodes={vramNodes} />}
								{!authEnabled || user?.tier === 'platform_admin' ? (
									<>
										<div className={styles['device-row']}>
											{live && (
												<span
													className={cx(styles['device-dot'], connected && styles.online)}
													title={connected ? 'Live' : 'Offline'}
													aria-label={connected ? 'Live' : 'Offline'}
												/>
											)}
											<span className={styles['device-label']}>{device}</span>
											{live && (
												<span
													className={cx(styles['conn-badge'], connected && styles.live)}
												>
													{connected ? 'Live' : 'Offline'}
												</span>
											)}
										</div>
									</>
								) : (
									<>
										{creditsLabel && (
											<div
												title="GPU credits"
												aria-label={`GPU credits: ${creditsLabel}`}
												role="status"
												className={cx(
													styles['credit-indicator'],
													(availableSeconds ?? 0) > 0 ? styles.positive : '',
													(availableSeconds ?? 0) <= 0 ? styles.negative : '',
												)}
											>
												<span className={styles['credit-icon']}>GPU</span>
												<span className={styles['credit-amt']}>
													{creditsLabel}
												</span>
											</div>
										)}
										{live && (
											<div className={styles['device-row']}>
												<span
													className={cx(styles['device-dot'], connected && styles.online)}
													title={connected ? 'Connected' : 'Offline'}
													aria-label={connected ? 'Connected' : 'Offline'}
												/>
												<span
													className={cx(styles['conn-badge'], connected && styles.live)}
												>
													{connected ? 'Connected' : 'Offline'}
												</span>
											</div>
										)}
									</>
								)}
								<div className={styles['external-links']}>
									<a
										href="https://discord.gg/nzz5ecPwCM"
										target="_blank"
										rel="noopener"
										className={styles['external-link']}
									>
										<svg width="14" height="14" viewBox="0 0 16 16" fill="currentColor">
											<path d="M13.5 3.2A12.3 12.3 0 0 0 10.3 2a8 8 0 0 0-.4.8 11.5 11.5 0 0 0-3.8 0A8 8 0 0 0 5.7 2 12.3 12.3 0 0 0 2.5 3.2 13.7 13.7 0 0 0 .1 12.5a12.4 12.4 0 0 0 3.8 2 9 9 0 0 0 .8-1.3 8 8 0 0 1-1.3-.6l.3-.2a8.8 8.8 0 0 0 7.6 0l.3.2a8 8 0 0 1-1.3.6 9 9 0 0 0 .8 1.3 12.4 12.4 0 0 0 3.8-2A13.7 13.7 0 0 0 13.5 3.2ZM5.3 10.7c-.8 0-1.5-.8-1.5-1.7s.7-1.7 1.5-1.7 1.5.8 1.5 1.7-.7 1.7-1.5 1.7Zm5.4 0c-.8 0-1.5-.8-1.5-1.7s.7-1.7 1.5-1.7 1.5.8 1.5 1.7-.7 1.7-1.5 1.7Z" />
										</svg>
										Discord
									</a>
									<a
										href="https://buymeacoffee.com/dcrepublic"
										target="_blank"
										rel="noopener"
										className={`${styles['external-link']} ${styles['support-link']}`}
									>
										<svg width="14" height="14" viewBox="0 0 16 16" fill="currentColor">
											<path d="M2 4.5A1.5 1.5 0 0 1 3.5 3h7A1.5 1.5 0 0 1 12 4.5v.5h.5A1.5 1.5 0 0 1 14 6.5v1A1.5 1.5 0 0 1 12.5 9H12v.5A1.5 1.5 0 0 1 10.5 11h-7A1.5 1.5 0 0 1 2 9.5v-5Zm10 1v3h.5a.5.5 0 0 0 .5-.5v-1a.5.5 0 0 0-.5-.5H12ZM3 12.5a.5.5 0 0 1 .5-.5h7a.5.5 0 0 1 0 1h-7a.5.5 0 0 1-.5-.5Z" />
										</svg>
										Support
									</a>
								</div>
								{authEnabled && (
									<div className={styles['user-row']}>
										<Link
											href="/settings?tab=account"
											className={styles['user-email']}
													title="Account settings"
										>
											<span className={styles.avatar} aria-hidden="true">
												{(user?.name || user?.email || '?').charAt(0).toUpperCase()}
											</span>
											<span className={styles['user-name']}>{user?.name || user?.email || ''}</span>
										</Link>
										<button
											className={styles['logout-btn']}
											onClick={handleLogout}
											aria-label="Log out"
											title="Log out"
										>
											<svg
												className={styles['logout-icon']}
												width="16"
												height="16"
												viewBox="0 0 16 16"
												fill="none"
												aria-hidden="true"
											>
												<path
													d="M6 2.5H3.5a1 1 0 0 0-1 1v9a1 1 0 0 0 1 1H6M10.5 5l3 3-3 3M13.5 8H6"
													stroke="currentColor"
													strokeWidth="1.3"
													strokeLinecap="round"
													strokeLinejoin="round"
												/>
											</svg>
											<span className={styles['logout-text']}>Log out</span>
										</button>
									</div>
								)}
							</div>
						</nav>

						<main inert={navOpen} className={styles.content}>
							{runningJobs.map((rJob) => {
								const isFirstPass = rJob.phase === 'first_pass';
								const isKeying = rJob.phase === 'keying';
								const isUploading = rJob.phase === 'uploading';
								const pCur = rJob.phase_current ?? 0;
								const pTot = rJob.phase_total ?? 0;
								const isIndeterminate =
									(isFirstPass && pTot === 0) ||
									(isUploading && (pTot === 0 || pCur === 0));
								const barWidth = isFirstPass
									? pTot > 0
										? Math.min(100, (pCur / pTot) * 100)
										: 30
									: isUploading
										? pTot > 0 && pCur > 0
											? Math.min(100, (pCur / pTot) * 100)
											: 30
										: rJob.total_frames > 0
											? Math.min(100, (rJob.current_frame / rJob.total_frames) * 100)
											: 0;
								return (
									<div key={rJob.id} className={styles['activity-bar']}>
										<div className={styles['activity-info']}>
											<span
												className={cx(
													styles['activity-type'],
													isFirstPass && styles['activity-prepass'],
													isUploading && styles['activity-uploading'],
												)}
											>
												{rJob.job_type.replace('_', ' ')}
											</span>
											<span className={styles['activity-clip']}>{rJob.clip_name}</span>
											{isFirstPass ? (
												<span className={cx(styles['activity-pct'], styles['activity-prepass'])}>
													{pTot > 0 ? `First pass · window ${pCur} of ${pTot}` : 'First pass…'}
												</span>
											) : isUploading ? (
												<span className={cx(styles['activity-pct'], styles['activity-uploading'])}>
													{pTot > 0
														? pCur === 0
															? `${formatUploadPassLabel(rJob.upload_pass)} · preparing…`
															: `${formatUploadPassLabel(rJob.upload_pass)} · ${Math.min(100, Math.round((pCur / pTot) * 100))}%`
														: `${formatUploadPassLabel(rJob.upload_pass)}…`}
												</span>
											) : rJob.total_frames > 0 ? (
												<span className={styles['activity-pct']}>
													{isKeying
														? `Keying · ${rJob.current_frame} of ${rJob.total_frames} frames`
														: `${Math.round((rJob.current_frame / rJob.total_frames) * 100)}%`}
												</span>
											) : null}
										</div>
										<div className={styles['activity-track']}>
											<div
												className={cx(
													styles['activity-fill'],
													isFirstPass && styles['activity-fill-prepass'],
													isUploading && styles['activity-fill-uploading'],
													isIndeterminate && styles['activity-fill-indeterminate'],
												)}
												style={{ width: `${barWidth}%` }}
											/>
										</div>
									</div>
								);
							})}
							{children}
						</main>
					</div>
				</div>
			)}
			{authChecked && <GuidedTour />}
			{authChecked && authEnabled && <AddressAlertPopup />}
			<ToastContainer />
			<KeyboardHelp />
		</>
	);
}
