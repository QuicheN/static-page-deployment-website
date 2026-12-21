"use client";

import { Suspense } from "react";
import { useSearchParams } from "next/navigation";

import { useMe } from "@/api/hooks";
import { Alert } from "@/components/ui/alert";
import { buttonVariants } from "@/components/ui/button";
import { Card, CardText, CardTitle } from "@/components/ui/card";
import { Spinner } from "@/components/ui/spinner";
import { API_URL } from "@/lib/config";
import { cn } from "@/lib/utils";

const AUTH_MESSAGES: Record<string, string> = {
  denied: "GitHub did not let you in. Try signing in again.",
  github_unavailable:
    "GitHub could not be reached just now. Try again in a moment.",
};

function AuthError() {
  const code = useSearchParams().get("auth_error");
  if (!code) return null;
  return (
    <Alert tone="error" title="Sign-in did not work">
      {AUTH_MESSAGES[code] ??
        "Something went wrong while signing in. Try again."}
    </Alert>
  );
}

/** Shows the page when signed in, otherwise the sign-in card. The backend decides who is signed
 * in; this only asks. */
export function AuthGate({ children }: { children: React.ReactNode }) {
  const me = useMe();

  if (me.isPending) return <Spinner label="Checking your session" />;
  if (me.isError) {
    return (
      <Alert tone="error" title="Could not reach the server">
        {me.error.message} Check that the backend is running, then reload.
      </Alert>
    );
  }
  if (me.data) return <>{children}</>;

  return (
    <div className="space-y-4">
      <Suspense fallback={null}>
        <AuthError />
      </Suspense>
      <Card className="space-y-4 p-8">
        <CardTitle className="text-2xl">Put your static site online</CardTitle>
        <CardText className="text-base">
          Pick a public GitHub repository. We work out how to build it, show you
          any fixes in plain language, check the result in a real browser, and
          publish it to your own hosting account only when you say so.
        </CardText>
        <ul className="list-disc space-y-1 pl-5 text-sm text-muted-foreground">
          <li>We only ask GitHub to read your public profile.</li>
          <li>Nothing goes live without your approval.</li>
          <li>Your hosting account stays yours.</li>
        </ul>
        <div>
          <a
            href={`${API_URL}/auth/github/login`}
            className={cn(buttonVariants({ size: "lg" }), "h-10 px-4")}
          >
            Sign in with GitHub
          </a>
        </div>
      </Card>
    </div>
  );
}
