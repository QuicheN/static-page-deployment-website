/** What the UI knows about the shape of a run. The backend's OpenAPI schema leaves step outputs
 * and approval payloads untyped, so the shapes are described and checked here with zod. Anything
 * that does not parse is treated as "not available yet", never as a crash. */
import { z } from "zod";

export const TERMINAL_STATUSES = [
  "DONE",
  "FAILED",
  "UNSUPPORTED",
  "CANCELLED",
] as const;

export function isTerminal(status: string): boolean {
  return (TERMINAL_STATUSES as readonly string[]).includes(status);
}

/** The happy path in order, for the progress timeline. */
export const TIMELINE: { status: string; label: string }[] = [
  { status: "CLONING", label: "Fetching your code" },
  { status: "ANALYZING", label: "Working out how to build it" },
  { status: "AWAITING_PLAN_APPROVAL", label: "Your approval of the plan" },
  { status: "APPLYING_FIXES", label: "Applying the fixes you approved" },
  { status: "BUILDING", label: "Building the site" },
  { status: "LOCAL_CHECK", label: "Checking it in a browser" },
  { status: "AWAITING_HOST", label: "Choosing where to host it" },
  { status: "AWAITING_DEPLOY_APPROVAL", label: "Your approval to deploy" },
  { status: "DEPLOYING_PREVIEW", label: "Uploading a private preview" },
  { status: "LIVE_CHECK", label: "Checking the preview" },
  { status: "PROMOTING", label: "Making it live" },
  { status: "OPENING_PR", label: "Opening a pull request" },
  { status: "DONE", label: "Done" },
];

export const fixSchema = z.object({
  id: z.string(),
  title: z.string(),
  description: z.string(),
  patch: z.string().optional(),
});

export const planSchema = z.object({
  framework: z.string(),
  package_manager: z.string(),
  install_command: z.string().nullish(),
  build_command: z.string().nullish(),
  output_dir: z.string().nullish(),
  required_public_env_vars: z.array(z.string()).default([]),
  proposed_fixes: z.array(fixSchema).default([]),
  confidence: z.string(),
  unsupported_reason: z.string().nullish(),
  notes: z.array(z.string()).default([]),
});
export type Plan = z.infer<typeof planSchema>;
export type Fix = z.infer<typeof fixSchema>;

export const checkReportSchema = z.object({
  passed: z.boolean(),
  url: z.string(),
  http_status: z.number().nullish(),
  errors: z.array(z.string()).default([]),
  warnings: z.array(z.string()).default([]),
  failed_requests: z
    .array(
      z.object({
        url: z.string(),
        status: z.number().nullish(),
        reason: z.string().default(""),
      }),
    )
    .default([]),
  interaction: z.string().nullish(),
  screenshot_key: z.string().nullish(),
});
export type CheckReport = z.infer<typeof checkReportSchema>;

export const previewSchema = z.object({
  host: z.string(),
  site_name: z.string(),
  preview_url: z.string(),
  site_existed: z.boolean().default(false),
});
export type Preview = z.infer<typeof previewSchema>;

/** A change the build fixer made while getting the build to pass. */
export const buildFixSchema = z.object({
  id: z.string(),
  title: z.string(),
  description: z.string(),
  diagnosis: z.string().default(""),
  patch: z.string().default(""),
});
export type BuildFix = z.infer<typeof buildFixSchema>;

/** A plain-language account of a failure, written by the failure explainer. */
export const explanationSchema = z.object({
  summary: z.string(),
  likely_cause: z.string(),
  what_you_can_do: z.array(z.string()).default([]),
  retry_may_help: z.boolean().default(false),
});
export type Explanation = z.infer<typeof explanationSchema>;

type StepLike = { name: string; status: string; output?: unknown };

/** The newest step with this name (a retried step appears more than once). */
export function latestStep<T extends StepLike>(
  steps: T[],
  name: string,
): T | undefined {
  return [...steps].reverse().find((s) => s.name === name);
}

export function parsePlan(steps: StepLike[]): Plan | null {
  const output = latestStep(steps, "analyze")?.output as
    { plan?: unknown } | null | undefined;
  const parsed = planSchema.safeParse(output?.plan);
  return parsed.success ? parsed.data : null;
}

export function parseReport(
  steps: StepLike[],
  name: "local_check" | "live_check",
): CheckReport | null {
  const output = latestStep(steps, name)?.output as
    { report?: unknown } | null | undefined;
  const parsed = checkReportSchema.safeParse(output?.report);
  return parsed.success ? parsed.data : null;
}

export function parsePreview(steps: StepLike[]): Preview | null {
  const parsed = previewSchema.safeParse(
    latestStep(steps, "deploy_preview")?.output,
  );
  return parsed.success ? parsed.data : null;
}

/** Plain-language next step for a failure code. The backend's own message is always shown too. */
export function nextStepFor(code: string | null | undefined): string {
  switch (code) {
    case "clone_failed":
      return "Check that the repository and branch exist and are public, then start again.";
    case "repo_too_large":
      return "This repository is larger than the limit. Try a smaller one or a branch with fewer files.";
    case "unsafe_source":
      return "The repository contains something we will not process, such as links outside the project. Remove it and start again.";
    case "auth_expired":
      return "Your hosting token no longer works. Connect the host again with a new token, then start a new run.";
    case "build_failed":
      return "The build did not succeed. Fix the error above in your repository, push, and start a new run.";
    case "no_index_html":
      return "Add an index.html at the top level of the site (or point the build at the folder that has it), push, and start a new run.";
    case "local_check_failed":
    case "live_check_failed":
      return "The site loaded with problems, so nothing was changed on your live site. Fix them and start a new run.";
    case "host_limits":
      return "The site is too large for this host. Pick another host or reduce its size.";
    case "rate_limited":
      return "The host is limiting requests. Wait a minute and start a new run.";
    case "quota_exceeded":
      return "Your hosting account has hit a plan limit. Check the account, then start a new run.";
    case "invalid_config":
      return "The host rejected the settings, for example the site name. Check them and start a new run.";
    default:
      return "Nothing was changed on your live site unless a run says it went live. You can start a new run.";
  }
}

/** The changes the build fixer made after the plan was approved (empty if it made none). */
export function parseBuildFixes(steps: StepLike[]): BuildFix[] {
  const output = latestStep(steps, "build")?.output as
    { build_fixes?: unknown } | null | undefined;
  const parsed = z.array(buildFixSchema).safeParse(output?.build_fixes);
  return parsed.success ? parsed.data : [];
}

/** The explanation attached to the newest failed step, if the explainer wrote one. */
export function parseExplanation(steps: StepLike[]): Explanation | null {
  const failed = [...steps].reverse().find((s) => s.status === "failed");
  const output = failed?.output as { explanation?: unknown } | null | undefined;
  const parsed = explanationSchema.safeParse(output?.explanation);
  return parsed.success ? parsed.data : null;
}
