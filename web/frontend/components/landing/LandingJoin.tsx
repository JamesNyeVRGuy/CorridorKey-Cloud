'use client';

import type { MouseEvent } from 'react';
import Link from 'next/link';
import { Button } from '@/components/ui/button';
import styles from './landing.module.css';

interface LandingJoinProps {
	onJoinFarm: (e: MouseEvent<HTMLAnchorElement>) => void;
	onStartKeying: (e: MouseEvent<HTMLAnchorElement>) => void;
}

export function LandingFooter() {
	return (
		<footer className={styles.footer}>
			<div className={`${styles.wrap} ${styles.footerLinks}`}>
				<Link href="/terms">Terms</Link>
				<Link href="/privacy">Privacy</Link>
				<Link href="/status">Status</Link>
				<a
					href="https://github.com/JamesNyeVRGuy/CorridorKey-Cloud"
					target="_blank"
					rel="noopener"
				>
					GitHub
				</a>
				<a href="https://discord.gg/nzz5ecPwCM" target="_blank" rel="noopener">
					Discord
				</a>
				<a href="https://buymeacoffee.com/dcrepublic" target="_blank" rel="noopener">
					Support
				</a>
			</div>
		</footer>
	);
}

export default function LandingJoin({ onJoinFarm, onStartKeying }: LandingJoinProps) {
	return (
		<section className={styles.join}>
			<div className={`${styles.wrap} ${styles.joinInner}`}>
				<h2>Join the render farm today</h2>
				<p>
					Give a graphics card something better to do tonight. Install the node, paste your token
					and watch the first job land.
				</p>
				<div className={styles.cta}>
					<Button
						asChild
						className="h-[54px] rounded-[8px] px-7 text-[17px] font-semibold max-[860px]:flex-1 max-[860px]:px-4 max-[360px]:flex-auto"
					>
						<Link href="/signup" onClick={onJoinFarm}>
							Add your GPU
						</Link>
					</Button>
					<Button
						asChild
						variant="outline"
						className="h-[54px] rounded-[8px] border-white/[0.32] px-7 text-[17px] font-semibold text-(--text-primary) hover:border-white/50 hover:bg-white/10 max-[860px]:flex-1 max-[860px]:px-4 max-[360px]:flex-auto"
					>
						<Link href="/signup" onClick={onStartKeying}>
							Start keying
						</Link>
					</Button>
				</div>
				<small>
					NVIDIA RTX 20-series or newer with 4 GB of VRAM, or 6 GB for 4K shots. Windows installer
					or Docker.
				</small>
			</div>
		</section>
	);
}
