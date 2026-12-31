import { getStoredUser, getToken, hasSession } from './auth';

/**
 * Where a signed-in visitor belongs, or null when signed out.
 *
 * getToken() renews an expired token and clears the session if the server rejects it. A session
 * that is still stored afterwards counts as signed in, so a network error doesn't sign anyone out.
 */
export async function appEntryPath(): Promise<string | null> {
	if (!hasSession()) return null;
	await getToken();
	if (!hasSession()) return null;
	const user = getStoredUser();
	return user?.tier === 'pending' ? `/pending?email=${encodeURIComponent(user.email)}` : '/clips';
}
