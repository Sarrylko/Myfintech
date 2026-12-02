import { type HTMLAttributes } from "react";

type BadgeVariant =
  | "success"
  | "warning"
  | "error"
  | "info"
  | "neutral"
  | "purple";

interface BadgeProps extends HTMLAttributes<HTMLSpanElement> {
  variant?: BadgeVariant;
}

// Chips are the only fully-round shape in the system.
const variantClasses: Record<BadgeVariant, string> = {
  success: "bg-green-50 text-green-700 dark:bg-green-900/30 dark:text-green-300",
  warning: "bg-amber-50 text-amber-800 dark:bg-amber-900/30 dark:text-amber-300",
  error:   "bg-red-50 text-red-700 dark:bg-red-900/30 dark:text-red-300",
  info:    "bg-blue-50 text-blue-700 dark:bg-blue-900/30 dark:text-blue-300",
  neutral: "bg-muted text-content-secondary",
  purple:  "bg-violet-50 text-violet-700 dark:bg-violet-900/30 dark:text-violet-300",
};

export function Badge({
  variant = "neutral",
  children,
  className = "",
  ...props
}: BadgeProps) {
  return (
    <span
      className={`
        inline-flex items-center gap-1
        px-2 py-0.5
        text-xs font-medium rounded-full
        ${variantClasses[variant]}
        ${className}
      `}
      {...props}
    >
      {children}
    </span>
  );
}
