'use client';

import type { NodeInfo } from '@/lib/stores/nodes';
import styles from './VramMeter.module.css';

export default function VramMeter({ nodes }: { nodes: NodeInfo[] }) {
	const gpus = nodes.flatMap((node) =>
		node.gpus?.length
			? node.gpus
			: [{ vram_total_gb: node.vram_total_gb, vram_free_gb: node.vram_free_gb, name: node.gpu_name }],
	);
	const total = gpus.reduce(
		(sum, gpu) => sum + (Number.isFinite(gpu.vram_total_gb) ? gpu.vram_total_gb : 0),
		0,
	);
	const free = gpus.reduce(
		(sum, gpu) => sum + (Number.isFinite(gpu.vram_free_gb) ? gpu.vram_free_gb : 0),
		0,
	);
	const info = {
		total,
		allocated: Math.max(0, total - free),
		available: total > 0,
		name: nodes.length === 1 ? nodes[0].gpu_name : '',
	};

	const pct = info && info.total > 0 ? (info.allocated / info.total) * 100 : 0;
	const allocGb = info ? info.allocated.toFixed(1) : '0.0';
	const totalGb = info ? info.total.toFixed(1) : '0.0';

	const fillClasses = [styles['vram-fill']];
	if (pct > 80) fillClasses.push(styles.warn);
	if (pct > 95) fillClasses.push(styles.crit);

	return (
		<div className={styles.vram}>
			<div className={styles['vram-header']}>
				<span className={`${styles['vram-title']} mono`}>VRAM</span>
				{info && info.available ? (
					<span className={`${styles['vram-readout']} mono`}>
						{allocGb}
						<span className={styles.dim}>/{totalGb} GB</span>
					</span>
				) : (
					<span className={`${styles['vram-readout']} mono ${styles.dim}`}>N/A</span>
				)}
			</div>
			<div className={styles['vram-track']}>
				<div className={fillClasses.join(' ')} style={{ width: `${pct}%` }} />
				{/* Tick marks at 25%, 50%, 75% */}
				<div className={styles.tick} style={{ left: '25%' }} />
				<div className={styles.tick} style={{ left: '50%' }} />
				<div className={styles.tick} style={{ left: '75%' }} />
			</div>
			{info?.name ? <span className={`${styles['vram-gpu']} mono`}>{info.name}</span> : null}
		</div>
	);
}