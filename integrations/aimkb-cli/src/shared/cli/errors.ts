export type CliErrorCode =
  | "INVALID_ARGUMENT"
  | "FILE_NOT_FOUND"
  | "FILE_CHANGED"
  | "FILE_TOO_LARGE"
  | "UNSUPPORTED_FILE_TYPE"
  | "NETWORK_UNREACHABLE"
  | "REQUEST_TIMEOUT"
  | "REQUEST_CANCELLED"
  | "PROCESSING_FAILED"
  | "AUTH_EXPIRED"
  | "RATE_LIMITED"
  | "SERVICE_NOT_READY"
  | "AUTH_REQUIRED"
  | "PERMISSION_DENIED"
  | "RESOURCE_NOT_FOUND"
  | "DOCUMENT_NOT_READY"
  | "CONFIG_CONFLICT"
  | "DEPENDENCY_MISSING"
  | "EXTERNAL_DEPENDENCY_MISSING"
  | "INVALID_RESPONSE"
  | "INTERNAL_ERROR";

export interface CliErrorShape {
  code: CliErrorCode;
  message: string;
  hint?: string;
  status?: number;
  requestId?: string;
  problemCode?: string;
  retryAfter?: string;
  details?: Readonly<Record<string, unknown>>;
}

export interface CliErrorOptions {
  exitCode: number;
  hint?: string;
  status?: number;
  requestId?: string;
  problemCode?: string;
  retryAfter?: string;
  details?: Readonly<Record<string, unknown>>;
  cause?: unknown;
}

export class CliError extends Error {
  readonly code: CliErrorCode;
  readonly exitCode: number;
  readonly hint: string | undefined;
  readonly metadata: Pick<
    CliErrorShape,
    "status" | "requestId" | "problemCode" | "retryAfter" | "details"
  >;
  override readonly cause: unknown;

  constructor(code: CliErrorCode, message: string, options: CliErrorOptions) {
    super(message);
    this.name = "CliError";
    this.code = code;
    this.exitCode = options.exitCode;
    this.hint = options.hint;
    this.metadata = {
      ...(options.status === undefined ? {} : { status: options.status }),
      ...(options.requestId ? { requestId: options.requestId } : {}),
      ...(options.problemCode ? { problemCode: options.problemCode } : {}),
      ...(options.retryAfter ? { retryAfter: options.retryAfter } : {}),
      ...(options.details ? { details: options.details } : {}),
    };
    this.cause = options.cause;
  }

  toShape(): CliErrorShape {
    return {
      ...this.metadata,
      code: this.code,
      message: this.message,
      ...(this.hint ? { hint: this.hint } : {}),
    };
  }
}

export const exitCodes = {
  success: 0,
  invalidArgument: 2,
  networkUnreachable: 10,
  serviceNotReady: 11,
  authRequired: 20,
  permissionDenied: 21,
  resourceNotFound: 30,
  documentNotReady: 31,
  configConflict: 50,
  dependencyMissing: 60,
  externalDependencyMissing: 60,
  internalError: 70,
  interrupted: 130,
} as const;

export function toCliError(error: unknown): CliError {
  if (error instanceof CliError) {
    return error;
  }
  return new CliError("INTERNAL_ERROR", "Unexpected internal error", {
    exitCode: exitCodes.internalError,
    cause: error,
    hint: "Run again with SAG_DEBUG=1 for technical details.",
  });
}
