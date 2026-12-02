import { type ReactNode } from "react";

interface PageHeaderProps {
  title: string;
  subtitle?: string;
  action?: ReactNode;
  className?: string;
}

export function PageHeader({
  title,
  subtitle,
  action,
  className = "",
}: PageHeaderProps) {
  return (
    <div className={`flex flex-wrap items-end justify-between gap-x-6 gap-y-3 mb-7 ${className}`}>
      <div className="min-w-0">
        <h1 className="text-[28px] sm:text-[32px] leading-[1.1] font-semibold text-content-primary">
          {title}
        </h1>
        {subtitle && (
          <p className="text-sm text-content-muted mt-1.5">{subtitle}</p>
        )}
      </div>
      {action && (
        <div className="flex items-center gap-2 shrink-0">{action}</div>
      )}
    </div>
  );
}
