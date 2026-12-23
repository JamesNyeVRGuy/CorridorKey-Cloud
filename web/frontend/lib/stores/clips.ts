import { create } from 'zustand';
import type { Clip } from '@/lib/api';
import { api } from '@/lib/api';

interface ClipsState {
	clips: Clip[];
	clipsDir: string;
	loading: boolean;
	error: string | null;
}

export const useClips = create<ClipsState>(() => ({
	clips: [],
	clipsDir: '',
	loading: false,
	error: null,
}));

export async function refreshClips() {
	useClips.setState({ loading: true, error: null });
	try {
		const res = await api.clips.list();
		useClips.setState({ clips: res.clips, clipsDir: res.clips_dir });
	} catch (e) {
		useClips.setState({ error: e instanceof Error ? e.message : String(e) });
	} finally {
		useClips.setState({ loading: false });
	}
}