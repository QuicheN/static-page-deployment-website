"use client";

import Link from "next/link";

import { useRuns } from "@/api/hooks";
import { Alert } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { buttonVariants } from "@/components/ui/button";
import { Card, CardText } from "@/components/ui/card";
import { Spinner } from "@/components/ui/spinner";
import { formatTime, statusLabel, statusTone } from "@/lib/status";
import { cn } from "@/lib/utils";

export function RunsList() {
  const runs = useRuns();

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between gap-4">
        <h1 className="text-2xl font-semibold tracking-tight">My runs</h1>
        <Link href="/" className={cn(buttonVariants({ variant: "outline" }))}>
          New deployment
        </Link>
      </div>

      {runs.isPending ? <Spinner label="Loading your runs" /> : null}
      {runs.isError ? <Alert tone="error">{runs.error.message}</Alert> : null}
      {runs.data && runs.data.length === 0 ? (
        <Card>
          <CardText>You have not deployed anything yet.</CardText>
        </Card>
      ) : null}

      {runs.data && runs.data.length > 0 ? (
        <ul className="space-y-2">
          {runs.data.map((run) => (
            <li key={run.id}>
              <Link
                href={`/runs/${run.id}`}
                className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-border bg-card p-4 hover:bg-muted focus-visible:ring-3 focus-visible:ring-ring/50 focus-visible:outline-none"
              >
                <span className="min-w-0">
                  <span className="block truncate font-medium">
                    {run.repo_full_name}
                  </span>
                  <span className="block text-xs text-muted-foreground">
                    {run.branch} · {formatTime(run.created_at)}
                  </span>
                </span>
                <Badge tone={statusTone(run.status)}>
                  {statusLabel(run.status)}
                </Badge>
              </Link>
            </li>
          ))}
        </ul>
      ) : null}
    </div>
  );
}
