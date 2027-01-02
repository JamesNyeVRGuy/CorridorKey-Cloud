import type { Metadata } from 'next';
import Link from 'next/link';
import styles from './page.module.css';

export const metadata: Metadata = {
	title: 'Privacy Policy — CorridorKey',
};

export default function PrivacyPage() {
	return (
		<div className={styles.legal}>
			<Link href="/" className={styles['back-link']}>
				← Back
			</Link>
			<h1>Privacy Policy</h1>
			<p className={styles.updated}>Last updated: January 1, 2027</p>

			<h2>1. What We Collect</h2>
			<p>
				<strong>Account data:</strong> Email address, display name, and hashed
				password (stored in Supabase Auth).
			</p>
			<p>
				<strong>Uploaded footage:</strong> Video files and image sequences you
				upload for processing. Stored on our servers for the duration of your
				retention period.
			</p>
			<p>
				<strong>Usage data:</strong> Job history (what you processed, when, how
				long), GPU credit balance, and basic analytics (page views, feature
				usage).
			</p>
			<p>
				<strong>Node data:</strong> If you run a GPU node — IP address, GPU
				model, processing statistics. Used for job dispatch, reputation
				scoring, and to tell you on the site and by email when a node token is
				used from a new address.
			</p>

			<h2>2. How We Use It</h2>
			<ul>
				<li>
					<strong>Processing:</strong> Your footage is sent to GPU nodes for
					keying. Nodes only see the frames during processing — results are
					uploaded back and local copies are deleted.
				</li>
				<li>
					<strong>Account management:</strong> Email for login, password reset,
					and service notifications.
				</li>
				<li>
					<strong>Platform improvement:</strong> Aggregate usage statistics (not
					individual footage) to improve processing speed and quality.
				</li>
			</ul>

			<h2>3. What We Don't Do</h2>
			<ul>
				<li>
					We <strong>don't sell</strong> your data to third parties
				</li>
				<li>
					We <strong>don't use</strong> your footage for AI training
				</li>
				<li>
					We <strong>don't share</strong> your content with other users (org
					isolation enforced)
				</li>
				<li>We <strong>don't track</strong> you across other websites</li>
			</ul>

			<h2>4. Data Storage</h2>
			<p>
				Account data is stored in a self-hosted Supabase (PostgreSQL) instance.
				Uploaded footage and processed output are stored on the server
				filesystem. All data is hosted in the United States.
			</p>
			<p>
				Processed output, or the whole clip, is automatically deleted after the
				retention period for your account. The deletion date is shown on each
				clip, and you can delete your clips manually at any time.
			</p>

			<h2>5. Data Sharing</h2>
			<p>
				Your footage is temporarily transferred to GPU nodes for processing.
				Nodes are authenticated and org-scoped — a node belonging to Org A
				cannot access Org B's data. After processing, the node deletes its local
				copy.
			</p>
			<p>
				We don't share data with advertising networks, analytics platforms, or
				data brokers.
			</p>

			<h2>6. Your Rights</h2>
			<p>You can:</p>
			<ul>
				<li>
					<strong>Download</strong> all your data (clips, outputs, account info)
				</li>
				<li>
					<strong>Delete</strong> your clips, projects, and account
				</li>
				<li>
					<strong>Export</strong> your processed footage at any time
				</li>
			</ul>
			<p>
				To delete your account, contact us on Discord or email. We'll remove all
				your data within 30 days.
			</p>

			<h2>7. Cookies & Local Storage</h2>
			<p>
				We keep your sign-in in first-party HttpOnly cookies, which scripts on
				the page cannot read. They last up to 30 days without a visit. We use
				browser localStorage for your name, your email address and general UI
				preferences. A first-party functional cookie
				(<code>ck_inspector_state</code>, expiring 7 days after your last
				visit or change) remembers your clip-inspector section layout and last
				selected preset. No third-party tracking cookies are used.
			</p>

			<h2>8. Changes</h2>
			<p>
				We may update this policy. Material changes will be communicated via the
				platform. Continued use after changes constitutes acceptance.
			</p>

			<h2>9. Contact</h2>
			<p>
				Privacy questions? Reach out on{' '}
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