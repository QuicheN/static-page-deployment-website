import type { components } from "@/api/schema";

type Tone = "neutral" | "success" | "error" | "warning" | "active";

const LABELS: Record<string, string> = {
  CREATED: "Starting",
  CLONING: "Fetching code",
  ANALYZING: "Analyzing",
  AWAITING_PLAN_APPROVAL: "Needs your approval",
  APPLYING_FIXES: "Applying fixes",
  BUILDING: "Building",
  LOCAL_CHECK: "Checking",
  AWAITING_HOST: "Choose a host",
  AWAITING_DEPLOY_APPROVAL: "Ready to deploy",
  DEPLOYING_PREVIEW: "Uploading preview",
  LIVE_CHECK: "Checking preview",
  PROMOTING: "Going live",
  OPENING_PR: "Finishing up",
  DONE: "Live",
  FAILED: "Failed",
  UNSUPPORTED: "Not supported",
  CANCELLED: "Cancelled",
};

export function statusLabel(status: string): string {
  return LABELS[status] ?? status;
}

export function statusTone(status: string): Tone {
  if (status === "DONE") return "success";
  if (status === "FAILED") return "error";
  if (status === "UNSUPPORTED" || status === "CANCELLED") return "neutral";
  if (status.startsWith("AWAITING")) return "warning";
  return "active";
}

export type RunSummary = components["schemas"]["RunOut"];

export function formatTime(iso: string | null | undefined): string {
  if (!iso) return "";
  const date = new Date(iso);
  return Number.isNaN(date.getTime())
    ? ""
    : date.toLocaleString(undefined, {
        dateStyle: "medium",
        timeStyle: "short",
      });
}
