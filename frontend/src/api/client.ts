import createClient from "openapi-fetch";

import { API_URL } from "@/lib/config";

import { ApiError, toApiError } from "./errors";
import type { paths } from "./schema";

/** The typed client. Cookies are sent so the backend session works across ports. */
export const api = createClient<paths>({
  baseUrl: API_URL,
  credentials: "include",
});

/** Unwrap an openapi-fetch result: return the data, or throw an ApiError. */
export function unwrap<T>(result: {
  data?: T;
  error?: unknown;
  response: Response;
}): T {
  if (result.error !== undefined || !result.response.ok) {
    throw toApiError(result.response.status, result.error);
  }
  return result.data as T;
}

export { ApiError };
