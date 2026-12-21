import type { CheckReport } from "@/api/domain";
import { Alert } from "@/components/ui/alert";

/** The result of a browser check in plain words: what failed, what is only worth knowing. */
export function CheckReportView({
  report,
  title,
}: {
  report: CheckReport;
  title: string;
}) {
  return (
    <div className="space-y-3">
      <Alert
        tone={report.passed ? "success" : "error"}
        title={report.passed ? `${title}: passed` : `${title}: found problems`}
      >
        {report.http_status ? (
          <>The page answered with status {report.http_status}. </>
        ) : null}
        {report.interaction ? <>{report.interaction}</> : null}
      </Alert>
      {report.errors.length > 0 ? (
        <section>
          <h3 className="text-sm font-medium">Problems</h3>
          <ul className="mt-1 list-disc space-y-1 pl-5 text-sm">
            {report.errors.map((e, i) => (
              <li key={i} className="break-words">
                {e}
              </li>
            ))}
          </ul>
        </section>
      ) : null}
      {report.warnings.length > 0 ? (
        <section>
          <h3 className="text-sm font-medium">Worth knowing</h3>
          <ul className="mt-1 list-disc space-y-1 pl-5 text-sm text-muted-foreground">
            {report.warnings.map((w, i) => (
              <li key={i} className="break-words">
                {w}
              </li>
            ))}
          </ul>
        </section>
      ) : null}
    </div>
  );
}
