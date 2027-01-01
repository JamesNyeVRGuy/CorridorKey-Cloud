import styles from './Wordmark.module.css';

/** The product name as a logo. Its size follows the surrounding font size. */
export default function Wordmark({ className }: { className?: string }) {
	return (
		<span className={className ? `${styles.wordmark} ${className}` : styles.wordmark}>
			CorridorKey <span className={styles.cloud}>Cloud</span>
		</span>
	);
}
