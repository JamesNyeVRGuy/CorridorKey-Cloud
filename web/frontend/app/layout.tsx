import type { ReactNode } from 'react';
import type { Metadata, Viewport } from 'next';
import AppShell from '@/components/AppShell';
import ChunkLoadRecovery from '@/components/ChunkLoadRecovery';
import './globals.css';
import './tailwind.css';

export const metadata: Metadata = {
	// The original app used relative og:image URLs ("/og-image.png"), which
	// social crawlers resolve against the site root. metadataBase makes
	// Next.js emit the same absolute URLs in production.
	metadataBase: new URL('https://corridorkey.cloud'),
	title: 'CorridorKey Cloud — AI Green Screen Keying',
	description:
		'Neural green screen keyer for professional VFX pipelines. AI-powered alpha extraction, foreground recovery, and compositing-ready EXR output.',
	openGraph: {
		title: 'CorridorKey',
		description:
			'Neural green screen keyer for professional VFX pipelines. AI-powered alpha extraction, foreground recovery, and compositing-ready EXR output.',
		type: 'website',
		images: '/og-image.png',
	},
	twitter: {
		card: 'summary_large_image',
		title: 'CorridorKey',
		description: 'Neural green screen keyer for professional VFX pipelines.',
		images: '/og-image.png',
	},
	icons: {
		icon: [{ type: 'image/svg+xml', url: '/favicon.svg' }],
	},
};

export const viewport: Viewport = {
	themeColor: '#000000',
	width: 'device-width',
	initialScale: 1,
};

export default function RootLayout({ children }: { children: ReactNode }) {
	return (
		<html lang="en">
			<head>
				{/* Next emits its own script tags above this one, so a missing file can fail before the
				    error listener exists. The check after load covers that: if the app never started,
				    it asks the server whether any of those files are gone. */}
				<script
					dangerouslySetInnerHTML={{
						__html:
							"(function(){var K='ck:chunk_reload_at',C=60000,P='/_next/static/';function own(u){try{return new URL(u,location.href).pathname.indexOf(P)===0;}catch(_){return false;}}function reload(){try{var s=window.sessionStorage;if(!s)return;var raw=s.getItem(K);if(raw!==null&&raw!==''){var last=Number(raw);if(isFinite(last)&&Date.now()-last<C)return;}s.setItem(K,String(Date.now()));}catch(_){return;}location.reload();}window.addEventListener('error',function(e){if(window.__ckChunkRecoveryMounted)return;var t=e&&e.target;if(!t||!t.tagName)return;var tag=t.tagName;if(tag==='LINK'){if(String(t.rel||'').trim().toLowerCase()!=='stylesheet')return;}else if(tag!=='SCRIPT'){return;}var u=tag==='SCRIPT'?t.src:t.href;if(u&&own(u))reload();},true);window.addEventListener('load',function(){setTimeout(function(){if(window.__ckChunkRecoveryMounted)return;var list=document.querySelectorAll('script[src]');for(var i=0;i<list.length;i++){if(own(list[i].src))fetch(list[i].src,{method:'HEAD',cache:'no-store'}).then(function(r){if(r.status===404&&!window.__ckChunkRecoveryMounted)reload();}).catch(function(){});}},3000);});})();",
					}}
				></script>
				<link rel="preconnect" href="https://fonts.googleapis.com" />
				<link rel="preconnect" href="https://fonts.gstatic.com" crossOrigin="anonymous" />
				{/* eslint-disable-next-line @next/next/no-page-custom-font -- Google Fonts via <link> is intentional; next/font would add a build-time network dependency */}
				<link
					href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:ital,wght@0,400;0,500;0,600;0,700;1,400&family=Outfit:wght@300;400;500;600;700;800&display=swap"
					rel="stylesheet"
				/>
				<script
					defer
					data-domain="corridorkey.cloud"
					src="https://plausible.sccs.swarthmore.edu/js/script.file-downloads.hash.js"
				></script>
				<script
					dangerouslySetInnerHTML={{
						__html: 'window.plausible = window.plausible || function () { (window.plausible.q = window.plausible.q || []).push(arguments); };',
					}}
				></script>
				<script
					src="https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit"
					async
					defer
				></script>
			</head>
			<body>
				<ChunkLoadRecovery />
				<AppShell>{children}</AppShell>
			</body>
		</html>
	);
}