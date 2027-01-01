import { X } from 'lucide-react';
import { Button } from '@/components/ui/button';

export default function RemoveButton({ label, onClick }: { label: string; onClick: () => void }) {
	return (
		<Button variant="ghost" size="icon" aria-label={label} title={label} onClick={onClick}>
			<X aria-hidden="true" />
		</Button>
	);
}
