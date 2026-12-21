import { describe, expect, it } from "vitest";

import { TIMELINE } from "@/api/domain";

import { marksFor } from "./timeline";

const at = (status: string) => TIMELINE.findIndex((t) => t.status === status);

describe("marksFor", () => {
  it("marks earlier lines done and the working line current", () => {
    const marks = marksFor({
      status: "BUILDING",
      steps: [
        { name: "clone", status: "succeeded" },
        { name: "analyze", status: "succeeded" },
        { name: "apply_fixes", status: "succeeded" },
        { name: "build", status: "running" },
      ],
    });
    expect(marks[at("CLONING")]).toBe("done");
    expect(marks[at("AWAITING_PLAN_APPROVAL")]).toBe("done");
    expect(marks[at("BUILDING")]).toBe("current");
    expect(marks[at("LOCAL_CHECK")]).toBe("pending");
    expect(marks[at("AWAITING_HOST")]).toBe("pending");
  });

  it("shows an approval gate as the current line while the run waits there", () => {
    const marks = marksFor({
      status: "AWAITING_PLAN_APPROVAL",
      steps: [
        { name: "clone", status: "succeeded" },
        { name: "analyze", status: "succeeded" },
      ],
    });
    expect(marks[at("ANALYZING")]).toBe("done");
    expect(marks[at("AWAITING_PLAN_APPROVAL")]).toBe("current");
    expect(marks[at("APPLYING_FIXES")]).toBe("pending");
  });

  it("marks the failed step and leaves later lines not started", () => {
    const marks = marksFor({
      status: "FAILED",
      steps: [
        { name: "clone", status: "succeeded" },
        { name: "analyze", status: "succeeded" },
        { name: "apply_fixes", status: "succeeded" },
        { name: "build", status: "failed" },
      ],
    });
    expect(marks[at("BUILDING")]).toBe("failed");
    expect(marks[at("APPLYING_FIXES")]).toBe("done");
    expect(marks[at("AWAITING_PLAN_APPROVAL")]).toBe("done");
    expect(marks[at("LOCAL_CHECK")]).toBe("pending");
  });

  it("shows a step that was running when the run was cancelled as stopped", () => {
    const marks = marksFor({
      status: "CANCELLED",
      steps: [{ name: "clone", status: "running" }],
    });
    expect(marks[at("CLONING")]).toBe("failed");
  });

  it("uses the newest attempt of a retried step", () => {
    const marks = marksFor({
      status: "BUILDING",
      steps: [
        { name: "build", status: "failed" },
        { name: "build", status: "running" },
      ],
    });
    expect(marks[at("BUILDING")]).toBe("current");
  });

  it("marks everything done once the run is done", () => {
    const marks = marksFor({ status: "DONE", steps: [] });
    expect(marks.every((m) => m === "done")).toBe(true);
  });
});
