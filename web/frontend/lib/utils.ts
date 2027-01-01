import { clsx, type ClassValue } from "clsx";
import { twMerge } from "tailwind-merge";

/** Merge class names, letting later Tailwind classes override earlier ones. */
export function cn(...inputs: ClassValue[]): string {
  return twMerge(clsx(inputs));
}

/** Clip and job states are stored in capitals ("RAW"); show them as words ("Raw"). */
export function stateLabel(state: string): string {
  return state.charAt(0).toUpperCase() + state.slice(1).toLowerCase();
}
