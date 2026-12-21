import { create } from 'zustand';
import type { VRAMInfo } from '@/lib/api';
import { api } from '@/lib/api';

interface SystemState {
	device: string;
	vram: VRAMInfo | null;
	wsConnected: boolean;
}

export const useSystem = create<SystemState>(() => ({
	device: 'detecting...',
	vram: null,
	wsConnected: false,
}));

export async function refreshDevice() {
	try {
		const res = await api.system.device();
		useSystem.setState({ device: res.device });
	} catch {
		useSystem.setState({ device: 'unknown' });
	}
}

export async function refreshVRAM() {
	try {
		const res = await api.system.vram();
		if (res.available) {
			useSystem.setState({ vram: res });
		}
	} catch {
		// ignore
	}
}