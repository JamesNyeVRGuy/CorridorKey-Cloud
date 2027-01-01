import type { Metadata } from 'next';
import Link from 'next/link';
import styles from './page.module.css';

export const metadata: Metadata = {
	title: 'Terms of Service — CorridorKey',
};

export default function TermsPage() {
	return (
		<div className={styles.legal}>
			<Link href="/" className={styles['back-link']}>
				← Back
			</Link>
			<h1>Terms of Service</h1>
			<p className={styles.updated}>Last updated: March 25, 2026</p>

			<h2>1. Acceptance</h2>
			<p>
				By using CorridorKey Cloud ("the Service"), you agree to these terms. If
				you don't agree, don't use the Service.
			</p>

			<h2>2. The Service</h2>
			<p>
				CorridorKey Cloud is a cloud-based green screen keying platform. You
				upload footage, it gets processed using neural networks on distributed
				GPU nodes, and you download the results.
			</p>

			<h2>3. Your Content</h2>
			<p>
				<strong>You own your content.</strong> Uploading footage to CorridorKey
				does not transfer ownership or grant us any rights to your content
				beyond what's needed to process it. We don't use your footage for
				training, marketing, or any purpose other than generating your keyed
				output.
			</p>
			<p>
				Processed output, or the whole clip, is stored temporarily and may be
				automatically deleted after the retention period for your account. The
				deletion date is shown on each clip. Download your results promptly.
			</p>

			<h2>4. Acceptable Use</h2>
			<p>Don't use the Service to:</p>
			<ul>
				<li>Process illegal content</li>
				<li>
					Abuse or overload the system (automated scraping, queue flooding)
				</li>
				<li>
					Attempt to access other users' data or bypass authentication
				</li>
				<li>Reverse engineer the neural network models</li>
			</ul>

			<h2>5. GPU Credits & Nodes</h2>
			<p>
				You can earn processing credits by contributing GPU compute via a node.
				You earn them when your node runs other people's jobs. Your own jobs on
				your own node are free and don't earn credits.
				Credits are non-transferable and have no cash value. We may adjust the
				credit ratio at any time to maintain fair resource sharing.
			</p>
			<p>
				If you run a node, you agree that your GPU may process other users'
				footage. You will not have access to that footage — it's transferred,
				processed, and deleted automatically.
			</p>

			<h2>6. Availability</h2>
			<p>
				The Service is provided as-is. We don't guarantee uptime, processing
				speed, or output quality. This is beta software built by the community.
			</p>

			<h2>7. Liability</h2>
			<p>
				To the maximum extent permitted by law, CorridorKey and its contributors
				are not liable for any damages resulting from your use of the Service,
				including loss of data, lost profits, or production delays.
			</p>

			<h2>8. Changes</h2>
			<p>
				We may update these terms. Continued use after changes constitutes
				acceptance. Material changes will be communicated via the platform.
			</p>

			<h2>9. Contact</h2>
			<p>
				Questions about these terms? Reach out on{' '}
				<a
					href="https://discord.gg/nzz5ecPwCM"
					target="_blank"
					rel="noopener"
				>
					Discord
				</a>
				.
			</p>
		</div>
	);
}