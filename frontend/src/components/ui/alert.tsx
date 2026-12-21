import { AlertCircle, CheckCircle2, Info } from "lucide-react";

import { cn } from "@/lib/utils";

type Tone = "error" | "info" | "success" | "warning";

const styles: Record<Tone, string> = {
  error: "border-destructive/40 bg-destructive/10 text-destructive",
  info: "border-border bg-muted text-foreground",
  success:
    "border-emerald-600/40 bg-emerald-600/10 text-emerald-800 dark:text-emerald-300",
  warning:
    "border-amber-600/40 bg-amber-500/10 text-amber-900 dark:text-amber-200",
};

const icons = {
  error: AlertCircle,
  info: Info,
  success: CheckCircle2,
  warning: AlertCircle,
};

/** Errors are announced to screen readers at once; the rest politely. */
export function Alert({
  tone = "info",
  title,
  children,
  className,
}: {
  tone?: Tone;
  title?: string;
  children?: React.ReactNode;
  className?: string;
}) {
  const Icon = icons[tone];
  return (
    <div
      role={tone === "error" ? "alert" : "status"}
      className={cn(
        "flex gap-3 rounded-lg border p-3 text-sm",
        styles[tone],
        className,
      )}
    >
      <Icon aria-hidden className="mt-0.5 size-4 shrink-0" />
      <div className="min-w-0 space-y-1">
        {title ? <p className="font-medium">{title}</p> : null}
        {children ? <div className="break-words">{children}</div> : null}
      </div>
    </div>
  );
}
