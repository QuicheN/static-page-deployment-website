"use client";

import { useId, useState } from "react";

import type { BuildFix, CheckReport } from "@/api/domain";
import { useApprove, useArtifactUrl, type RunDetail } from "@/api/hooks";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Card, CardText, CardTitle } from "@/components/ui/card";
import { Hint, Input, Label } from "@/components/ui/field";
import { guideFor, suggestSiteName } from "@/lib/hosts";

import { CheckReportView } from "./check-report";
import { ChangesMade } from "./changes-made";

export function DeployApproval({
  run,
  report,
  fixes,
  stepAttempt,
}: {
  run: RunDetail;
  report: CheckReport | null;
  fixes: BuildFix[];
  stepAttempt: number;
}) {
  const approve = useApprove(run.id);
  const shot = useArtifactUrl(run.id, report?.screenshot_key);
  const [siteName, setSiteName] = useState(
    () => run.site_name ?? suggestSiteName(run.repo_full_name),
  );
  const nameId = useId();
  const host = run.host;
  const guide = host ? guideFor(host) : undefined;
  const name = siteName.trim().toLowerCase();

  function submit(e: React.FormEvent) {
    e.preventDefault();
    if (!host) return;
    approve.mutate({
      gate: "deploy",
      stepAttempt,
      payload: { host, site_name: name },
    });
  }

  return (
    <form onSubmit={submit} className="space-y-4">
      <ChangesMade fixes={fixes} />
      <Card className="space-y-3">
        <CardTitle>This is what we built</CardTitle>
        {shot.data ? (
          // A short-lived signed link to a screenshot of the built site, so next/image adds nothing.
          // eslint-disable-next-line @next/next/no-img-element
          <img
            src={shot.data.url}
            alt="Screenshot of your built site as a visitor would first see it"
            className="w-full rounded-lg border border-border"
          />
        ) : shot.isError ? (
          <Alert tone="warning">
            The screenshot could not be loaded, but the checks below still ran.
          </Alert>
        ) : report?.screenshot_key ? (
          <CardText>Loading the screenshot…</CardText>
        ) : (
          <CardText>No screenshot was taken.</CardText>
        )}
        {report ? (
          <CheckReportView report={report} title="Browser check" />
        ) : null}
      </Card>

      <Card className="space-y-3">
        <CardTitle>Name and address</CardTitle>
        <div>
          <Label htmlFor={nameId}>Site name</Label>
          <Input
            id={nameId}
            value={siteName}
            onChange={(e) => setSiteName(e.target.value)}
            autoComplete="off"
            spellCheck={false}
            aria-describedby={`${nameId}-hint`}
          />
          <Hint id={`${nameId}-hint`}>
            Lowercase letters, numbers and dashes only.
          </Hint>
        </div>
        {guide && name ? (
          <p className="text-sm">
            Your site will be at{" "}
            <strong className="break-all">{guide.address(name)}</strong>
          </p>
        ) : null}
        <Alert tone="warning" title="Going live changes your account">
          If a site with this name already exists on your{" "}
          {guide?.displayName ?? "hosting"} account, its current content will be
          replaced. We upload a private preview first and only switch over after
          it passes a final check; if it does not pass, your live site stays as
          it is.
        </Alert>
      </Card>

      {approve.isError ? (
        <Alert tone="error" title="That approval was not accepted">
          {approve.error.message}
        </Alert>
      ) : null}

      <Button
        type="submit"
        size="lg"
        className="h-10 px-4"
        disabled={approve.isPending || !host || name === ""}
      >
        {approve.isPending ? "Deploying…" : "Deploy"}
      </Button>
    </form>
  );
}
