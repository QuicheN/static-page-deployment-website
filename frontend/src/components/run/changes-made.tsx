import type { BuildFix } from "@/api/domain";
import { Card, CardText, CardTitle } from "@/components/ui/card";

/** Changes the build fixer made to the project after the plan was approved. They are shown
 * before anything is uploaded, so the owner sees every change to their code. */
export function ChangesMade({ fixes }: { fixes: BuildFix[] }) {
  if (fixes.length === 0) return null;
  return (
    <Card className="space-y-3">
      <CardTitle>Changes we made to get it to build</CardTitle>
      <CardText>
        The first build did not work, so an AI helper suggested{" "}
        {fixes.length === 1 ? "this change" : "these changes"}. They were
        checked and applied only to the copy we build from; your repository is
        not touched.
      </CardText>
      <ul className="space-y-3">
        {fixes.map((fix) => (
          <li key={fix.id} className="space-y-1">
            <p className="text-sm font-medium">{fix.title}</p>
            <p className="text-sm">{fix.description}</p>
            {fix.patch ? (
              <details className="text-sm">
                <summary className="cursor-pointer underline underline-offset-2">
                  Show the exact change
                </summary>
                <pre className="mt-2 max-h-64 overflow-auto rounded-lg border border-border bg-muted p-3 text-xs">
                  {fix.patch}
                </pre>
              </details>
            ) : null}
          </li>
        ))}
      </ul>
    </Card>
  );
}
