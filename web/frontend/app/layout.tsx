import type { ReactNode } from 'react';
import type { Metadata, Viewport } from 'next';
import AppShell from '@/components/AppShell';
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
				<AppShell>{children}</AppShell>
			</body>
		</html>
	);
}