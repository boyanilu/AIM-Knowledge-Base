import type { CliError, CliErrorShape } from "./errors.js";

export const OUTPUT_SCHEMA = "aimkb.cli.v1" as const;

export type ResultEnvelope<T> =
  | {
      schema: typeof OUTPUT_SCHEMA;
      ok: true;
      data: T;
    }
  | {
      schema: typeof OUTPUT_SCHEMA;
      ok: false;
      error: CliErrorShape;
    };

export function success<T>(data: T): ResultEnvelope<T> {
  return {
    schema: OUTPUT_SCHEMA,
    ok: true,
    data,
  };
}

export function failure(error: CliError): ResultEnvelope<never> {
  return {
    schema: OUTPUT_SCHEMA,
    ok: false,
    error: error.toShape(),
  };
}
