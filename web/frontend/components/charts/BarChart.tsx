'use client';

import { useState, type KeyboardEvent, type PointerEvent } from 'react';
import { axisTicks, labelIndexes } from '@/lib/chartScale';
import styles from './BarChart.module.css';

export interface Series<K extends string> {
	key: K;
	label: string;
	/** Needs to hold up against the other series and the card. Check with a palette validator. */
	color: string;
}

interface Props<K extends string, D extends Record<K, number>> {
	/** What the chart shows, for screen readers. */
	label: string;
	data: D[];
	series: Series<K>[];
	/** Series on top of each other (parts of one total) instead of side by side. */
	stacked?: boolean;
	/** Short name of a column, for the axis. */
	tick: (d: D) => string;
	/** Full name of a column, for the tooltip and table. */
	name: (d: D) => string;
	format: (value: number) => string;
	/** The values are counts, so the axis only shows whole numbers. */
	whole?: boolean;
	/** Extra tooltip lines. */
	details?: (d: D) => [string, string][];
}

/** Columns over time, with a tooltip (pointer and arrow keys) and the same numbers as a table. */
export function BarChart<K extends string, D extends Record<K, number>>({
	label,
	data,
	series,
	stacked = false,
	tick,
	name,
	format,
	whole = false,
	details,
}: Props<K, D>) {
	const [active, setActive] = useState<number | null>(null);
	const total = (d: D) => series.reduce((sum, s) => sum + d[s.key], 0);
	const peak = Math.max(0, ...data.map((d) => (stacked ? total(d) : Math.max(...series.map((s) => d[s.key])))));
	const ticks = axisTicks(peak, whole);
	const top = ticks[ticks.length - 1];
	const wide = labelIndexes(data.length, 10);
	const narrow = labelIndexes(data.length, 4);
	const current = active === null ? undefined : data[active];

	function onPointer(e: PointerEvent<HTMLDivElement>) {
		const box = e.currentTarget.getBoundingClientRect();
		const index = Math.floor(((e.clientX - box.left) / box.width) * data.length);
		setActive(Math.min(data.length - 1, Math.max(0, index)));
	}

	function onKey(e: KeyboardEvent) {
		const last = data.length - 1;
		const from = active ?? last;
		const next = { ArrowLeft: from - 1, ArrowRight: from + 1, Home: 0, End: last }[e.key];
		if (next === undefined) return;
		e.preventDefault();
		setActive(Math.min(last, Math.max(0, next)));
	}

	return (
		<div className={styles.chart}>
			{series.length > 1 && (
				<ul className={styles.legend}>
					{series.map((s) => (
						<li key={s.key}>
							<span style={{ background: s.color }} aria-hidden />
							{s.label}
						</li>
					))}
				</ul>
			)}
			<div className={styles.frame}>
				<div className={styles.axis} aria-hidden>
					{ticks.map((t) => (
						<span key={t} style={{ bottom: `${(t / top) * 100}%` }}>
							{format(t)}
						</span>
					))}
				</div>
				<div
					className={styles.plot}
					role="group"
					tabIndex={0}
					aria-label={`${label}. Use the arrow keys to read each column, or open the table below.`}
					onPointerMove={onPointer}
					onPointerDown={onPointer}
					onPointerLeave={() => setActive(null)}
					onKeyDown={onKey}
					onFocus={() => setActive((a) => a ?? data.length - 1)}
					onBlur={() => setActive(null)}
				>
					{ticks.map((t) => (
						<i key={t} className={styles.line} style={{ bottom: `${(t / top) * 100}%` }} />
					))}
					{data.map((d, i) => (
						<div key={i} className={styles.slot} data-active={i === active || undefined} data-stacked={stacked || undefined}>
							{series.map((s) =>
								d[s.key] > 0 ? (
									<span key={s.key} style={{ height: `${(d[s.key] / top) * 100}%`, background: s.color }} />
								) : stacked ? null : (
									<span key={s.key} />
								),
							)}
						</div>
					))}
					{current && active !== null && (
						<div
							className={styles.tooltip}
							role="status"
							style={
								active < data.length / 2
									? { left: `${((active + 1) / data.length) * 100}%` }
									: { right: `${(1 - active / data.length) * 100}%` }
							}
						>
							<p>{name(current)}</p>
							{series.map((s) => (
								<div key={s.key}>
									<i style={{ background: s.color }} aria-hidden />
									<strong>{format(current[s.key])}</strong>
									<span>{s.label}</span>
								</div>
							))}
							{details?.(current).map(([text, value]) => (
								<div key={text}>
									<i aria-hidden />
									<strong>{value}</strong>
									<span>{text}</span>
								</div>
							))}
						</div>
					)}
				</div>
				<div className={styles.ticks} aria-hidden>
					{data.map((d, i) => (
						<span key={i} data-wide={wide.has(i) || undefined} data-narrow={narrow.has(i) || undefined}>
							{(wide.has(i) || narrow.has(i)) && <b>{tick(d)}</b>}
						</span>
					))}
				</div>
			</div>
			<details className={styles.table}>
				<summary>Show as table</summary>
				<div tabIndex={0} role="region" aria-label={`${label}, table`}>
					<table>
						<thead>
							<tr>
								<th scope="col">Date</th>
								{series.map((s) => (
									<th scope="col" key={s.key}>
										{s.label}
									</th>
								))}
							</tr>
						</thead>
						<tbody>
							{[...data].reverse().map((d, i) => (
								<tr key={i}>
									<th scope="row">{name(d)}</th>
									{series.map((s) => (
										<td key={s.key}>{format(d[s.key])}</td>
									))}
								</tr>
							))}
						</tbody>
					</table>
				</div>
			</details>
		</div>
	);
}
