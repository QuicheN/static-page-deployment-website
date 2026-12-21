import Link from "next/link";
import { z } from "zod";

import {
  latestStep,
  nextStepFor,
  parseExplanation,
  parsePlan,
  parseReport,
} from "@/api/domain";
import type { RunDetail } from "@/api/hooks";
import { Alert } from "@/components/ui/alert";
import { buttonVariants } from "@/components/ui/button";
import { Card, CardText, CardTitle } from "@/components/ui/card";
import { cn } from "@/lib/utils";

import { CheckReportView } from "./check-report";
import { ExplanationView } from "./explanation";

const prSchema = z.object({ pr_url: z.string().url().optional() });

function NewRunLink({ label = "Start a new run" }: { label?: string }) {
  return (
    <Link href="/" className={cn(buttonVariants({ variant: "outline" }))}>
      {label}
    </Link>
  );
}

export function Result({ run }: { run: RunDetail }) {
  const local = parseReport(run.steps, "local_check");
  const live = parseReport(run.steps, "live_check");

  if (run.status === "DONE") {
    const pr = prSchema.safeParse(latestStep(run.steps, "open_pr")?.output);
    const prUrl = pr.success ? pr.data.pr_url : undefined;
    return (
      <div className="space-y-4">
        <Card className="space-y-3">
          <Alert tone="success" title="Your site is live">
            It passed a final check in a real browser before going public.
          </Alert>
          {run.live_url ? (
            <p className="text-lg">
              <a
                href={run.live_url}
                target="_blank"
                rel="noopener noreferrer"
                className="break-all font-medium underline underline-offset-2"
              >
                {run.live_url}
              </a>
              <span className="sr-only"> (opens in a new tab)</span>
            </p>
          ) : null}
          <CardText>
            {prUrl ? (
              <>
                We also opened a pull request with the changes:{" "}
                <a
                  href={prUrl}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="underline underline-offset-2"
                >
                  {prUrl}
                </a>
              </>
            ) : (
              "Your repository was not changed. Pull requests are not available yet."
            )}
          </CardText>
        </Card>
        {live ? (
          <Card>
            <CheckReportView report={live} title="Final check" />
          </Card>
        ) : null}
        {local ? (
          <Card>
            <CheckReportView report={local} title="Build check" />
          </Card>
        ) : null}
        <NewRunLink label="Deploy another site" />
      </div>
    );
  }

  if (run.status === "CANCELLED") {
    return (
      <Card className="space-y-3">
        <CardTitle>This run was cancelled</CardTitle>
        <CardText>Nothing was changed on your live site.</CardText>
        <NewRunLink />
      </Card>
    );
  }

  if (run.status === "UNSUPPORTED") {
    const reason =
      parsePlan(run.steps)?.unsupported_reason ?? run.error_message;
    return (
      <Card className="space-y-3">
        <CardTitle>We cannot deploy this site yet</CardTitle>
        <Alert tone="info">
          {reason ?? "This kind of project is not supported."}
        </Alert>
        <CardText>
          This tool deploys static sites: plain HTML, or projects that build to
          static files.
        </CardText>
        <NewRunLink />
      </Card>
    );
  }

  // FAILED
  const explanation = parseExplanation(run.steps);
  const failedReport =
    live && !live.passed
      ? { report: live, title: "Final check" }
      : local && !local.passed
        ? { report: local, title: "Build check" }
        : null;
  return (
    <div className="space-y-4">
      <Card className="space-y-3">
        <CardTitle>This run did not finish</CardTitle>
        <Alert tone="error" title="What went wrong">
          {run.error_message ?? "The run failed for an unknown reason."}
        </Alert>
        {explanation ? <ExplanationView explanation={explanation} /> : null}
        <p className="text-sm">
          <strong>What to do next:</strong> {nextStepFor(run.error_code)}
        </p>
        <NewRunLink />
      </Card>
      {failedReport ? (
        <Card>
          <CheckReportView
            report={failedReport.report}
            title={failedReport.title}
          />
        </Card>
      ) : null}
    </div>
  );
}
