import { useId, type ComponentProps, type ReactNode } from 'react';
import Link from 'next/link';
import { Switch } from '@/components/ui/switch';
import styles from './page.module.css';

/** Building blocks shared by the app's pages, so headers, cards and rows look the same everywhere. */

export function Page({ children }: { children: ReactNode }) {
	return <div className={styles.page}>{children}</div>;
}

export function PageHeader({
	title,
	badge,
	back,
	actions,
}: {
	title: string;
	badge?: ReactNode;
	back?: { href: string; label: string };
	actions?: ReactNode;
}) {
	return (
		<header className={styles.header}>
			<div className={styles.heading}>
				{back && (
					<Link href={back.href} className={styles.back}>
						← {back.label}
					</Link>
				)}
				<div className={styles.titleRow}>
					<h1 className={styles.title}>{title}</h1>
					{badge}
				</div>
			</div>
			{actions && <div className={styles.actions}>{actions}</div>}
		</header>
	);
}

/** Tabs that are pages of their own. */
export function LinkTabs({ label, tabs, isActive }: { label: string; tabs: { href: string; label: string }[]; isActive: (href: string) => boolean }) {
	return (
		<nav className={styles.tabs} aria-label={label}>
			{tabs.map((t) => (
				<Link
					key={t.href}
					href={t.href}
					className={styles.tab}
					data-active={isActive(t.href) || undefined}
					aria-current={isActive(t.href) ? 'page' : undefined}
				>
					{t.label}
				</Link>
			))}
		</nav>
	);
}

/** Tabs that switch content within one page. */
export function Tabs<T extends string>({
	label,
	tabs,
	value,
	onChange,
}: {
	label: string;
	tabs: { value: T; label: string; count?: number | null }[];
	value: T;
	onChange: (value: T) => void;
}) {
	return (
		<div className={styles.tabs} role="group" aria-label={label}>
			{tabs.map((t) => (
				<button
					key={t.value}
					type="button"
					className={styles.tab}
					data-active={t.value === value || undefined}
					aria-pressed={t.value === value}
					onClick={() => onChange(t.value)}
				>
					{t.label}
					{t.count != null && <span className={styles.count}>{t.count}</span>}
				</button>
			))}
		</div>
	);
}

export function CardGrid({ columns = 2, children }: { columns?: 2 | 3; children: ReactNode }) {
	return (
		<div className={styles.grid} data-columns={columns}>
			{children}
		</div>
	);
}

/** Stacks cards in one column of a CardGrid, next to a taller card. */
export function CardColumn({ children }: { children: ReactNode }) {
	return <div className={styles.column}>{children}</div>;
}

export function Card({
	title,
	hint,
	action,
	wide,
	tone,
	href,
	children,
}: {
	title: string;
	hint?: ReactNode;
	/** Shown at the right of the title. */
	action?: ReactNode;
	/** Spans every column. */
	wide?: boolean;
	tone?: 'danger' | 'warning';
	/** Makes the whole card open this page. */
	href?: string;
	children?: ReactNode;
}) {
	const id = useId();
	return (
		<section className={styles.card} data-wide={wide || undefined} data-tone={tone} data-link={href ? true : undefined} aria-labelledby={id}>
			<div className={styles.cardHeader}>
				<div>
					<h2 id={id} className={styles.cardTitle}>
						{href ? <Link href={href}>{title}</Link> : title}
					</h2>
					{hint && <p className={styles.hint}>{hint}</p>}
				</div>
				{action}
			</div>
			{children}
		</section>
	);
}

export function Meter({ percent }: { percent: number }) {
	return (
		<span className={styles.meter}>
			<span style={{ width: `${Math.min(100, Math.max(0, percent))}%` }} />
		</span>
	);
}

export function Stats({ children }: { children: ReactNode }) {
	return <div className={styles.stats}>{children}</div>;
}

