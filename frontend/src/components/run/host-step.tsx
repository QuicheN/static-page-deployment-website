"use client";

import { useId, useState } from "react";

import {
  useApprove,
  useConnectHost,
  useHosts,
  type Host,
  type RunDetail,
} from "@/api/hooks";
import { Alert } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardText, CardTitle } from "@/components/ui/card";
import { Hint, Input, Label } from "@/components/ui/field";
import { Spinner } from "@/components/ui/spinner";
import { guideFor } from "@/lib/hosts";

function ConnectForm({ host }: { host: Host }) {
  const connect = useConnectHost();
  const [token, setToken] = useState("");
  const tokenId = useId();
  const guide = guideFor(host.name);

  function submit(e: React.FormEvent) {
    e.preventDefault();
    connect.mutate(
      { host: host.name, token: token.trim() },
      { onSuccess: () => setToken("") },
    );
  }

  return (
    <form
      onSubmit={submit}
      className="space-y-3 rounded-lg border border-border p-3"
    >
      <h3 className="text-sm font-medium">
        Connect your {host.display_name} account
      </h3>
      {guide ? (
        <>
          <ol className="list-decimal space-y-1 pl-5 text-sm text-muted-foreground">
            {guide.steps.map((s, i) => (
              <li key={i}>{s}</li>
            ))}
          </ol>
          <p className="text-sm">
            <a
              href={guide.tokenUrl}
              target="_blank"
              rel="noopener noreferrer"
              className="underline underline-offset-2"
            >
              Open {host.display_name} token settings
            </a>
          </p>
          {guide.note ? <Alert tone="warning">{guide.note}</Alert> : null}
        </>
      ) : null}
      <div>
        <Label htmlFor={tokenId}>
          {host.display_name} {guide?.tokenName ?? "access token"}
        </Label>
        <Input
          id={tokenId}
          type="password"
          value={token}
          onChange={(e) => setToken(e.target.value)}
          autoComplete="off"
          spellCheck={false}
          aria-invalid={connect.isError}
          aria-describedby={`${tokenId}-hint`}
        />
        <Hint id={`${tokenId}-hint`}>
          We check it with {host.display_name} right away and store it
          encrypted. We only ever show the last four characters.
        </Hint>
      </div>
      {connect.isError ? (
        <Alert tone="error" title="That token did not work">
          {connect.error.message}
        </Alert>
      ) : null}
      <Button
        type="submit"
        disabled={connect.isPending || token.trim().length < 8}
      >
        {connect.isPending ? "Checking…" : "Check and connect"}
      </Button>
    </form>
  );
}

export function HostStep({
  run,
  stepAttempt,
}: {
  run: RunDetail;
  stepAttempt: number;
}) {
  const hosts = useHosts(run.id);
  const approve = useApprove(run.id);
  const [picked, setPicked] = useState<string | null>(null);

  if (hosts.isPending) return <Spinner label="Loading hosting options" />;
  if (hosts.isError) return <Alert tone="error">{hosts.error.message}</Alert>;

  const chosen = hosts.data.find((h) => h.name === picked) ?? null;
  const ready = chosen !== null && chosen.available && chosen.connected;

  return (
    <div className="space-y-4">
      <Card className="space-y-3">
        <CardTitle>Where should it go?</CardTitle>
        <CardText>
          Your site is built and checked. Choose the hosting account to publish
          it to.
        </CardText>
        <fieldset className="space-y-2">
          <legend className="sr-only">Hosting provider</legend>
          {hosts.data.map((host) => {
            const id = `host-${host.name}`;
            return (
              <label
                key={host.name}
                htmlFor={id}
                className="flex cursor-pointer items-start gap-3 rounded-lg border border-border p-3 has-[:checked]:border-primary has-[:focus-visible]:ring-3 has-[:focus-visible]:ring-ring/50 has-[:disabled]:cursor-not-allowed has-[:disabled]:opacity-60"
              >
                <input
                  id={id}
                  type="radio"
                  name="host"
                  className="mt-1"
                  checked={picked === host.name}
                  disabled={!host.available}
                  onChange={() => setPicked(host.name)}
                  aria-describedby={`${id}-note`}
                />
                <span className="min-w-0">
                  <span className="flex items-center gap-2 text-sm font-medium">
                    {host.display_name}
                    {host.connected ? (
                      <Badge tone="success">
                        Connected
                        {host.token_hint ? ` (…${host.token_hint})` : ""}
                      </Badge>
                    ) : (
                      <Badge>Not connected</Badge>
                    )}
                  </span>
                  <span
                    id={`${id}-note`}
                    className="block text-xs text-muted-foreground"
                  >
                    {host.available
                      ? "Can serve this site."
                      : (host.reason ?? "Cannot serve this site.")}
                  </span>
                </span>
              </label>
            );
          })}
        </fieldset>
      </Card>

      {chosen && chosen.available && !chosen.connected ? (
        <ConnectForm host={chosen} />
      ) : null}

      {approve.isError ? (
        <Alert tone="error" title="That choice was not accepted">
          {approve.error.message}
        </Alert>
      ) : null}

      <Button
        size="lg"
        className="h-10 px-4"
        disabled={!ready || approve.isPending}
        onClick={() =>
          chosen &&
          approve.mutate({
            gate: "host",
            stepAttempt,
            payload: { host: chosen.name },
          })
        }
      >
        {approve.isPending ? "Saving…" : "Continue"}
      </Button>
    </div>
  );
}
