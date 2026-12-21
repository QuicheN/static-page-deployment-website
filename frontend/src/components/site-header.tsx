"use client";

import Link from "next/link";

import { useLogout, useMe } from "@/api/hooks";
import { Button } from "@/components/ui/button";

export function SiteHeader() {
  const me = useMe();
  const logout = useLogout();
  const user = me.data;

  return (
    <header className="border-b border-border">
      <div className="mx-auto flex w-full max-w-3xl items-center justify-between gap-4 px-4 py-3">
        <Link
          href="/"
          className="rounded-md font-semibold tracking-tight focus-visible:ring-3 focus-visible:ring-ring/50 focus-visible:outline-none"
        >
          Deploy Assistant
        </Link>
        <nav aria-label="Main" className="flex items-center gap-3 text-sm">
          {user ? (
            <>
              <Link
                href="/"
                className="rounded-md px-1 hover:underline focus-visible:ring-3 focus-visible:ring-ring/50 focus-visible:outline-none"
              >
                New deployment
              </Link>
              <Link
                href="/runs"
                className="rounded-md px-1 hover:underline focus-visible:ring-3 focus-visible:ring-ring/50 focus-visible:outline-none"
              >
                My runs
              </Link>
              <span className="text-muted-foreground">{user.github_login}</span>
              <Button
                variant="outline"
                size="sm"
                disabled={logout.isPending}
                onClick={() => logout.mutate()}
              >
                Sign out
              </Button>
            </>
          ) : null}
        </nav>
      </div>
    </header>
  );
}
