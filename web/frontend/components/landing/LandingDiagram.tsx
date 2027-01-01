'use client';

import { useEffect, useRef } from 'react';
import styles from './landing.module.css';

interface PacketDef {
	sprite: 'green' | 'keyed';
	bgPos: string;
	dur: string;
	begin: string;
	path: string;
}

const DESKTOP_PACKETS: PacketDef[] = [
	{ sprite: 'green', bgPos: '0.00% 0', dur: '5.4s', begin: '0.0s', path: 'M740 207C820 207 810 60 880 60' },
	{ sprite: 'keyed', bgPos: '6.67% 0', dur: '5.4s', begin: '2.7s', path: 'M880 60C810 60 820 207 740 207' },
	{ sprite: 'green', bgPos: '26.67% 0', dur: '5.4s', begin: '1.1s', path: 'M740 207C820 207 810 158 880 158' },
	{ sprite: 'keyed', bgPos: '33.33% 0', dur: '5.4s', begin: '3.8s', path: 'M880 158C810 158 820 207 740 207' },
	{ sprite: 'green', bgPos: '80.00% 0', dur: '5.4s', begin: '3.3s', path: 'M740 207C820 207 810 354 880 354' },
	{ sprite: 'keyed', bgPos: '86.67% 0', dur: '5.4s', begin: '6.0s', path: 'M880 354C810 354 820 207 740 207' },
	{ sprite: 'green', bgPos: '0.00% 0', dur: '5.4s', begin: '0.0s', path: 'M300 192H440' },
	{ sprite: 'green', bgPos: '33.33% 0', dur: '5.4s', begin: '1.8s', path: 'M300 192H440' },
	{ sprite: 'green', bgPos: '66.67% 0', dur: '5.4s', begin: '3.6s', path: 'M300 192H440' },
	{ sprite: 'keyed', bgPos: '13.33% 0', dur: '5.4s', begin: '0.9s', path: 'M440 224H300' },
	{ sprite: 'keyed', bgPos: '46.67% 0', dur: '5.4s', begin: '2.7s', path: 'M440 224H300' },
	{ sprite: 'keyed', bgPos: '80.00% 0', dur: '5.4s', begin: '4.5s', path: 'M440 224H300' },
];

const MOBILE_PACKETS: PacketDef[] = [
	{ sprite: 'green', bgPos: '13.33% 0', dur: '3.6s', begin: '0s', path: 'M160 236V286' },
	{ sprite: 'keyed', bgPos: '40.00% 0', dur: '3.6s', begin: '1.8s', path: 'M190 286V236' },
	{ sprite: 'green', bgPos: '0.00% 0', dur: '3.6s', begin: '0.0s', path: 'M175 520C175 552 84 548 84 580' },
	{ sprite: 'keyed', bgPos: '20.00% 0', dur: '3.6s', begin: '1.8s', path: 'M84 580C84 548 175 552 175 520' },
	{ sprite: 'green', bgPos: '33.33% 0', dur: '3.6s', begin: '0.9s', path: 'M175 520C175 552 266 548 266 580' },
	{ sprite: 'keyed', bgPos: '53.33% 0', dur: '3.6s', begin: '2.7s', path: 'M266 580C266 548 175 552 175 520' },
];

const FILM_POSITIONS = ['0.00% 0', '6.67% 0', '13.33% 0', '20.00% 0'];

const QUEUE_ITEMS = [
	{ name: 'shot_010', state: 'running', bgPos: '0.0% 0' },
	{ name: 'shot_011', state: 'running', bgPos: '33.3% 0' },
	{ name: 'shot_012', state: 'next up', bgPos: '66.7% 0' },
	{ name: 'interview_b', state: 'waiting', bgPos: '100.0% 0' },
];

const DIAGRAM_DESCRIPTION =
	'Diagram showing green screen shots moving from your browser to the CorridorKey Cloud queue, assigned to available community GPUs, and returning as finished passes. If a GPU goes offline, another takes over.';

