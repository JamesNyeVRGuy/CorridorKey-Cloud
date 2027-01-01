'use client';

import { useEffect, useState } from 'react';
import styles from './auth.module.css';

/** The art column is hidden below this width, so the clip is not downloaded there. */
const WIDE = '(min-width: 961px)';

/** Drifting clouds beside the auth forms. The still stays when motion or data use should be low. */
export default function AuthArt() {
	const [animate, setAnimate] = useState(false);
	const [playing, setPlaying] = useState(false);

	useEffect(() => {
		const { connection } = navigator as Navigator & { connection?: { saveData?: boolean } };
		if (connection?.saveData) return;
		const wide = window.matchMedia(WIDE);
		const calm = window.matchMedia('(prefers-reduced-motion: reduce)');
		const update = () => {
			setAnimate(wide.matches && !calm.matches);
			setPlaying(false);
		};
		update();
		wide.addEventListener('change', update);
		calm.addEventListener('change', update);
		return () => {
			wide.removeEventListener('change', update);
			calm.removeEventListener('change', update);
		};
	}, []);

	return (
		<div className={styles['auth-art']} aria-hidden="true">
			{animate && (
				<video
					src="/landing/clouds.mp4"
					className={styles['auth-video']}
					data-playing={playing || undefined}
					autoPlay
					muted
					loop
					playsInline
					disablePictureInPicture
					onPlaying={() => setPlaying(true)}
				/>
			)}
		</div>
	);
}
