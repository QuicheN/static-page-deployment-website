"use client";

import { useRouter } from "next/navigation";
import { useId, useMemo, useState } from "react";

import { useBranches, useCreateRun, useRepos, type Repo } from "@/api/hooks";
import { Alert } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardText, CardTitle } from "@/components/ui/card";
import { Hint, Input, Label, Select } from "@/components/ui/field";
import { Spinner } from "@/components/ui/spinner";

export function RepoPicker() {
  const router = useRouter();
  const repos = useRepos();
  const create = useCreateRun();
  const [filter, setFilter] = useState("");
  const [chosen, setChosen] = useState<Repo | null>(null);
  const [branch, setBranch] = useState<string | null>(null);
  const filterId = useId();
  const branchId = useId();

  const [owner, name] = chosen ? chosen.full_name.split("/") : [null, null];
  const branches = useBranches(owner, name);
  const selectedBranch = branch ?? chosen?.default_branch ?? "";

  const visible = useMemo(() => {
    const needle = filter.trim().toLowerCase();
    const all = repos.data ?? [];
    return needle
      ? all.filter((r) => r.full_name.toLowerCase().includes(needle))
      : all;
  }, [repos.data, filter]);

  function start() {
    if (!chosen || !selectedBranch) return;
    create.mutate(
      { repo_full_name: chosen.full_name, branch: selectedBranch },
      { onSuccess: (run) => router.push(`/runs/${run.id}`) },
    );
  }

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-2xl font-semibold tracking-tight">
          New deployment
        </h1>
        <CardText className="mt-1">
          Choose the repository and branch you want to put online.
        </CardText>
      </div>

      <Card className="space-y-3">
        <CardTitle>1. Repository</CardTitle>
        <div>
          <Label htmlFor={filterId}>Search your repositories</Label>
          <Input
            id={filterId}
            value={filter}
            onChange={(e) => setFilter(e.target.value)}
            placeholder="owner/name"
            autoComplete="off"
          />
        </div>

        {repos.isPending ? <Spinner label="Loading your repositories" /> : null}
        {repos.isError ? (
          <Alert tone="error">{repos.error.message}</Alert>
        ) : null}
        {repos.data && repos.data.length === 0 ? (
          <Alert tone="info">
            No repositories found. Only public repositories show up for now.
          </Alert>
        ) : null}

        {repos.data && repos.data.length > 0 ? (
          <fieldset>
            <legend className="sr-only">Repositories</legend>
            <ul className="max-h-72 divide-y divide-border overflow-y-auto rounded-lg border border-border">
              {visible.map((repo) => {
                const id = `repo-${repo.full_name}`;
                return (
                  <li key={repo.full_name}>
                    <label
                      htmlFor={id}
                      className="flex cursor-pointer items-start gap-3 p-3 has-[:checked]:bg-muted has-[:focus-visible]:ring-3 has-[:focus-visible]:ring-ring/50 has-[:disabled]:cursor-not-allowed has-[:disabled]:opacity-60"
                    >
                      <input
                        id={id}
                        type="radio"
                        name="repo"
                        className="mt-1"
                        checked={chosen?.full_name === repo.full_name}
                        disabled={repo.private}
                        onChange={() => {
                          setChosen(repo);
                          setBranch(null);
                        }}
                      />
                      <span className="min-w-0">
                        <span className="flex items-center gap-2 text-sm font-medium">
                          {repo.full_name}
                          {repo.private ? <Badge>Private</Badge> : null}
                        </span>
                        {repo.description ? (
                          <span className="block truncate text-xs text-muted-foreground">
                            {repo.description}
                          </span>
                        ) : null}
                      </span>
                    </label>
                  </li>
                );
              })}
              {visible.length === 0 ? (
                <li className="p-3 text-sm text-muted-foreground">
                  Nothing matches that search.
                </li>
              ) : null}
            </ul>
          </fieldset>
        ) : null}
      </Card>

      <Card className="space-y-3">
        <CardTitle>2. Branch</CardTitle>
        {!chosen ? (
          <CardText>Choose a repository first.</CardText>
        ) : (
          <div>
            <Label htmlFor={branchId}>Branch of {chosen.full_name}</Label>
            <Select
              id={branchId}
              value={selectedBranch}
              onChange={(e) => setBranch(e.target.value)}
              disabled={branches.isPending}
            >
              {/* Show the default branch while the list loads, and if the list fails. */}
              {!branches.data ? (
                <option value={chosen.default_branch}>
                  {chosen.default_branch}
                </option>
              ) : null}
              {branches.data?.map((b) => (
                <option key={b.name} value={b.name}>
                  {b.name}
                  {b.name === chosen.default_branch ? " (default)" : ""}
                </option>
              ))}
            </Select>
            {branches.isError ? (
              <Hint>
                Could not load the branch list; using the default branch.
              </Hint>
            ) : null}
          </div>
        )}
      </Card>

      {create.isError ? (
        <Alert tone="error" title="Could not start the run">
          {create.error.message}
        </Alert>
      ) : null}

      <Button
        size="lg"
        className="h-10 px-4"
        disabled={!chosen || !selectedBranch || create.isPending}
        onClick={start}
      >
        {create.isPending ? "Starting…" : "Start"}
      </Button>
    </div>
  );
}
