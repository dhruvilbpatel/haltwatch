import type { ReactNode } from "react";

export function EmptyState({
  title,
  icon,
  children,
}: {
  title: string;
  icon?: ReactNode;
  children?: ReactNode;
}) {
  return (
    <div className="flex flex-col items-center gap-3 rounded-lg border border-dashed px-6 py-12 text-center">
      {icon && <div className="text-muted-foreground [&_svg]:size-8">{icon}</div>}
      <h2 className="text-base font-medium">{title}</h2>
      {children && (
        <div className="max-w-xl space-y-3 text-sm text-muted-foreground">{children}</div>
      )}
    </div>
  );
}
