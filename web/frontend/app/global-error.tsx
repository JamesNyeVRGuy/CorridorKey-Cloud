'use client';

import { useEffect } from 'react';
import { isChunkLoadError, shouldReloadOnce } from '@/lib/chunkRecovery';

export default function GlobalError({
	error,
	reset,
}: {
	error: Error & { digest?: string };
	reset: () => void;
}) {
	const chunkError = isChunkLoadError(error);

	useEffect(() => {
		if (chunkError && shouldReloadOnce()) {
			window.location.reload();
		}
	}, [chunkError]);

	return (
		<html lang="en">
			<body
				style={{
					margin: 0,
					minHeight: '100vh',
					background: '#000000',
					color: '#f0efe8',
					fontFamily: "'Outfit', -apple-system, BlinkMacSystemFont, sans-serif",
					display: 'flex',
					alignItems: 'center',
					justifyContent: 'center',
					padding: '24px',
					boxSizing: 'border-box',
				}}
			>
				<main
					style={{
						maxWidth: '420px',
						width: '100%',
						textAlign: 'center',
						display: 'flex',
						flexDirection: 'column',
						alignItems: 'center',
						gap: '14px',
					}}
				>
					<h1 style={{ margin: 0, fontSize: '20px', fontWeight: 600 }}>
						{chunkError ? 'App update available' : 'Something went wrong'}
					</h1>
					<p style={{ margin: 0, fontSize: '14px', lineHeight: 1.5, color: '#b5b4aa' }}>
						{chunkError
							? 'A newer version of CorridorKey was deployed. Reload the page to continue.'
							: 'An unexpected error interrupted this page. Reloading usually resolves it.'}
					</p>
					<div style={{ display: 'flex', gap: '10px', marginTop: '8px' }}>
						<button
							type="button"
							onClick={() => window.location.reload()}
							style={{
								fontFamily: "'JetBrains Mono', 'SF Mono', monospace",
								fontSize: '12px',
								letterSpacing: '0.08em',
								color: '#000000',
								background: '#fff203',
								border: '1px solid #fff203',
								borderRadius: '5px',
								padding: '8px 16px',
								cursor: 'pointer',
							}}
						>
							RELOAD
						</button>
						<button
							type="button"
							onClick={() => reset()}
							style={{
								fontFamily: "'JetBrains Mono', 'SF Mono', monospace",
								fontSize: '12px',
								letterSpacing: '0.08em',
								color: '#f0efe8',
								background: 'transparent',
								border: '1px solid #7a796f',
								borderRadius: '5px',
								padding: '8px 16px',
								cursor: 'pointer',
							}}
						>
							TRY AGAIN
						</button>
					</div>
				</main>
			</body>
		</html>
	);
}
