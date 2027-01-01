'use client';

import type { MouseEvent } from 'react';
import Link from 'next/link';
import { Button } from '@/components/ui/button';
import HeroStage from './HeroStage';
import styles from './landing.module.css';

interface LandingHeroProps {
	reducedMotion: boolean;
	onStartKeying: (e: MouseEvent<HTMLAnchorElement>) => void;
	onJoinFarm: (e: MouseEvent<HTMLAnchorElement>) => void;
}

export default function LandingHero({ reducedMotion, onStartKeying, onJoinFarm }: LandingHeroProps) {
	return (
		<header>
			<HeroStage reducedMotion={reducedMotion} />

			<div className={`${styles.wrap} ${styles.headlineGrid}`}>
				<h1>
					Perfect keys.
					<br />
					No GPU needed.
				</h1>
				<div>
					<p>
						Building on the work of the team at{' '}
						<a
							className={styles.inlineLink}
							href="https://www.youtube.com/@CorridorCrew"
							target="_blank"
							rel="noopener"
						>
							Corridor Digital
						</a>
						, we made a way to share GPUs, so you can pull a great key without a powerful graphics
						card or a server farm of your own.
					</p>
					<div className={styles.cta}>
						<Button
							asChild
							className="h-[54px] rounded-[8px] px-7 text-[17px] font-semibold max-[860px]:flex-1 max-[860px]:px-4 max-[360px]:flex-auto"
						>
							<Link href="/signup" onClick={onStartKeying}>
								Start keying
							</Link>
						</Button>
						<Button
							asChild
							variant="outline"
							className="h-[54px] rounded-[8px] border-white/[0.26] px-7 text-[17px] font-semibold text-(--text-primary) hover:border-white/40 hover:bg-white/10 max-[860px]:flex-1 max-[860px]:px-4 max-[360px]:flex-auto"
						>
							<Link href="/signup" onClick={onJoinFarm}>
								Join the farm
							</Link>
						</Button>
					</div>
					<p className={styles.src}>
						Powered by{' '}
						<a href="https://corridorkey.com" target="_blank" rel="noopener">
							CorridorKey
						</a>
						. See the{' '}
						<a
							href="https://github.com/nikopueringer/CorridorKey2.0"
							target="_blank"
							rel="noopener"
						>
							CorridorKey 2.0 code on GitHub
						</a>
						.
					</p>
				</div>
			</div>
		</header>
	);
}
