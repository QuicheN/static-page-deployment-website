import type { Explanation } from "@/api/domain";
import { Alert } from "@/components/ui/alert";

/** The failure explainer's plain-language account of what went wrong. It is advice, and is
 * labelled as AI-written so it is not mistaken for a fact about the project. */
export function ExplanationView({ explanation }: { explanation: Explanation }) {
  return (
    <Alert tone="info" title="What this probably means">
      <div className="space-y-2">
        <p>{explanation.summary}</p>
        <p>{explanation.likely_cause}</p>
        {explanation.what_you_can_do.length > 0 ? (
          <ul className="list-disc space-y-1 pl-5">
            {explanation.what_you_can_do.map((step, i) => (
              <li key={i}>{step}</li>
            ))}
          </ul>
        ) : null}
        {explanation.retry_may_help ? (
          <p>Starting the run again might work without any change.</p>
        ) : null}
        <p className="text-xs opacity-80">
          Written by an AI helper; it may be wrong.
        </p>
      </div>
    </Alert>
  );
}
