"use client";

import Link from "next/link";
import { useParams } from "next/navigation";

import {
  isTerminal,
  parseBuildFixes,
  parsePlan,
  parseReport,
} from "@/api/domain";
import { ApiError } from "@/api/errors";
import { useCancel, useRun, useRunEvents, type RunDetail } from "@/api/hooks";
import { Alert } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardText } from "@/components/ui/card";
import { Spinner } from "@/components/ui/spinner";
import { statusLabel, statusTone } from "@/lib/status";

import { Activity } from "./activity";
import { DeployApproval } from "./deploy-approval";
import { HostStep } from "./host-step";
import { PlanReview } from "./plan-review";
import { Result } from "./result";
import { Timeline } from "./timeline";

/** Render whatever the run is waiting for. The choice comes from the run's own `awaiting` field;
 * the UI never works out the workflow itself. */
function Panel({ run }: { run: RunDetail }) {
  const awaiting = run.awaiting;

  if (awaiting?.gate === "plan") {
    const plan = parsePlan(run.steps);
    return plan ? (
      <PlanReview
        key={awaiting.step_attempt}
        run={run}
        plan={plan}
        stepAttempt={awaiting.step_attempt}
      />
    ) : (
      <Alert tone="error" title="The plan could not be read">
        Reload the page. If this keeps happening, start a new run.
      </Alert>
    );
  }
  if (awaiting?.gate === "host") {
    return (
      <HostStep
        key={awaiting.step_attempt}
        run={run}
        stepAttempt={awaiting.step_attempt}
      />
    );
  }
  if (awaiting?.gate === "deploy") {
    return (
      <DeployApproval
        key={awaiting.step_attempt}
        run={run}
        report={parseReport(run.steps, "local_check")}
        fixes={parseBuildFixes(run.steps)}
        stepAttempt={awaiting.step_attempt}
      />
    );
  }
  if (isTerminal(run.status)) return <Result run={run} />;

  return (
    <Card className="space-y-2">
      <Spinner label={`${statusLabel(run.status)}…`} />
      <CardText>
        This page updates by itself. You can leave and come back; the run keeps
        going.
      </CardText>
    </Card>
  );
}

export function RunView() {
  const { id } = useParams<{ id: string }>();
  const run = useRun(id);
  const events = useRunEvents(id);
  const cancel = useCancel(id);

  if (run.isPending) return <Spinner label="Loading this run" />;
  if (run.isError) {
    const missing = run.error instanceof ApiError && run.error.status === 404;
    return (
      <div className="space-y-3">
        <Alert
          tone="error"
          title={missing ? "Run not found" : "Could not load this run"}
        >
          {run.error.message}
        </Alert>
        <Link href="/runs" className="text-sm underline underline-offset-2">
          Back to my runs
        </Link>
      </div>
    );
  }

  const data = run.data;
  const active = !isTerminal(data.status);

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <h1 className="truncate text-2xl font-semibold tracking-tight">
            {data.repo_full_name}
          </h1>
          <p className="text-sm text-muted-foreground">
            Branch {data.branch}
            {data.commit_sha ? ` · ${data.commit_sha.slice(0, 7)}` : ""}
          </p>
        </div>
        <div className="flex items-center gap-2">
          <Badge tone={statusTone(data.status)}>
            {statusLabel(data.status)}
          </Badge>
          {active ? (
            <Button
              variant="outline"
              size="sm"
              disabled={cancel.isPending}
              onClick={() => cancel.mutate()}
            >
              {cancel.isPending ? "Cancelling…" : "Cancel run"}
            </Button>
          ) : null}
        </div>
      </div>

      {cancel.isError ? (
        <Alert tone="error">{cancel.error.message}</Alert>
      ) : null}

      <Panel run={data} />

      <Card>
        <Timeline run={data} />
      </Card>
      <Activity events={events} />
    </div>
  );
}
