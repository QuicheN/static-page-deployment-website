"use client";

import { useState } from "react";

import type { Plan } from "@/api/domain";
import { useApprove, type RunDetail } from "@/api/hooks";
import { Alert } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardText, CardTitle } from "@/components/ui/card";
import { Hint, Input, Label } from "@/components/ui/field";

const FRAMEWORK_NAMES: Record<string, string> = {
  vite: "Vite",
  next: "Next.js",
  astro: "Astro",
  "create-react-app": "Create React App",
  "plain-html": "Plain HTML",
  unknown: "Unknown",
};

export function PlanReview({
  run,
  plan,
  stepAttempt,
}: {
  run: RunDetail;
  plan: Plan;
  stepAttempt: number;
}) {
  const approve = useApprove(run.id);
  // Every offered fix starts ticked; the user can untick any of them.
  const [chosen, setChosen] = useState(
    () => new Set(plan.proposed_fixes.map((f) => f.id)),
  );
  const [env, setEnv] = useState<Record<string, string>>({});

  function toggle(id: string) {
    setChosen((current) => {
      const next = new Set(current);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }

  function submit(e: React.FormEvent) {
    e.preventDefault();
    const values = Object.fromEntries(
      Object.entries(env).filter(
        ([name, value]) =>
          plan.required_public_env_vars.includes(name) && value.trim() !== "",
      ),
    );
    approve.mutate({
      gate: "plan",
      stepAttempt,
      payload: {
        fix_ids: plan.proposed_fixes
          .filter((f) => chosen.has(f.id))
          .map((f) => f.id),
        env: values,
      },
    });
  }

  return (
    <form onSubmit={submit} className="space-y-4">
      <Card className="space-y-3">
        <CardTitle>Here is what we found</CardTitle>
        <dl className="grid grid-cols-[max-content_1fr] gap-x-4 gap-y-1 text-sm">
          <dt className="text-muted-foreground">Kind of site</dt>
          <dd>{FRAMEWORK_NAMES[plan.framework] ?? plan.framework}</dd>
          {plan.build_command ? (
            <>
              <dt className="text-muted-foreground">Build command</dt>
              <dd>
                <code className="font-mono">{plan.build_command}</code>
              </dd>
            </>
          ) : null}
          {plan.output_dir ? (
            <>
              <dt className="text-muted-foreground">Published folder</dt>
              <dd>
                <code className="font-mono">{plan.output_dir}</code>
              </dd>
            </>
          ) : null}
          <dt className="text-muted-foreground">Confidence</dt>
          <dd>
            <Badge
              tone={
                plan.confidence === "high"
                  ? "success"
                  : plan.confidence === "medium"
                    ? "warning"
                    : "error"
              }
            >
              {plan.confidence}
            </Badge>
          </dd>
        </dl>
        {plan.notes.length > 0 ? (
          <ul className="list-disc space-y-1 pl-5 text-sm text-muted-foreground">
            {plan.notes.map((n, i) => (
              <li key={i}>{n}</li>
            ))}
          </ul>
        ) : null}
      </Card>

      <Card className="space-y-3">
        <CardTitle>Changes we suggest</CardTitle>
        {plan.proposed_fixes.length === 0 ? (
          <CardText>
            No changes are needed. We will build the site as it is.
          </CardText>
        ) : (
          <fieldset className="space-y-3">
            <legend className="sr-only">Changes to apply</legend>
            <CardText>
              Untick anything you do not want. Nothing changes in your
              repository; fixes are applied to a temporary copy only.
            </CardText>
            {plan.proposed_fixes.map((fix) => {
              const id = `fix-${fix.id}`;
              return (
                <div
                  key={fix.id}
                  className="rounded-lg border border-border p-3"
                >
                  <div className="flex items-start gap-3">
                    <input
                      id={id}
                      type="checkbox"
                      className="mt-1"
                      checked={chosen.has(fix.id)}
                      onChange={() => toggle(fix.id)}
                    />
                    <div className="min-w-0 space-y-1">
                      <label
                        htmlFor={id}
                        className="block cursor-pointer text-sm font-medium"
                      >
                        {fix.title}
                      </label>
                      <p className="text-sm text-muted-foreground">
                        {fix.description}
                      </p>
                      {fix.patch ? (
                        <details>
                          <summary className="cursor-pointer text-xs text-muted-foreground focus-visible:ring-3 focus-visible:ring-ring/50 focus-visible:outline-none">
                            Show the exact change
                          </summary>
                          <pre className="mt-2 max-h-56 overflow-auto rounded-md bg-muted p-2 font-mono text-xs">
                            {fix.patch}
                          </pre>
                        </details>
                      ) : null}
                    </div>
                  </div>
                </div>
              );
            })}
          </fieldset>
        )}
      </Card>

      {plan.required_public_env_vars.length > 0 ? (
        <Card className="space-y-3">
          <CardTitle>Settings your site needs</CardTitle>
          <Alert tone="warning" title="These values become public">
            They are written into your website&apos;s files, so anyone can read
            them. Never enter a password or a secret key.
          </Alert>
          {plan.required_public_env_vars.map((name) => {
            const id = `env-${name}`;
            return (
              <div key={name}>
                <Label htmlFor={id}>
                  <code className="font-mono">{name}</code>
                </Label>
                <Input
                  id={id}
                  value={env[name] ?? ""}
                  onChange={(e) =>
                    setEnv((cur) => ({ ...cur, [name]: e.target.value }))
                  }
                  autoComplete="off"
                  spellCheck={false}
                />
              </div>
            );
          })}
          <Hint>Leave a value empty if the site works without it.</Hint>
        </Card>
      ) : null}

      {approve.isError ? (
        <Alert tone="error" title="That approval was not accepted">
          {approve.error.message}
        </Alert>
      ) : null}

      <Button
        type="submit"
        size="lg"
        className="h-10 px-4"
        disabled={approve.isPending}
      >
        {approve.isPending ? "Approving…" : "Approve and build"}
      </Button>
    </form>
  );
}
