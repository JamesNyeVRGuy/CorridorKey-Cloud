import { authFetch } from '@/lib/api';

/** JSON fetch wrapper used by the admin pages. */
// eslint-disable-next-line @typescript-eslint/no-explicit-any
export async function adminFetch(path: string, opts?: RequestInit): Promise<any> {
	const res = await authFetch(path, { ...opts, headers: { 'Content-Type': 'application/json' } });
	if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || res.statusText);
	return res.json();
}
