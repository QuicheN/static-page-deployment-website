/** Where the backend API lives. The browser calls it directly; the backend allows this origin. */
export const API_URL = (
  process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000"
).replace(/\/$/, "");
