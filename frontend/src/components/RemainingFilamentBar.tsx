interface RemainingFilamentBarProps {
  percent: number | null;
  label?: string;
  lowThreshold?: number;
  compact?: boolean;
  muted?: boolean;
}

export function RemainingFilamentBar({
  percent,
  label = 'Filament remaining',
  lowThreshold = 20,
  compact = false,
  muted = false,
}: RemainingFilamentBarProps) {
  if (percent === null || !Number.isFinite(percent) || percent < 0) return null;

  const value = Math.min(100, percent);
  const fill = muted ? 'bg-slate-400 dark:bg-slate-500' : percent <= lowThreshold ? 'bg-amber-500' : 'bg-blue-400';

  return (
    <div
      className={`overflow-hidden rounded-full bg-black/10 dark:bg-white/15 ${compact ? 'ml-auto mt-1 h-1.5 w-12 min-[640px]:w-16 min-[900px]:w-[84px]' : 'mt-2 h-2'}`}
      role="progressbar"
      aria-label={label}
      aria-valuenow={value}
      aria-valuemin={0}
      aria-valuemax={100}
    >
      <div className={`h-full rounded-full ${fill}`} style={{ width: `${value}%` }} />
    </div>
  );
}