function Packet({ sprite, bgPos, dur, begin, path }: PacketDef) {
	const spriteClass = sprite === 'green' ? styles.spriteGreen : styles.spriteKeyed;
	return (
		<g opacity="0">
			<foreignObject x="-24" y="-15" width="48" height="30">
				<div className={`${styles.packet} ${spriteClass}`} style={{ backgroundPosition: bgPos }} />
			</foreignObject>
			<animateMotion
				dur={dur}
				begin={begin}
				repeatCount="indefinite"
				calcMode="spline"
				keyTimes="0;.42;1"
				keyPoints="0;1;1"
				keySplines=".5 0 .4 1;0 0 1 1"
				path={path}
			/>
			<animate
				attributeName="opacity"
				dur={dur}
				begin={begin}
				repeatCount="indefinite"
				keyTimes="0;.03;.36;.42;1"
				values="0;1;1;0;0"
			/>
		</g>
	);
}

function BrowserCard() {
	return (
		<div className={styles.cardBox}>
			<b>Your browser</b>
			<div className={styles.film}>
				{FILM_POSITIONS.map((pos) => (
					<span key={`g-${pos}`} className={styles.spriteGreen} style={{ backgroundPosition: pos }} />
				))}
			</div>
			<small>green screen goes out</small>
			<div className={styles.film}>
				{FILM_POSITIONS.map((pos) => (
					<span key={`c-${pos}`} className={styles.spriteKeyed} style={{ backgroundPosition: pos }} />
				))}
			</div>
			<small>finished passes come back</small>
		</div>
	);
}

function QueueCard() {
	return (
		<div className={styles.cardBox}>
			<b>CorridorKey Cloud</b>
			{QUEUE_ITEMS.map((item) => (
				<div key={item.name} className={styles.queueRow}>
					<span
						className={`${styles.queueThumb} ${styles.spriteGreen}`}
						style={{ backgroundPosition: item.bgPos }}
					/>
					<b>{item.name}</b>
					<em>{item.state}</em>
				</div>
			))}
		</div>
	);
}

function GpuCard({
	name,
	status,
	detail,
	progressClass,
	offline = false,
}: {
	name: string;
	status: string;
	detail?: string;
	progressClass?: string;
	offline?: boolean;
}) {
	return (
		<div className={offline ? `${styles.gpuCard} ${styles.gpuOffline}` : styles.gpuCard}>
			<div className={styles.gpuHeader}>
				<b>{name}</b>
				<em>{status}</em>
			</div>
			<p>{detail ?? ''}</p>
			{!offline && progressClass && (
				<div className={styles.progressTrack} aria-hidden="true">
					<i className={`${styles.progressFill} ${progressClass}`} />
				</div>
			)}
		</div>
	);
}

interface LandingDiagramProps {
	reducedMotion: boolean;
}

