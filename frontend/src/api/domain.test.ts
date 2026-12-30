import { describe, expect, it } from "vitest";

import { ApiError, toApiError } from "./errors";
import {
  isTerminal,
  latestStep,
  nextStepFor,
  parseBuildFixes,
  parseExplanation,
  parsePlan,
  parsePreview,
  parseReport,
} from "./domain";

describe("toApiError", () => {
  it("reads the {detail: {code, message}} shape", () => {
    const e = toApiError(409, {
      detail: { code: "stale_approval", message: "That moved on." },
    });
    expect(e).toBeInstanceOf(ApiError);
    expect([e.status, e.code, e.message]).toEqual([
      409,
      "stale_approval",
      "That moved on.",
    ]);
  });

  it("reads a plain-string detail", () => {
    expect(toApiError(400, { detail: "Nope" }).message).toBe("Nope");
  });

  it("reads a validation error list without echoing input", () => {
    const e = toApiError(422, {
      detail: [{ msg: "String too short", loc: ["body", "token"] }],
    });
    expect(e.code).toBe("validation_error");
    expect(e.message).toBe("String too short");
  });

  it("falls back to a friendly message for an empty body", () => {
    expect(toApiError(401, null).message).toMatch(/sign/i);
    expect(toApiError(500, undefined).message).toMatch(/server/i);
  });
});

describe("step output parsing", () => {
  const plan = {
    framework: "vite",
    package_manager: "npm",
    confidence: "high",
    required_public_env_vars: ["VITE_API_URL"],
    proposed_fixes: [
      { id: "base-path", title: "Fix base", description: "d", patch: "p" },
    ],
  };

  it("parses the plan from the newest analyze step", () => {
    const steps = [
      {
        name: "analyze",
        status: "succeeded",
        output: { plan: { ...plan, framework: "old" } },
      },
      { name: "analyze", status: "succeeded", output: { plan } },
    ];
    expect(parsePlan(steps)?.framework).toBe("vite");
    expect(parsePlan(steps)?.notes).toEqual([]);
  });

  it("returns null instead of throwing on output it does not understand", () => {
    expect(parsePlan([])).toBeNull();
    expect(
      parsePlan([
        { name: "analyze", status: "succeeded", output: { plan: 3 } },
      ]),
    ).toBeNull();
    expect(
      parseReport(
        [{ name: "local_check", status: "succeeded", output: null }],
        "local_check",
      ),
    ).toBeNull();
    expect(
      parsePreview([
        { name: "deploy_preview", status: "succeeded", output: { x: 1 } },
      ]),
    ).toBeNull();
  });

  it("parses a check report and a preview", () => {
    const report = {
      passed: true,
      url: "http://x",
      errors: [],
      warnings: ["w"],
    };
    expect(
      parseReport(
        [{ name: "live_check", status: "succeeded", output: { report } }],
        "live_check",
      )?.warnings,
    ).toEqual(["w"]);
    const preview = {
      host: "netlify",
      site_name: "a",
      preview_url: "https://p",
    };
    expect(
      parsePreview([
        { name: "deploy_preview", status: "succeeded", output: preview },
      ])?.site_existed,
    ).toBe(false);
  });

  it("finds the latest step by name", () => {
    const steps = [
      { name: "a", status: "1" },
      { name: "b", status: "2" },
      { name: "a", status: "3" },
    ];
    expect(latestStep(steps, "a")?.status).toBe("3");
  });
});

describe("run status and failure text", () => {
  it("knows which statuses are final", () => {
    expect(isTerminal("DONE")).toBe(true);
    expect(isTerminal("CANCELLED")).toBe(true);
    expect(isTerminal("BUILDING")).toBe(false);
  });

  it("always gives a next step, including for unknown codes", () => {
    expect(nextStepFor("build_failed")).toMatch(/build/i);
    expect(nextStepFor("no_index_html")).toMatch(/index\.html/);
    expect(nextStepFor("something_new").length).toBeGreaterThan(10);
    expect(nextStepFor(null).length).toBeGreaterThan(10);
  });
});

describe("agent output", () => {
  const fix = {
    id: "build-fix-1",
    title: "Use / as the base",
    description: "The base pointed at a folder that does not exist.",
    diagnosis: "Wrong base",
    patch: "--- a/x\n+++ b/x\n",
  };

  it("reads the fixes the build fixer made", () => {
    const steps = [
      { name: "build", status: "succeeded", output: { build_fixes: [fix] } },
    ];
    expect(parseBuildFixes(steps)).toEqual([fix]);
  });

  it("reports no fixes when there are none or the data is malformed", () => {
    expect(parseBuildFixes([])).toEqual([]);
    expect(
      parseBuildFixes([{ name: "build", status: "succeeded", output: {} }]),
    ).toEqual([]);
    expect(
      parseBuildFixes([
        { name: "build", status: "succeeded", output: { build_fixes: "no" } },
      ]),
    ).toEqual([]);
  });

  it("reads the explanation from the newest failed step only", () => {
    const explanation = {
      summary: "A script crashed.",
      likely_cause: "Probably a typo.",
      what_you_can_do: ["Fix app.js"],
      retry_may_help: false,
    };
    const steps = [
      { name: "a", status: "succeeded", output: { explanation } },
      { name: "local_check", status: "failed", output: { explanation } },
    ];
    expect(parseExplanation(steps)?.summary).toBe("A script crashed.");
    expect(parseExplanation(steps.slice(0, 1))).toBeNull();
    expect(
      parseExplanation([{ name: "x", status: "failed", output: null }]),
    ).toBeNull();
  });
});
