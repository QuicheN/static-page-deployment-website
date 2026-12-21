/** What the UI says about each hosting provider. The backend decides what a host can do; this
 * only holds the words and links that help a person connect their account. */
export type HostGuide = {
  displayName: string;
  tokenName: string;
  tokenUrl: string;
  steps: string[];
  note?: string;
  /** The public address a site gets, for the "your site will be at" preview. */
  address: (siteName: string) => string;
};

export const HOST_GUIDES: Record<string, HostGuide> = {
  netlify: {
    displayName: "Netlify",
    tokenName: "personal access token",
    tokenUrl: "https://app.netlify.com/user/applications",
    steps: [
      "Sign in to Netlify (a free account is enough).",
      "Open User settings, then Applications, then Personal access tokens.",
      "Choose New access token, give it a name such as “Deploy Assistant”, and copy the token. Netlify only shows it once.",
      "Paste it below.",
    ],
    note: "If your Netlify account requires a login to view deploy previews, our pre-launch check cannot open the preview and the run will stop before anything goes live. Turn that protection off for these sites first.",
    address: (name) => `https://${name}.netlify.app`,
  },
};

export function guideFor(host: string): HostGuide | undefined {
  return HOST_GUIDES[host];
}

/** A valid-looking site name from a repository name, as a starting suggestion. */
export function suggestSiteName(repoFullName: string): string {
  const repo = repoFullName.split("/").pop() ?? "";
  const name = repo
    .toLowerCase()
    .replace(/[^a-z0-9-]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 63)
    .replace(/-+$/g, "");
  return name || "my-site";
}
