/** Loading skeletons and empty states (WP-8 states polish). */

export function Skeleton({ className = "" }: { className?: string }) {
  return <div className={`animate-pulse rounded bg-slate-800 ${className}`} aria-hidden />;
}

export function JobListSkeleton() {
  return (
    <div className="space-y-3" data-testid="job-list-skeleton">
      {[0, 1, 2].map((i) => (
        <div key={i} className="rounded-xl border border-slate-800 bg-slate-900/60 p-4">
          <div className="flex items-center justify-between gap-4">
            <Skeleton className="h-4 w-2/5" />
            <Skeleton className="h-5 w-16 rounded-full" />
          </div>
          <Skeleton className="mt-3 h-3 w-1/4" />
        </div>
      ))}
    </div>
  );
}

export function PageSkeleton() {
  return (
    <div className="space-y-4" data-testid="page-skeleton">
      <Skeleton className="h-7 w-1/2" />
      <Skeleton className="h-40 w-full rounded-xl" />
      <Skeleton className="h-4 w-1/3" />
    </div>
  );
}

export function EmptyState({
  title,
  hint,
  icon = "📭",
}: {
  title: string;
  hint?: string;
  icon?: string;
}) {
  return (
    <div
      className="flex flex-col items-center gap-2 rounded-xl border border-dashed border-slate-700 bg-slate-900/40 px-6 py-10 text-center"
      data-testid="empty-state"
    >
      <span className="text-3xl" aria-hidden>
        {icon}
      </span>
      <p className="text-sm font-medium text-slate-300">{title}</p>
      {hint && <p className="max-w-md text-xs leading-relaxed text-slate-500">{hint}</p>}
    </div>
  );
}