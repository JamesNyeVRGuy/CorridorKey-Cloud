'use client';

import { useEffect } from 'react';
import { useRouter } from 'next/navigation';

/** The profile page moved to Settings. Keeps old links working. */
export default function ProfilePage() {
	const router = useRouter();
	useEffect(() => {
		router.replace('/settings?tab=account');
	}, [router]);
	return null;
}
