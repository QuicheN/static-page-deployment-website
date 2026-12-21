import type { RunEvent } from "@/api/hooks";

/** Plain-language lines for the events the backend records. Unknown types show the raw message. */
function describe(event: RunEvent): string {
  switch (event.type) {
    case "run_created":
      return "Run started";
    case "approval_recorded":
      return `You approved: ${String(event.data?.gate ?? "")}`;
    case "step_started":
    case "step_finished":
    case "step_retry":
    case "step_failed":
    case "state_changed":
    default:
      return event.message;
  }
}

export function Activity({ events }: { events: RunEvent[] }) {
  if (events.length === 0) return null;
  return (
    <details className="rounded-xl border border-border p-4">
      <summary className="cursor-pointer text-sm font-medium focus-visible:ring-3 focus-visible:ring-ring/50 focus-visible:outline-none">
        Activity log ({events.length})
      </summary>
      <ol className="mt-3 max-h-64 space-y-1 overflow-y-auto font-mono text-xs">
        {events.map((e) => (
          <li key={e.id} className="flex gap-2">
            <time dateTime={e.ts} className="shrink-0 text-muted-foreground">
              {new Date(e.ts).toLocaleTimeString()}
            </time>
            <span className="break-words">{describe(e)}</span>
          </li>
        ))}
      </ol>
    </details>
  );
}
