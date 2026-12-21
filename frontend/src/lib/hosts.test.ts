import { describe, expect, it } from "vitest";

import { guideFor, suggestSiteName } from "./hosts";

describe("suggestSiteName", () => {
  it("makes a lowercase hostname-safe name from the repository name", () => {
    expect(suggestSiteName("Octo/My_Cool.Site")).toBe("my-cool-site");
  });

  it("trims dashes and keeps within 63 characters", () => {
    expect(suggestSiteName("o/--x--")).toBe("x");
    const long = suggestSiteName(`o/${"a".repeat(80)}`);
    expect(long.length).toBeLessThanOrEqual(63);
  });

  it("falls back to something usable", () => {
    expect(suggestSiteName("o/___")).toBe("my-site");
  });
});

describe("hosts", () => {
  it("gives Netlify addresses", () => {
    expect(guideFor("netlify")?.address("demo")).toBe(
      "https://demo.netlify.app",
    );
    expect(guideFor("nope")).toBeUndefined();
  });
});
