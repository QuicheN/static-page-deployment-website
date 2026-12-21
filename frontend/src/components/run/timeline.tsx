import { Check, Circle, Loader2, X } from "lucide-react";

import { isTerminal as isTerminalStatus, TIMELINE } from "@/api/domain";
import type { RunDetail } from "@/api/hooks";
import { cn } from "@/lib/utils";

/** The timeline status each worker step belongs to. */
const STEP_STATUS: Record<string, string> = {
  clone: "CLONING",
  analyze: "ANALYZING",
  apply_fixes: "APPLYING_FIXES",
  build: "BUILDING",
  local_check: "LOCAL_CHECK",
  deploy_preview: "DEPLOYING_PREVIEW",
  live_check: "LIVE_CHECK",
  promote: "PROMOTING",
  open_pr: "OPENING_PR",
};

export type Mark = "done" | "current" | "failed" | "pending";

type StepRow = { name: string; status: string };

const isGate = (status: string) => status.startsWith("AWAITING");

/** Work out each line's mark from the run's status and steps alone. The backend owns the
 * workflow; this only reads it. A run that ended while a step was still running shows that step
 * as stopped. */
export function marksFor(run: { status: string; steps: StepRow[] }): Mark[] {
  if (run.status === "DONE") return TIMELINE.map(() => "done");

  // The newest attempt of each step decides its line.
  const byLine = new Map<string, string>();
  for (const step of run.steps) {
    const line = STEP_STATUS[step.name];
    if (line) byLine.set(line, step.status);
  }
  const at = (status: string) => TIMELINE.findIndex((t) => t.status === status);
  const furthest = Math.max(at(run.status), ...[...byLine.keys()].map(at));
  const ended = isTerminalStatus(run.status);

  return TIMELINE.map((item, i): Mark => {
    if (isGate(item.status)) {
      if (item.status === run.status) return "current";
      return i < furthest ? "done" : "pending";
    }
    const stepStatus = byLine.get(item.status);
    if (stepStatus === "failed") return "failed";
    if (stepStatus === "running") return ended ? "failed" : "current";
    if (stepStatus === "succeeded") return "done";
    if (item.status === run.status) return "current";
    return i < furthest ? "done" : "pending";
  });
}

const icon: Record<Mark, React.ReactNode> = {
  done: <Check aria-hidden className="size-4 text-emerald-600" />,
  current: <Loader2 aria-hidden className="size-4 animate-spin text-primary" />,
  failed: <X aria-hidden className="size-4 text-destructive" />,
  pending: <Circle aria-hidden className="size-4 text-muted-foreground/50" />,
};

const words: Record<Mark, string> = {
  done: "done",
  current: "in progress",
  failed: "failed",
  pending: "not started",
};

export function Timeline({ run }: { run: RunDetail }) {
  const marks = marksFor(run);
  return (
    <ol aria-label="Progress" className="space-y-2">
      {TIMELINE.map((item, i) => {
        const mark = marks[i];
        const waiting =
          mark === "current" && item.status.startsWith("AWAITING");
        return (
          <li
            key={item.status}
            className="flex items-center gap-3 text-sm"
            aria-current={mark === "current" ? "step" : undefined}
          >
            {waiting ? (
              <Circle
                aria-hidden
                className="size-4 fill-amber-500 text-amber-500"
              />
            ) : (
              icon[mark]
            )}
            <span
              className={cn(
                mark === "pending" && "text-muted-foreground",
                mark === "current" && "font-medium",
              )}
            >
              {item.label}
            </span>
            <span className="sr-only">
              {waiting ? "waiting for you" : words[mark]}
            </span>
          </li>
        );
      })}
    </ol>
  );
}
