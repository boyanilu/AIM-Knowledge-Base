import type {
  DocumentStatusTotals,
  SagDocument,
  SagReady,
  SagRoot,
  SagSource,
  SagUser,
} from "@zleap-ai/sag-sdk/personal";
import { toCliError } from "../../../shared/cli/errors.js";

export interface DoctorClient {
  root(): Promise<SagRoot>;
  ready(): Promise<SagReady>;
  me(): Promise<SagUser>;
  listSources(): Promise<SagSource[]>;
  listDocuments(sourceId: string): Promise<SagDocument[]>;
}

export type CheckStatus = "pass" | "warn" | "fail";

export interface DoctorCheck {
  name:
    | "service"
    | "readiness"
    | "authentication"
    | "sources"
    | "documents";
  status: CheckStatus;
  code: string;
  detail: string;
  hint?: string;
}

export interface DoctorReport {
  status: CheckStatus;
  url: string;
  profileName?: string;
  sagVersion?: string;
  checks: DoctorCheck[];
  summary: {
    sources: number;
    documents: number;
    documentStatuses: DocumentStatusTotals;
  };
}

function emptyDocumentStatuses(): DocumentStatusTotals {
  return {
    pending: 0,
    loading: 0,
    extracting: 0,
    paused: 0,
    ready: 0,
    failed: 0,
  };
}

function errorCheck(
  name: DoctorCheck["name"],
  error: unknown,
  fallbackHint?: string,
): DoctorCheck {
  const cliError = toCliError(error);
  const hint = cliError.hint ?? fallbackHint;
  return {
    name,
    status: "fail",
    code: cliError.code,
    detail: cliError.message,
    ...(hint ? { hint } : {}),
  };
}

function skippedCheck(name: DoctorCheck["name"], reason: string): DoctorCheck {
  return {
    name,
    status: "warn",
    code: "CHECK_SKIPPED",
    detail: reason,
  };
}

function overallStatus(checks: DoctorCheck[]): CheckStatus {
  if (checks.some((check) => check.status === "fail")) {
    return "fail";
  }
  if (checks.some((check) => check.status === "warn")) {
    return "warn";
  }
  return "pass";
}

function documentDetail(total: number, statuses: DocumentStatusTotals): string {
  const displayOrder = [
    "ready",
    "pending",
    "loading",
    "extracting",
    "pausing",
    "paused",
    "failed",
    "deleting",
    "delete_failed",
  ] as const;
  const parts = displayOrder
    .filter((status) => (statuses[status] ?? 0) > 0)
    .map((status) => `${statuses[status]} ${status}`);
  return `${total} ${total === 1 ? "document" : "documents"}${
    parts.length ? `: ${parts.join(", ")}` : ""
  }`;
}

export async function runDoctor(
  client: DoctorClient,
  input: { url: string; profileName?: string; loginHint?: string },
): Promise<DoctorReport> {
  const checks: DoctorCheck[] = [];
  let sagVersion: string | undefined;
  let authenticated = false;
  let sources: SagSource[] | undefined;
  const documentStatuses = emptyDocumentStatuses();
  let documentCount = 0;

  try {
    const root = await client.root();
    sagVersion = root.version;
    checks.push({
      name: "service", status: "pass", code: "SAG_REACHABLE",
      detail: root.name + " " + root.version,
    });
  } catch (error) {
    checks.push(errorCheck("service", error));
  }

  try {
    const ready = await client.ready();
    if (!ready.db || ready.status !== "ready") {
      checks.push({
        name: "readiness",
        status: "fail",
        code: "SERVICE_NOT_READY",
        detail: "SAG database is not ready",
        hint: "Check SAG API and database logs.",
      });
    } else {
      checks.push({
        name: "readiness",
        status: "pass",
        code: "SAG_READY",
        detail: "Database is ready",
      });
    }
  } catch (error) {
    checks.push(errorCheck("readiness", error));
  }

  try {
    const user = await client.me();
    authenticated = true;
    checks.push({
      name: "authentication",
      status: "pass",
      code: "AUTH_VALID",
      detail: `${user.name} <${user.email}>`,
    });
  } catch (error) {
    const check = errorCheck("authentication", error, "Run `aimkb auth login` or set SAG_TOKEN.");
    if (input.loginHint) check.hint = input.loginHint;
    checks.push(check);
  }

  if (!authenticated) {
    const reason = "Skipped because authentication failed";
    checks.push(skippedCheck("sources", reason));
    checks.push(skippedCheck("documents", reason));
  } else {
    try {
      sources = await client.listSources();
      checks.push({
        name: "sources",
        status: sources.length ? "pass" : "warn",
        code: sources.length ? "SOURCES_AVAILABLE" : "NO_SOURCES",
        detail: `${sources.length} ${sources.length === 1 ? "source" : "sources"}`,
        ...(!sources.length
          ? { hint: "Create and populate a knowledge source in SAG." }
          : {}),
      });
    } catch (error) {
      checks.push(errorCheck("sources", error));
    }

    if (!sources) {
      checks.push(
        skippedCheck("documents", "Skipped because sources could not be listed"),
      );
    } else {
      try {
        const documents = (
          await Promise.all(sources.map((source) => client.listDocuments(source.id)))
        ).flat();
        documentCount = documents.length;
        for (const document of documents) {
          documentStatuses[document.status] =
            (documentStatuses[document.status] ?? 0) + 1;
        }
        const unready = documents.find((document) => document.status !== "ready");
        checks.push({
          name: "documents",
          status: unready || !documents.length ? "warn" : "pass",
          code: !documents.length
            ? "NO_DOCUMENTS"
            : unready
              ? "DOCUMENTS_PROCESSING"
              : "DOCUMENTS_READY",
          detail: documentDetail(documentCount, documentStatuses),
          ...(unready
            ? {
                hint: `Run \`aimkb document status --source ${unready.source_id}\` for details.`,
              }
            : {}),
        });
      } catch (error) {
        checks.push(errorCheck("documents", error));
      }
    }
  }

  return {
    status: overallStatus(checks),
    url: input.url,
    ...(input.profileName ? { profileName: input.profileName } : {}),
    ...(sagVersion ? { sagVersion } : {}),
    checks,
    summary: {
      sources: sources?.length ?? 0,
      documents: documentCount,
      documentStatuses,
    },
  };
}
