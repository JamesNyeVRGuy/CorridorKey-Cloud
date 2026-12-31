'use client';

import type { MouseEvent } from 'react';
import Link from 'next/link';
import { Button } from '@/components/ui/button';
import styles from './landing.module.css';

interface LandingHeroProps {
	onStartKeying: (e: MouseEvent<HTMLAnchorElement>) => void;
	onJoinFarm: (e: MouseEvent<HTMLAnchorElement>) => void;
}

export default function LandingHero({ onStartKeying, onJoinFarm }: LandingHeroProps) {
	return (
		<header>
			<div className={styles.stage}>
				<span className={styles.srOnly}>
					Split view of a furry character shot on green screen showing the Plate, Matte, Foreground, and Comp passes.
				</span>
				<div className={styles.stageLayers} aria-hidden="true">
					<i className={`${styles.stageLayer} ${styles.sliceGreen}`} />
					<i className={`${styles.stageLayer} ${styles.sliceAlpha}`} />
					<i className={`${styles.stageLayer} ${styles.sliceFg}`} />
					<i className={`${styles.stageLayer} ${styles.sliceComp}`} />
					<b className={`${styles.divider} ${styles.divA}`} />
					<b className={`${styles.divider} ${styles.divM}`} />
					<b className={`${styles.divider} ${styles.divD}`} />
				</div>
				<span className={`${styles.passLabel} ${styles.lblPlate}`}>Plate</span>
				<span className={`${styles.passLabel} ${styles.lblMatte}`}>Matte</span>
				<span className={`${styles.passLabel} ${styles.lblFg}`}>Foreground</span>
				<span className={`${styles.passLabel} ${styles.lblComp}`}>Comp</span>
			</div>

			<div className={`${styles.wrap} ${styles.headlineGrid}`}>
				<h1>
					Every pass.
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
