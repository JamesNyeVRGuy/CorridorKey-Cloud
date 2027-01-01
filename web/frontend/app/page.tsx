'use client';

import { useEffect, useState, useSyncExternalStore, type MouseEvent } from 'react';
import { useRouter } from 'next/navigation';
import LandingNav from '@/components/landing/LandingNav';
import LandingHero from '@/components/landing/LandingHero';
import LandingDiagram from '@/components/landing/LandingDiagram';
import LandingFarm, { type FarmStats } from '@/components/landing/LandingFarm';
import LandingJoin, { LandingFooter } from '@/components/landing/LandingJoin';
import styles from '@/components/landing/landing.module.css';
import { appEntryPath, clearAfterAuthPath, setAfterAuthPath } from '@/lib/entry';

const REDUCED_MOTION_QUERY = '(prefers-reduced-motion: reduce)';

function subscribeReducedMotion(callback: () => void): () => void {
	const mq = window.matchMedia(REDUCED_MOTION_QUERY);
	mq.addEventListener('change', callback);
	return () => mq.removeEventListener('change', callback);
}

function getReducedMotionSnapshot(): boolean {
	return window.matchMedia(REDUCED_MOTION_QUERY).matches;
}

function formatStatCount(value: unknown): string | undefined {
	if (value === undefined || value === null || value === '') return undefined;
	const num = Number(value);
	if (!Number.isFinite(num)) return undefined;
	return num.toLocaleString();
}

export default function Home() {
	const router = useRouter();
	// Auth state lives in localStorage, so render only once it has been checked.
	const [ready, setReady] = useState(false);
	const [stats, setStats] = useState<FarmStats>({});
	const reducedMotion = useSyncExternalStore(
		subscribeReducedMotion,
		getReducedMotionSnapshot,
		() => false,
	);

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
		clearAfterAuthPath();
		if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
		e.preventDefault();
		router.push((await appEntryPath()) ?? '/signup');
	}

	async function joinFarm(e: MouseEvent<HTMLAnchorElement>) {
		if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) {
			setAfterAuthPath('/nodes/setup');
			return;
		}
		e.preventDefault();
		const entry = await appEntryPath();
		if (entry === '/clips') {
			clearAfterAuthPath();
			router.push('/nodes/setup');
			return;
		}
		setAfterAuthPath('/nodes/setup');
		router.push(entry ?? '/signup');
	}

	function scrollToSection(e: MouseEvent<HTMLAnchorElement>, id: string) {
		if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
		const target = document.getElementById(id);
		if (!target) return;
		e.preventDefault();
		target.scrollIntoView({ behavior: reducedMotion ? 'auto' : 'smooth' });
		window.history.replaceState(null, '', `#${id}`);
	}

	useEffect(() => {
		// The app shell locks html/body to height:100% and overflow:hidden;
		// the landing page is a normal scrollable document so section anchors work.
		const html = document.documentElement;
		const body = document.body;
		const prevHtmlOverflow = html.style.overflow;
		const prevHtmlHeight = html.style.height;
		const prevBodyOverflow = body.style.overflow;
		const prevBodyHeight = body.style.height;
		html.style.overflow = 'auto';
		html.style.height = 'auto';
		body.style.overflow = 'auto';
		body.style.height = 'auto';
		return () => {
			html.style.overflow = prevHtmlOverflow;
			html.style.height = prevHtmlHeight;
			body.style.overflow = prevBodyOverflow;
			body.style.height = prevBodyHeight;
		};
	}, []);

	// Honor initial #how-it-works / #farm hash links once the page renders.
	useEffect(() => {
		if (!ready || !window.location.hash) return;
		const id = window.location.hash.slice(1);
		if (id !== 'how-it-works' && id !== 'farm') return;
		document.getElementById(id)?.scrollIntoView({ behavior: 'auto' });
	}, [ready]);

	// Fetch live stats for the farm section.
	useEffect(() => {
		if (!ready) return;
		let cancelled = false;
		fetch('/api/status')
			.then((r) => (r.ok ? r.json() : null))
			.then((data) => {
				if (cancelled || !data || typeof data !== 'object') return;
				const next: FarmStats = {};
				const nodes = formatStatCount(data.nodes_online);
				const gpus = formatStatCount(data.total_gpus);
				const frames = formatStatCount(data.frames_processed);
				if (nodes !== undefined) next.nodes = nodes;
				if (gpus !== undefined) next.gpus = gpus;
				if (frames !== undefined) next.frames = frames;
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
			<LandingNav onStartKeying={startKeying} onSectionLink={scrollToSection} />
			<main>
				<LandingHero
					reducedMotion={reducedMotion}
					onStartKeying={startKeying}
					onJoinFarm={joinFarm}
				/>
				<LandingDiagram reducedMotion={reducedMotion} />
				<LandingFarm stats={stats} />
				<LandingJoin onJoinFarm={joinFarm} onStartKeying={startKeying} />
			</main>
			<LandingFooter />
		</div>
	);
}
