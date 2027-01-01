import styles from './landing.module.css';

export interface FarmStats {
	nodes?: string;
	gpus?: string;
	frames?: string;
}

const STAT_PLACEHOLDER = '–';

interface LandingFarmProps {
	stats: FarmStats;
}

export default function LandingFarm({ stats }: LandingFarmProps) {
	return (
		<>
			<section className={styles.catch}>
				<div className={`${styles.wrap} ${styles.catchGrid}`}>
					<h2>So what's the catch?</h2>
					<div>
						<p className={styles.catchLead}>There isn't one. It's free to use.</p>
						<p>
							Everyone gets <strong>2 hours of GPU time every month</strong>, free. Want more?
							Connect a graphics card and start earning more usage!
						</p>
					</div>
				</div>
			</section>

			<section className={styles.farm} id="farm">
				<div className={`${styles.wrap} ${styles.farmIntro}`}>
					<h2>Your gaming PC could use a second job.</h2>
					<p>
						Leave it connected and it keys other artists' shots whenever there's work waiting.
					</p>
				</div>
				<div className={`${styles.wrap} ${styles.nums}`}>
					<div className={styles.statItem}>
						<b className={styles.statValue}>{stats.nodes ?? STAT_PLACEHOLDER}</b>
						<span className={styles.statLabel}>nodes online</span>
					</div>
					<div className={styles.statItem}>
						<b className={styles.statValue}>{stats.gpus ?? STAT_PLACEHOLDER}</b>
						<span className={styles.statLabel}>GPUs</span>
					</div>
					<div className={styles.statItem}>
						<b className={styles.statValue}>{stats.frames ?? STAT_PLACEHOLDER}</b>
						<span className={styles.statLabel}>frames keyed</span>
					</div>
				</div>
			</section>
		</>
	);
}
