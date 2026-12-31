'use client';

import { useEffect, useState, type MouseEvent } from 'react';
import Link from 'next/link';
import { useRouter } from 'next/navigation';
import { appEntryPath } from '@/lib/entry';
import styles from './page.module.css';

interface FarmStats {
	nodes?: string;
	gpus?: string;
	frames?: string;
}

export default function Home() {
	const router = useRouter();
	// Auth state lives in localStorage, so render only once it has been checked.
	const [ready, setReady] = useState(false);
	const [stats, setStats] = useState<FarmStats>({});

	// Signed-in users never see the landing page.
	useEffect(() => {
		let cancelled = false;
		void appEntryPath().then((path) => {
			if (cancelled) return;
			if (path) router.replace(path);
			else setReady(true);
		});
		return () => {
			cancelled = true;
		};
	}, [router]);

	// Checked again on click: the user may have signed in from another tab.
	async function startKeying(e: MouseEvent<HTMLAnchorElement>) {
		if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
		e.preventDefault();
		router.push((await appEntryPath()) ?? '/signup');
	}

	useEffect(() => {
		// The app shell sets body overflow:hidden; the landing page is a normal
		// scrollable document.
		const prev = document.body.style.overflow;
		document.body.style.overflow = 'auto';
		return () => {
			document.body.style.overflow = prev;
		};
	}, []);

	// Fetch live stats for the farm section
	useEffect(() => {
		if (!ready) return;
		let cancelled = false;
		fetch('/api/status')
			.then((r) => r.json())
			.then((data) => {
				if (cancelled) return;
				const next: FarmStats = {};
				if (data.nodes_online !== undefined) next.nodes = String(data.nodes_online ?? 0);
				if (data.total_gpus !== undefined) next.gpus = String(data.total_gpus ?? 0);
				if (data.frames_processed !== undefined)
					next.frames = Number(data.frames_processed ?? 0).toLocaleString();
				setStats(next);
			})
			.catch(() => {});
		return () => {
			cancelled = true;
		};
	}, [ready]);

	if (!ready) return null;

	return (
		<div className={styles.landing}>
			{/* Nav */}
			<nav className={styles['landing-nav']}>
				<Link href="/" className={styles['nav-logo']}>
					<img
						src="/Corridor_Digital_Logo.svg"
						alt="Corridor Digital"
						className={styles['nav-logo-img']}
					/>
					<span className={`${styles['nav-product']} mono`}>CORRIDORKEY</span>
					<span className={`${styles['beta-badge']} mono`}>BETA</span>
				</Link>
				<div className={styles['nav-actions']}>
					<a
						href="https://discord.gg/nzz5ecPwCM"
						target="_blank"
						rel="noopener"
						className={styles['nav-link']}
					>
						Discord
					</a>
					<Link href="/login" className={styles['nav-login']}>
						Log In
					</Link>
					<Link href="/signup" onClick={startKeying} className={styles['nav-btn']}>
						Get Started
					</Link>
				</div>
			</nav>

			{/* Hero */}
			<section className={styles.hero}>
				<div className={`${styles['hero-badge']} mono`}>OPEN SOURCE + CLOUD</div>
				<h1 className={styles['hero-title']}>
					AI Green Screen Keying
					<br />
					<span className={styles['hero-accent']}>No GPU Required</span>
				</h1>
				<p className={styles['hero-sub']}>
					Upload green screen footage. Get production-ready alpha mattes, clean foreground plates,
					and compositing-ready EXRs — processed on a community-powered GPU farm.
				</p>
				<div className={styles['hero-actions']}>
					<Link href="/signup" onClick={startKeying} className={styles['btn-primary']}>
						Start Keying
					</Link>
					<a
						href="https://github.com/JamesNyeVRGuy/CorridorKey"
						className={styles['btn-outline']}
						target="_blank"
						rel="noopener"
					>
						View on GitHub
					</a>
				</div>
			</section>

			{/* How it works */}
			<section className={styles.section}>
				<h2 className={`${styles['section-label']} mono`}>HOW IT WORKS</h2>
				<div className={styles.steps}>
					<div className={styles.step}>
						<div className={`${styles['step-num']} mono`}>01</div>
						<h3 className={styles['step-title']}>Upload</h3>
						<p className={styles['step-desc']}>
							Drag in your green screen video, image sequence, or single frame. Any resolution, any
							length.
						</p>
					</div>
					<div className={styles['step-arrow']}>→</div>
					<div className={styles.step}>
						<div className={`${styles['step-num']} mono`}>02</div>
						<h3 className={styles['step-title']}>Process</h3>
						<p className={styles['step-desc']}>
							CorridorKey&apos;s neural network generates alpha mattes and clean foreground plates.
							Sharded across multiple GPUs for speed.
						</p>
					</div>
					<div className={styles['step-arrow']}>→</div>
					<div className={styles.step}>
						<div className={`${styles['step-num']} mono`}>03</div>
						<h3 className={styles['step-title']}>Download</h3>
						<p className={styles['step-desc']}>
							Get your keyed EXRs — premultiplied RGBA ready to drop into Nuke, After Effects,
							DaVinci, or Blender.
						</p>
					</div>
				</div>
			</section>

			{/* GPU Farm */}
			<section className={`${styles.section} ${styles['farm-section']}`}>
				<div className={styles['farm-content']}>
					<h2 className={`${styles['section-label']} mono`}>COMMUNITY GPU FARM</h2>
					<h3 className={styles['farm-title']}>
						Contribute a GPU.
						<br />
						Earn processing credits.
					</h3>
					<p className={styles['farm-desc']}>
						CorridorKey Cloud runs on a distributed render farm powered by the community. Connect
						your idle GPU as a node — it processes jobs for other users, and you earn credits to
						process your own footage. One Docker command to set up.
					</p>
					<div className={styles['farm-stats']}>
						<div className={styles['farm-stat']}>
							<span className={`${styles['farm-stat-value']} mono`}>{stats.nodes ?? '—'}</span>
							<span className={styles['farm-stat-label']}>Nodes Online</span>
						</div>
						<div className={styles['farm-stat']}>
							<span className={`${styles['farm-stat-value']} mono`}>{stats.gpus ?? '—'}</span>
							<span className={styles['farm-stat-label']}>Total GPUs</span>
						</div>
						<div className={styles['farm-stat']}>
							<span className={`${styles['farm-stat-value']} mono`}>{stats.frames ?? '—'}</span>
							<span className={styles['farm-stat-label']}>Frames Processed</span>
						</div>
					</div>
				</div>
			</section>

			{/* CTA */}
			<section className={`${styles.section} ${styles['cta-section']}`}>
				<h2 className={styles['cta-title']}>Ready to key?</h2>
				<p className={styles['cta-desc']}>Free to start. No credit card. No GPU needed.</p>
				<Link href="/signup" onClick={startKeying} className={`${styles['btn-primary']} ${styles['btn-lg']}`}>
					Get Started
				</Link>
			</section>

			{/* Footer */}
			<footer className={styles['landing-footer']}>
				<div className={styles['footer-links']}>
					<Link href="/terms">Terms</Link>
					<Link href="/privacy">Privacy</Link>
					<a href="https://github.com/JamesNyeVRGuy/CorridorKey" target="_blank" rel="noopener">
						GitHub
					</a>
					<a href="https://discord.gg/nzz5ecPwCM" target="_blank" rel="noopener">
						Discord
					</a>
					<a href="https://buymeacoffee.com/dcrepublic" target="_blank" rel="noopener">
						Support
					</a>
					<Link href="/status">Status</Link>
				</div>
				<span className={`${styles['footer-copy']} mono`}>CorridorKey — Corridor Digital</span>
			</footer>
		</div>
	);
}
