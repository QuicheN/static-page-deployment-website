/** An error answer from the backend, reduced to what the UI needs to show. */
export class ApiError extends Error {
  readonly status: number;
  readonly code: string;

  constructor(status: number, code: string, message: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
  }
}

type Detail = { code?: unknown; message?: unknown } | string | unknown[];

/** Turn the body of a failed response into an ApiError. The backend sends
 * `{detail: {code, message}}` for newer endpoints, `{detail: "text"}` for older ones and a list
 * for validation errors. */
export function toApiError(status: number, body: unknown): ApiError {
  const detail = (body as { detail?: Detail } | null)?.detail;
  if (detail && typeof detail === "object" && !Array.isArray(detail)) {
    const code = typeof detail.code === "string" ? detail.code : "error";
    const message =
      typeof detail.message === "string" ? detail.message : fallback(status);
    return new ApiError(status, code, message);
  }
  if (typeof detail === "string") {
    return new ApiError(status, "error", detail);
  }
  if (Array.isArray(detail)) {
    const first = detail[0] as { msg?: unknown } | undefined;
    const message =
      typeof first?.msg === "string"
        ? first.msg
        : "That input was not accepted.";
    return new ApiError(status, "validation_error", message);
  }
  return new ApiError(status, "error", fallback(status));
}

function fallback(status: number): string {
  if (status === 401) return "You are signed out. Sign in again to continue.";
  if (status === 404) return "That could not be found.";
  if (status >= 500) return "The server had a problem. Try again in a moment.";
  return "The request was not accepted.";
}
