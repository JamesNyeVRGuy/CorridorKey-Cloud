/** Raw fetch wrapper used by the admin pages (token from localStorage, no refresh/retry). */
// eslint-disable-next-line @typescript-eslint/no-explicit-any
export async function adminFetch(path: string, opts?: RequestInit): Promise<any> {
	const token = localStorage.getItem('ck:auth_token');
	const headers: Record<string, string> = { 'Content-Type': 'application/json' };
	if (token) headers['Authorization'] = `Bearer ${token}`;
	const res = await fetch(path, { ...opts, headers });
	if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || res.statusText);
	return res.json();
}