export function Stat({
	label,
	value,
	of,
	detail,
	percent,
	tone,
	href,
}: {
	label: string;
	value: ReactNode;
	/** Smaller text after the value, e.g. "/ 3". */
	of?: ReactNode;
	detail?: ReactNode;
	/** Draws a usage bar. */
	percent?: number;
	tone?: 'good' | 'bad' | 'attention';
	href?: string;
}) {
	const body = (
		<>
			<span className={styles.statLabel}>{label}</span>
			<span className={styles.statValue} data-tone={tone}>
				{value}
				{of && <small> {of}</small>}
			</span>
			{percent !== undefined && <Meter percent={percent} />}
			{detail && <span className={styles.hint}>{detail}</span>}
		</>
	);
	return href ? (
		<Link href={href} className={styles.stat}>
			{body}
		</Link>
	) : (
		<div className={styles.stat}>{body}</div>
	);
}

export function Rows({ children }: { children: ReactNode }) {
	return <ul className={styles.rows}>{children}</ul>;
}

export function Row({ label, hint, children }: { label: ReactNode; hint?: ReactNode; children?: ReactNode }) {
	return (
		<li className={styles.row}>
			<div className={styles.rowText}>
				<span>{label}</span>
				{hint && <span className={styles.hint}>{hint}</span>}
			</div>
			{children !== undefined && <div className={styles.rowEnd}>{children}</div>}
		</li>
	);
}

export function ToggleRow({ label, hint, checked, onChange }: { label: string; hint?: ReactNode; checked: boolean; onChange: (checked: boolean) => void }) {
	const id = useId();
	return (
		<li className={styles.row}>
			<label htmlFor={id} className={styles.rowText}>
				<span>{label}</span>
				{hint && <span id={`${id}-hint`} className={styles.hint}>{hint}</span>}
			</label>
			<Switch id={id} aria-describedby={hint ? `${id}-hint` : undefined} checked={checked} onCheckedChange={onChange} />
		</li>
	);
}

export function Hint({ children }: { children: ReactNode }) {
	return <p className={styles.hint}>{children}</p>;
}

/** An input followed by its buttons on one line. */
export function InlineForm({ onSubmit, children }: { onSubmit: () => void; children: ReactNode }) {
	return (
		<form
			className={styles.form}
			onSubmit={(e) => {
				e.preventDefault();
				onSubmit();
			}}
		>
			{children}
		</form>
	);
}

export function Fields({ children }: { children: ReactNode }) {
	return <div className={styles.fields}>{children}</div>;
}

export function Field({ label, children }: { label: string; children: ReactNode }) {
	return (
		<label className={styles.field}>
			{label}
			{children}
		</label>
	);
}

export function Select({ className, ...props }: ComponentProps<'select'>) {
	return <select className={className ? `${styles.select} ${className}` : styles.select} {...props} />;
}

export function Actions({ children }: { children: ReactNode }) {
	return <div className={styles.actions}>{children}</div>;
}

export function Message({ tone = 'bad', children }: { tone?: 'good' | 'bad'; children: ReactNode }) {
	return (
		<p className={styles.message} data-tone={tone} role={tone === 'bad' ? 'alert' : 'status'}>
			{children}
		</p>
	);
}

type Tone = 'yellow' | 'orange' | 'blue' | 'green' | 'purple' | 'red';

export function Badge({ tone, children }: { tone?: Tone; children: ReactNode }) {
	return (
		<span className={styles.badge} data-tone={tone}>
			{children}
		</span>
	);
}

const TIERS: Record<string, [string, Tone]> = {
	pending: ['Pending', 'yellow'],
	member: ['Member', 'blue'],
	contributor: ['Contributor', 'green'],
	org_admin: ['Org admin', 'purple'],
	platform_admin: ['Platform admin', 'red'],
};
const ROLES: Record<string, [string, Tone]> = {
	owner: ['Owner', 'yellow'],
	admin: ['Admin', 'purple'],
	member: ['Member', 'blue'],
};

export const tierLabel = (tier: string) => TIERS[tier]?.[0] ?? tier;

export function TierBadge({ tier }: { tier: string }) {
	return <Badge tone={TIERS[tier]?.[1]}>{tierLabel(tier)}</Badge>;
}

export function RoleBadge({ role }: { role: string }) {
	return <Badge tone={ROLES[role]?.[1]}>{ROLES[role]?.[0] ?? role}</Badge>;
}

export function OrgTypeBadge({ personal }: { personal: boolean }) {
	return <Badge tone={personal ? 'yellow' : 'blue'}>{personal ? 'Personal' : 'Team'}</Badge>;
}
