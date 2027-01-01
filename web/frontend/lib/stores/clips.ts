import { create } from 'zustand';
import type { Clip } from '@/lib/api';
import { api } from '@/lib/api';
import type { RetentionPolicy } from '@/lib/retention';

interface ClipsState {
	clips: Clip[];
	clipsDir: string;
	retentionPolicy: RetentionPolicy | null;
	loading: boolean;
	error: string | null;
}

export const useClips = create<ClipsState>(() => ({
	clips: [],
	clipsDir: '',
	retentionPolicy: null,
	loading: false,
	error: null,
}));

export async function refreshClips() {
	useClips.setState({ loading: true, error: null });
	try {
		const res = await api.clips.list();
		useClips.setState({
			clips: res.clips,
			clipsDir: res.clips_dir,
			retentionPolicy: res.retention_policy ?? null,
		});
	} catch (e) {
		useClips.setState({ error: e instanceof Error ? e.message : String(e) });
	} finally {
		useClips.setState({ loading: false });
	}
}