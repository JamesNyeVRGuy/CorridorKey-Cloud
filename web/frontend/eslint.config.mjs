// ESLint flat config for Next.js 16 (App Router + TypeScript).
// eslint-config-next 16 ships native flat configs, so they are imported
// directly (FlatCompat is not needed and breaks on circular plugin refs).
import coreWebVitals from 'eslint-config-next/core-web-vitals';
import typescript from 'eslint-config-next/typescript';

const config = [
	// Ignore build output, static assets, and the legacy SvelteKit sources
	// (removed once the Next.js migration is verified).
	{
		ignores: [
			'.next/**',
			'build/**',
			'src/**',
			'static/**',
			'public/**',
		],
	},
	...coreWebVitals,
	...typescript,
];

export default config;