export default function LandingDiagram({ reducedMotion }: LandingDiagramProps) {
	const sectionRef = useRef<HTMLElement>(null);

	// Browsers keep animating SVGs that are off screen or hidden, so run only the one being looked at.
	useEffect(() => {
		const observer = new IntersectionObserver((entries) => {
			for (const { target, isIntersecting } of entries) {
				const svg = target as SVGSVGElement;
				svg.toggleAttribute('data-paused', !isIntersecting);
				if (isIntersecting) svg.unpauseAnimations();
				else svg.pauseAnimations();
			}
		});
		sectionRef.current?.querySelectorAll('svg').forEach((svg) => observer.observe(svg));
		return () => observer.disconnect();
	}, []);

	return (
		<section ref={sectionRef} className={styles.how} id="how-it-works">
			<div className={styles.wrap}>
				<div className={styles.howTop}>
					<h2>One queue. Everybody's GPUs.</h2>
					<p>
						There is no data center. CorridorKey Cloud aims to bring together the resources of
						hundreds of VFX artists to build a communal green screen powerhouse.
					</p>
				</div>

				<svg
					className={`${styles.diagram} ${styles.diagramDesktop}`}
					viewBox="0 0 1180 414"
					role="img"
					aria-labelledby="ck-diagram-title-desktop"
				>
					<title id="ck-diagram-title-desktop">{DIAGRAM_DESCRIPTION}</title>
					<g fill="none" stroke="#fff203" strokeWidth="2">
						<path d="M300 207H440" />
						<path d="M740 207C820 207 810 60 880 60" />
						<path d="M740 207C820 207 810 158 880 158" />
						<path d="M740 207C820 207 810 256 880 256" className={styles.deadWire} />
						<path d="M740 207C820 207 810 354 880 354" />
					</g>
					{!reducedMotion && DESKTOP_PACKETS.map((pkt, i) => <Packet key={i} {...pkt} />)}
					<foreignObject x="0" y="72" width="300" height="270">
						<BrowserCard />
					</foreignObject>
					<foreignObject x="440" y="72" width="300" height="270">
						<QueueCard />
					</foreignObject>
					<foreignObject x="880" y="24" width="300" height="72">
						<GpuCard name="bedroom-4070" status="keying" detail="shot_010" progressClass={styles.prog7} />
					</foreignObject>
					<foreignObject x="880" y="122" width="300" height="72">
						<GpuCard name="garage-4090" status="keying" detail="shot_011" progressClass={styles.prog5} />
					</foreignObject>
					<foreignObject x="880" y="220" width="300" height="72">
						<GpuCard name="rack-7900xtx" status="offline" offline />
					</foreignObject>
					<foreignObject x="880" y="318" width="300" height="72">
						<GpuCard
							name="studio-3090"
							status="keying"
							detail="took over from rack-7900xtx"
							progressClass={styles.prog8}
						/>
					</foreignObject>
				</svg>

				<svg
					className={`${styles.diagram} ${styles.diagramMobile}`}
					viewBox="0 0 350 768"
					role="img"
					aria-labelledby="ck-diagram-title-mobile"
				>
					<title id="ck-diagram-title-mobile">{DIAGRAM_DESCRIPTION}</title>
					<g fill="none" stroke="#fff203" strokeWidth="2">
						<path d="M175 236V286" />
						<path d="M175 520C175 552 84 548 84 580" />
						<path d="M175 520C175 552 266 548 266 580" />
					</g>
					{!reducedMotion && MOBILE_PACKETS.map((pkt, i) => <Packet key={i} {...pkt} />)}
					<foreignObject x="0" y="0" width="350" height="236">
						<BrowserCard />
					</foreignObject>
					<foreignObject x="0" y="286" width="350" height="234">
						<QueueCard />
					</foreignObject>
					<foreignObject x="0" y="580" width="168" height="72">
						<GpuCard name="bedroom-4070" status="keying" detail="shot_010" progressClass={styles.prog7} />
					</foreignObject>
					<foreignObject x="182" y="580" width="168" height="72">
						<GpuCard name="garage-4090" status="keying" detail="shot_011" progressClass={styles.prog5} />
					</foreignObject>
					<foreignObject x="0" y="672" width="168" height="72">
						<GpuCard name="rack-7900xtx" status="offline" offline />
					</foreignObject>
					<foreignObject x="182" y="672" width="168" height="72">
						<GpuCard name="studio-3090" status="keying" detail="took over" progressClass={styles.prog8} />
					</foreignObject>
				</svg>

				<div className={styles.steps}>
					<div>
						<h3>Upload</h3>
						<p>Send a video, an image sequence or a single frame from your browser.</p>
					</div>
					<div>
						<h3>Queue</h3>
						<p>Your shot waits its turn. The next free GPU that can handle it picks it up.</p>
					</div>
					<div>
						<h3>Key</h3>
						<p>
							One machine keys the whole shot. If it goes quiet for a minute, another one takes the
							job.
						</p>
					</div>
					<div>
						<h3>Download</h3>
						<p>
							Matte, foreground and premultiplied EXRs come back, with a preview comp to check
							first.
						</p>
					</div>
				</div>
			</div>
		</section>
	);
}
