import type { Metadata } from 'next';
import Link from 'next/link';
import styles from './not-found.module.css';

export const metadata: Metadata = {
	title: 'Not Found — CorridorKey',
};

export default function NotFound() {
	return (
		<div className={styles.wrap}>
			<span className={`${styles.code} mono`}>404</span>
			<h1 className={styles.title}>Page not found</h1>
			<p className={styles.text}>The page you are looking for does not exist or has moved.</p>
			<Link href="/clips" className={`${styles.link} mono`}>
				BACK TO CLIPS
			</Link>
		</div>
	);
}
