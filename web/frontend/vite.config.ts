import { sveltekit } from '@sveltejs/kit/vite';
import { defineConfig } from 'vite';

const apiTarget = process.env.CK_API_PROXY ?? 'http://localhost:3000';

export default defineConfig({
	plugins: [sveltekit()],
	envPrefix: ['VITE_', 'CKWEB_'],
	server: {
		proxy: {
			'/api': apiTarget,
			'/ws': {
				target: apiTarget.replace(/^http/, 'ws'),
				ws: true
			}
		}
	}
});
