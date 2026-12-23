import { SagClient, type SagClientOptions } from "@zleap-ai/sag-sdk/personal";
import { CliError, exitCodes } from "../../../shared/cli/errors.js";
import type { RuntimeContext } from "../runtime-context.js";
import { toPersonalCliError } from "./client.js";

// Called after local identity verification, only for an unclaimed creation.
export async function checkSourceName(
  options: SagClientOptions, name: string, command: string, signal?: AbortSignal,
) {
  const listCheck = command + " source list --json";
  const sources = await new SagClient(options).listSources({ signal }).catch(error => {
    const mapped = toPersonalCliError(error);
    throw new CliError(mapped.code, "Cannot check existing source names. Creation was not submitted.", {
      exitCode: mapped.exitCode, status: mapped.metadata.status,
      details: { stage: "source_list", submitted: false }, hint: listCheck,
    });
  });
  const matches = sources.filter(source => source.name.trim() === name);
  if (matches.length) {
    const ids = matches.map(source => source.id).filter(id => /^[A-Za-z0-9_][A-Za-z0-9_-]*$/u.test(id));
    throw new CliError("CONFIG_CONFLICT", "Source name already in use. Creation was not submitted.", {
      exitCode: exitCodes.configConflict,
      details: { stage: "source_list", submitted: false, existingSourceIds: ids },
      hint: "Choose a different name or inspect existing sources with " + listCheck,
    });
  }
}

export async function createLocalSource(
  context: RuntimeContext<unknown>, name: string, requestedDescription: string | undefined,
  operationKey: string | undefined, signal: AbortSignal,
) {
  const saved = await context.localWrite({
    operation: "sources.create", name, description: requestedDescription || undefined,
  }, { operationKey, signal });
  // The journal stores only the ID. Use the same authenticated GET for both
  // the original receipt and a replay, without storing a name or description.
  const id = "sourceId" in saved ? saved.sourceId : undefined;
  try {
    if (typeof id !== "string") throw invalidSource();
    const source = await new SagClient(context.clientOptions).getSource(id, { signal });
    if (source.id !== id || source.name !== name.trim()
      || source.connector_kind !== "file_upload" || source.source_type !== "document") throw invalidSource();
    const { description, source_type, connector_kind, status, document_count, chunk_count, event_count } = source;
    return {
      ...saved, id, name: source.name, description, source_type, connector_kind, status,
      document_count, chunk_count, event_count, verified: true,
      hint: "Use the source ID with --source.",
    };
  } catch (error) {
    const mapped = toPersonalCliError(error);
    throw new CliError(mapped.code, "Source creation confirmed, but its current details could not be verified.", {
      exitCode: mapped.exitCode, status: mapped.metadata.status,
      details: { ...saved, stage: "source_get", verified: false },
      hint: "Do not resubmit. Check the original source with " +
        ("checks" in saved ? saved.checks[1] : "the original SAG profile."),
    });
  }
}

function invalidSource() {
  return new CliError("INVALID_RESPONSE", "Unexpected SAG source", { exitCode: exitCodes.internalError });
}
