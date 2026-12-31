'use client';

import type { MouseEvent } from 'react';
import Link from 'next/link';
import { Button } from '@/components/ui/button';
import styles from './landing.module.css';

interface LandingNavProps {
	onStartKeying: (e: MouseEvent<HTMLAnchorElement>) => void;
	onSectionLink: (e: MouseEvent<HTMLAnchorElement>, id: string) => void;
}

export default function LandingNav({ onStartKeying, onSectionLink }: LandingNavProps) {
	return (
		<nav className={styles.nav} aria-label="Landing">
			<Link href="/" className={styles.logo}>
				<img src="/Corridor_Digital_Logo.svg" alt="" />
				<span>
					CorridorKey <i className={styles.logoCloud}>Cloud</i>
				</span>
			</Link>
			<a
				href="#how-it-works"
				className={styles.navLink}
				onClick={(e) => onSectionLink(e, 'how-it-works')}
			>
				How it works
			</a>
			<a
				href="#farm"
				className={styles.navLink}
				onClick={(e) => onSectionLink(e, 'farm')}
			>
				GPU farm
			</a>
			<a
				href="https://discord.gg/nzz5ecPwCM"
				target="_blank"
				rel="noopener"
				className={styles.navLink}
			>
				Discord
			</a>
			<div className={styles.navActions}>
				<Button
					asChild
					variant="outline"
					className="h-10 rounded-[7px] border-white/[0.26] px-[18px] text-[15px] font-semibold text-(--text-primary) hover:border-white/40 hover:bg-white/10 max-[860px]:h-11 max-[860px]:px-3.5"
				>
					<Link href="/login">Log in</Link>
				</Button>
				<Button
					asChild
					className={`${styles.navStartKeying} h-10 rounded-[7px] px-[18px] text-[15px] font-semibold max-[860px]:h-11 max-[860px]:px-3.5`}
				>
					<Link href="/signup" onClick={onStartKeying}>
						Start keying
					</Link>
				</Button>
			</div>
		</nav>
	);
}
