import { registerPersonalWrites } from "./writes.js";
import type { Profile } from "../profile/schema.js";
import { toPersonalCliError, type SagClient } from "../knowledge/client.js";
import { loginLocalProfile, usesLocalProfile } from "../knowledge/local-write.js";
import { Option, type Command } from "commander";

import { CliError, exitCodes } from "../../../shared/cli/errors.js";
import { success } from "../../../shared/cli/result.js";
import { renderJson } from "../../../shared/output/json.js";
import { login, logout, status } from "../authentication/auth.js";
import { queryCapabilities } from "../diagnostics/capabilities.js";
import { runDoctor } from "../diagnostics/doctor.js";
import { renderPersonalHuman, type SearchDisplayOptions } from "../human.js";
import { documentStatus, getDocument, listDocuments, selectDocumentSource } from "../knowledge/document.js";
import { milliseconds } from "../knowledge/jobs.js";
import { getEntityContext, grep, outline, read } from "../knowledge/operations.js";
import { pcdFilters, pcdGroups, searchPcd } from "../knowledge/pcd.js";
import { selectedEdition } from "../profile/discovery.js";
import { readImage } from "../knowledge/read-image.js";
import { MAX_IMAGE_MIB } from "../knowledge/local-api.js";
import {
  DEFAULT_MAX_READ_CHARS, parseChunkRequest, readChunk, type ChunkOptions,
} from "../knowledge/read-chunk.js";
import {
  MAX_SEARCH_TOP_K,
  parseSearchTopK,
  searchKnowledge,
  editionSearchStrategies,
  type SearchStrategy,
} from "../knowledge/search.js";
import { getSource, listSources, sourceStatus } from "../knowledge/source.js";
import { createRuntimeContext, loginHint } from "../runtime-context.js";
import type { PersonalSagRuntime } from "../runtime.js";

interface GlobalOptions {
  json?: boolean;
  output?: "human" | "ndjson";
  quiet?: boolean;
  yes?: boolean;
  profile?: string;
  url?: string;
}

function commandOptions(program: Command): GlobalOptions {
  return program.opts<GlobalOptions>();
}

function emit(
  program: Command,
  runtime: PersonalSagRuntime,
  data: unknown,
  searchDisplay?: SearchDisplayOptions,
): void {
  const options = commandOptions(program);
  if (options.output === "ndjson") {
    runtime.writeNdjson(data);
    return;
  }
  runtime.writeStdout(
    options.json
      ? renderJson(success(data))
      : renderPersonalHuman(data, options.quiet ?? false, searchDisplay, options),
  );
}

async function personalContext(
  program: Command,
  runtime: PersonalSagRuntime,
  purpose?: "login" | "status" | "logout" | "doctor",
  verificationUri?: string,
) {
  const options = commandOptions(program);
  return createRuntimeContext<SagClient>({
    purpose,
    verificationUri,
    options: {
      ...(options.url !== undefined ? { url: options.url } : {}),
      ...(options.profile !== undefined ? { profile: options.profile } : {}),
    },
    environment: runtime.environment,
    configStore: runtime.configStore,
    credentialStore: runtime.credentialStore,
    createClient: runtime.createClient,
  });
}

function positiveInteger(flag: string, max = Number.MAX_SAFE_INTEGER) {
  return (value: string) => {
    const parsed = Number(value);
    if (!/^\d+$/u.test(value) || !Number.isSafeInteger(parsed) || parsed < 1 || parsed > max) {
      throw new CliError("INVALID_ARGUMENT", `${flag} must be an integer between 1 and ${max}`, {
        exitCode: exitCodes.invalidArgument,
      });
    }
    return parsed;
  };
}

function addProfileCommands(
  program: Command,
  runtime: PersonalSagRuntime,
): void {
  const profile = program
    .command("profile")
    .description("Manage connection profiles");
  profile
    .command("add")
    .argument("<name>")
    .argument("<url>")
    .addOption(new Option("--deployment <deployment>").choices(["standard", "fnos"]))
    .addOption(new Option("--auth-mode <mode>").choices(["legacy", "device"]))
    .option("--api-prefix <path>", "Full API prefix including /client/v1/api")
    .addOption(new Option("--credential-store <store>").choices(["keychain", "file"]))
    .option("--session-file <path>", "Explicit absolute headless session file")
    .option(
      "--web-url <url>",
      "Explicit browser approval URL if the server cannot advertise one",
    )
    .option(
      "--timeout <milliseconds>",
      "Connection request budget",
      milliseconds,
      15000,
    )
    .option(
      "--retrieval-timeout <milliseconds>",
      "Retrieval budget",
      milliseconds,
      60000,
    )
    .option(
      "--upload-timeout <milliseconds>",
      "Upload budget",
      milliseconds,
      120000,
    )
    .option(
      "--job-timeout <milliseconds>",
      "Job wait budget",
      milliseconds,
      300000,
    )
    .action(
      async (
        name: string,
        url: string,
        options: {
          deployment?: Profile["deployment"];
          authMode?: Profile["authMode"];
          apiPrefix?: string;
          credentialStore?: Profile["credentialStore"];
          sessionFile?: string;
          webUrl?: string;
          timeout: number;
          retrievalTimeout: number;
          uploadTimeout: number;
          jobTimeout: number;
        },
      ) => {
        emit(
          program,
          runtime,
          await runtime.configStore.addProfile(name, url, {
            ...(options.deployment ? { deployment: options.deployment } : {}),
            ...(options.authMode ? { authMode: options.authMode } : {}),
            ...(options.apiPrefix ? { apiBasePath: options.apiPrefix } : {}),
            ...(options.credentialStore
              ? { credentialStore: options.credentialStore }
              : {}),
            ...(options.sessionFile ? { sessionFile: options.sessionFile } : {}),
            ...(options.webUrl ? { webUrl: options.webUrl } : {}),
            timeouts: {
              connectionMs: options.timeout,
              retrievalMs: options.retrievalTimeout,
              uploadMs: options.uploadTimeout,
              jobWaitMs: options.jobTimeout,
            },
          }),
        );
      },
    );
  profile.command("list").action(async () => {
    emit(program, runtime, await runtime.configStore.listProfiles());
  });
  profile
    .command("use")
    .argument("<name>")
    .action(async (name: string) => {
      emit(program, runtime, await runtime.configStore.useProfile(name));
    });
  profile
    .command("show")
    .argument("[name]")
    .action(async (name?: string) => {
      emit(program, runtime, await runtime.configStore.getProfile(name));
    });
  profile
    .command("remove")
    .argument("<name>")
    .action(async (name: string) => {
      if (
        !commandOptions(program).yes &&
        !(await runtime.confirm(`Remove profile ${name}?`))
      ) {
        emit(program, runtime, { removed: null, cancelled: true });
        return;
      }
      await runtime.configStore.removeProfile(name);
      emit(program, runtime, { removed: name });
    });
}

function addAuthCommands(
  program: Command,
  runtime: PersonalSagRuntime,
): void {
  const auth = program.command("auth").description("Manage personal credentials");
  auth
    .command("login")
    .option("--name <name>", "Exact existing local user name (a different name may rename the local user)")
    .addOption(new Option("--web-url <url>", "Device approval page if the server does not advertise one")
      .hideHelp(runtime.environment.AIM_EDITION_ID !== undefined))
    .option(
      "--no-browser",
      "Show the browser approval URL and user code without opening a browser",
    )
    .option("--client-name <name>", "Device name shown during authorization", "AIM-KB CLI")
    .action(
      async (options: { name?: string; browser?: boolean; clientName: string; webUrl?: string }) => {
        const context = await personalContext(program, runtime, "login", options.webUrl);
        if (context.session) {
          if (options.name !== undefined)
            throw new CliError("INVALID_ARGUMENT", "Select the AIM-KB account in the browser for device login", {
              exitCode: exitCodes.invalidArgument,
            });
          if (
            context.connection.profile?.credentialStore !== "file" &&
            runtime.credentialStore.kind !== "keychain"
          )
            throw new CliError(
              "CONFIG_CONFLICT",
              "Device login requires a writable system credential store or an explicit file session store",
              {
                exitCode: exitCodes.configConflict,
                hint: "Use profile add --credential-store file --session-file <absolute-path> for headless automation.",
              },
            );
          try {
            const attempt = await context.session.beginAuthorization(
              options.clientName,
            );
            if (attempt.approvalRequired === false) {
              runtime.writeStderr(
                "Recovering the previously approved device session.\n",
              );
            } else {
              if (context.connection.edition && new URL(attempt.verificationUri).origin !== runtime.environment.SAG_CLIENT_WEB_URL)
                throw new CliError("CONFIG_CONFLICT", "The approval page belongs to a different Web origin", {
                  exitCode: exitCodes.configConflict,
                  hint: "Use the same edition and Web port as the running application.",
                });
              runtime.writeStderr(
                `Approve ${attempt.userCode} at ${attempt.verificationUri}\n`,
              );
              if (options.browser !== false)
                await runtime
                  .openBrowser(attempt.verificationUri)
                  .catch(() =>
                    runtime.writeStderr(
                      "Open the approval URL manually to continue.\n",
                    ),
                  );
            }
            const controller = new AbortController();
            const abort = () => controller.abort();
            process.once("SIGINT", abort);
            process.once("SIGTERM", abort);
            try {
              emit(
                program,
                runtime,
                await context.session.completeAuthorization(attempt, {
                  signal: controller.signal,
                }),
              );
            } finally {
              process.removeListener("SIGINT", abort);
              process.removeListener("SIGTERM", abort);
            }
          } catch (error) {
            throw toPersonalCliError(error);
          }
          return;
        }
        if (
          context.clientOptions.apiBasePath?.endsWith("/client/v1/api") &&
          !context.connection.environmentToken
        )
          throw new CliError(
            "INVALID_ARGUMENT",
            "Create a device profile before authorizing this client-v1 endpoint",
            { exitCode: exitCodes.invalidArgument },
          );
        if (context.connection.detectedMode === "local" && !options.name && !process.stdin.isTTY)
          throw new CliError("AUTH_REQUIRED", context.connection.edition ? loginHint(context.connection)
            : "Run aimkb auth login --name with the exact existing local user name.", {
            exitCode: exitCodes.authRequired,
          });
        emit(
          program,
          runtime,
          await login({
            credentialRef: context.credentialRef,
            ...(context.connection.environmentToken
              ? { environmentToken: context.connection.environmentToken }
              : {}),
            ...(options.name ? { name: options.name } : {}),
            promptName: runtime.promptName,
            authenticate: (name) => usesLocalProfile(context.connection)
              ? loginLocalProfile(context.connection, context.clientOptions, runtime.credentialStore.kind, name)
              : runtime
                .createClient({
                  origin: context.connection.url,
                  apiBasePath: context.clientOptions.apiBasePath ?? "/api/v1",
                })
                .login(name),
            validate: async (token) =>
              runtime.createClient({ ...context.clientOptions, token }).me(),
            store: runtime.credentialStore,
          }),
        );
      },
    );
  auth.command("status").action(async () => {
    const context = await personalContext(program, runtime, "status");
    const showStatus = <T extends { authenticated: boolean }>(result: T) => {
      const { detectedMode, edition, url } = context.connection;
      emit(program, runtime, detectedMode ? {
        ...result, url, mode: detectedMode,
        ...(edition ? { edition: edition.id, product: edition.web } : {}),
        ...(!result.authenticated ? { hint: loginHint(context.connection) } : {}),
      } : result);
    };
    if (context.session) {
      try {
        const saved = await context.session.status();
        if (!saved.authenticated) {
          showStatus(saved);
          return;
        }
        const remote = await context.session.session();
        showStatus({
          ...(await context.session.status()),
          user: remote.user,
        });
        return;
      } catch (error) {
        throw toPersonalCliError(error);
      }
    }
    showStatus(
      await status({
        credentialRef: context.credentialRef,
        ...(context.connection.environmentToken
          ? { environmentToken: context.connection.environmentToken }
          : {}),
        validate: async (token) =>
          runtime.createClient({ ...context.clientOptions, token }).me(),
        store: runtime.credentialStore,
      }),
    );
  });
  auth.command("logout").action(async () => {
    const context = await personalContext(program, runtime, "logout");
    if (context.connection.environmentToken) {
      emit(program, runtime, {
        authenticated: true,
        staticOverride: true,
        hint: "Unset SAG_TOKEN to stop using the static access override; saved authorization was retained.",
      });
      return;
    }
    if (context.session) {
      try {
        await context.session.revoke();
        emit(program, runtime, {
          authenticated: false,
          credentialRef: context.credentialRef,
        });
        return;
      } catch (error) {
        throw toPersonalCliError(error);
      }
    }
    emit(
      program,
      runtime,
      await logout({
        credentialRef: context.credentialRef,
        store: runtime.credentialStore,
      }),
    );
  });
}

// Commander consumes global --url even after a subcommand. Only for read-image
// separate the connection option before the verb from the resource after it.
// Leave normal global flags (including a trailing --json) with the root.
function separateImageUrl(root: Command, child: Command): void {
  if (child.name() !== "read-image") return;
  const argv = (root as Command & { rawArgs: string[] }).rawArgs;
  let afterCommand = false;
  let origin: string | undefined;
  let resource: string | undefined;
  for (let i = 2; i < argv.length; i++) {
    const arg = argv[i];
    if (arg === "--") break;
    if (arg === "--profile" || arg === "--output" || arg === "--dest") {
      i++;
    } else if (arg === "read-image") {
      afterCommand = true;
    } else if (arg === "--url" || arg.startsWith("--url=")) {
      const value = arg === "--url" ? argv[++i] : arg.slice(6);
      if (!value?.trim() || (afterCommand ? resource : origin) !== undefined) {
        throw new CliError("INVALID_ARGUMENT", "Expected one image --url after read-image", {
          exitCode: exitCodes.invalidArgument,
        });
      }
      if (afterCommand) resource = value;
      else origin = value;
    }
  }
  root.setOptionValue("url", origin);
  if (resource !== undefined) child.setOptionValueWithSource("url", resource, "cli");
}

function addKnowledgeCommands(
  program: Command,
  runtime: PersonalSagRuntime,
  edition: ReturnType<typeof selectedEdition>,
): void {
  program.command("doctor").action(async () => {
    const context = await personalContext(program, runtime, "doctor");
    if (context.connection.profile?.authMode === "device" || context.connection.detectedMode === "password") {
      const info = await context.client.clientInfo!();
      const current = await context.client.currentSession!();
      emit(program, runtime, {
        status: "pass",
        url: context.connection.url,
        protocol: info.protocol,
        deployment: info.deployment,
        serverId: info.server_id,
        user: current.user,
        session: { id: current.session_id, generation: current.generation },
        checks: [
          {
            name: "service",
            status: "pass",
            code: "CLIENT_V1",
            detail: "Client protocol available",
          },
          {
            name: "authentication",
            status: "pass",
            code: "SESSION_ACTIVE",
            detail: "Device session accepted",
          },
        ],
      });
      return;
    }
    emit(
      program,
      runtime,
      await runDoctor(
        context.client,
        {
          url: context.connection.url,
          ...(context.connection.edition ? { loginHint: loginHint(context.connection) } : {}),
          ...(context.connection.profileName
            ? { profileName: context.connection.profileName }
            : {}),
        },
      ),
    );
  });

  program
    .command("capabilities")
    .description("Show service capabilities, source counts and verified access")
    .action(async () => {
      const context = await personalContext(program, runtime);
      emit(program, runtime, await queryCapabilities(context));
    });

  const source = program.command("source").description("Inspect knowledge sources");
  source.command("list").action(async () => {
    const context = await personalContext(program, runtime);
    emit(program, runtime, await listSources(context.client));
  });
  source
    .command("get")
    .argument("<source-id>")
    .action(async (sourceId: string) => {
      const context = await personalContext(program, runtime);
      emit(program, runtime, await getSource(context.client, sourceId));
    });
  source
    .command("status")
    .argument("[source-id]")
    .action(async (sourceId: string | undefined) => {
      const context = await personalContext(program, runtime);
      emit(program, runtime, await sourceStatus(context.client, sourceId));
    });

  const document = program.command("document").description("Inspect documents");
  const sourceHelp = "Knowledge source ID (otherwise use the configured default or the only available source)";
  document
    .command("list")
    .option("--source <source-id>", sourceHelp)
    .action(async (options: { source?: string }) => {
      const context = await personalContext(program, runtime);
      const sourceId = await selectDocumentSource(context, options.source);
      emit(program, runtime, await listDocuments(context.client, sourceId));
    });
  document
    .command("get")
    .argument("<document-id>")
    .option("--source <source-id>", sourceHelp)
    .action(async (documentId: string, options: { source?: string }) => {
      const context = await personalContext(program, runtime);
      const sourceId = await selectDocumentSource(context, options.source, documentId);
      emit(program, runtime, await getDocument(context.client, sourceId, documentId));
    });
  document
    .command("status")
    .argument("[document-id]")
    .option("--source <source-id>", sourceHelp)
    .action(async (documentId: string | undefined, options: { source?: string }) => {
      const context = await personalContext(program, runtime);
      const sourceId = await selectDocumentSource(context, options.source, documentId);
      emit(program, runtime, await documentStatus(context.client, sourceId, documentId));
    });

  program
    .command("search")
    .argument("<query>")
    .option("--source <source-id...>")
    .option("--top-k <number>", `Maximum result count (1-${MAX_SEARCH_TOP_K})`, parseSearchTopK)
    .addOption(new Option("--strategy <strategy>").choices(editionSearchStrategies(edition)))
    .action(
      async (
        query: string,
        options: {
          source?: string[];
          topK?: number;
          strategy?: SearchStrategy;
        },
      ) => {
        // The SDK trims and deduplicates IDs, but drops an empty list and widens the search.
        if (options.source !== undefined && !options.source.some((id) => id.trim() !== "")) {
          throw new CliError("INVALID_ARGUMENT", "--source requires at least one non-blank source ID", {
            exitCode: exitCodes.invalidArgument,
          });
        }
        const context = await personalContext(program, runtime);
        emit(
          program,
          runtime,
          await searchKnowledge(context, query, {
            ...(options.source !== undefined ? { sourceIds: options.source } : {}),
            ...(options.topK !== undefined ? { topK: options.topK } : {}),
            ...(options.strategy ? { strategy: options.strategy } : {}),
          }),
          {
            topK: options.topK,
            origin: context.clientOptions.origin,
            apiBasePath: context.clientOptions.apiBasePath,
          },
        );
      },
    );
  program
    .command("outline")
    .argument("<document-id>")
    .requiredOption("--source <source-id>")
    .action(async (documentId: string, options: { source: string }) => {
      const context = await personalContext(program, runtime);
      emit(
        program,
        runtime,
        await outline(context.client, options.source, documentId),
      );
    });
  program
    .command("grep")
    .argument("<pattern>")
    .requiredOption("--source <source-id>")
    .option("--limit <number>", "Maximum result count (1-100)", positiveInteger("--limit", 100))
    .action(async (pattern: string, options: { source: string; limit?: number }) => {
      const context = await personalContext(program, runtime);
      emit(
        program,
        runtime,
        await grep(context.client, options.source, pattern, options.limit),
      );
    });
  program
    .command("read")
    .argument("<document-id>")
    .requiredOption("--source <source-id>")
    .option("--offset <number>", "Starting line (1-based)", positiveInteger("--offset"))
    .option("--limit <number>", "Lines to read (1-500)", positiveInteger("--limit", 500))
    .action(
      async (
        documentId: string,
        options: { source: string; offset?: number; limit?: number },
      ) => {
        const context = await personalContext(program, runtime);
        emit(
          program,
          runtime,
          await read(
            context.client,
            options.source,
            documentId,
            options.offset,
            options.limit,
          ),
        );
      },
    );
  program
    .command("read-chunk")
    .description("Read a search hit by --evidence-ref or by --source and --chunk")
    .option("--evidence-ref <reference>", "Local evidence reference returned by aimkb search")
    .option("--source <source-id>", "Knowledge source ID (requires --chunk)")
    .option("--chunk <chunk-id>", "Chunk ID (requires --source)")
    .option("--offset <number>", "Starting Unicode code point, zero-based (default 0)")
    .option("--max-chars <number>", "Page size in code points, capped by defaults.maxReadChars (default "
      + DEFAULT_MAX_READ_CHARS + ")")
    .action(async (options: ChunkOptions) => {
      const request = parseChunkRequest(options);
      const context = await personalContext(program, runtime);
      emit(program, runtime, await readChunk(context, request));
    });
  program.hook("preSubcommand", separateImageUrl);
  program
    .command("read-image")
    .description(`Save one original image (up to ${MAX_IMAGE_MIB} MiB).` +
      (runtime.environment.AIM_EDITION_ID === undefined ? " Place any service --url before read-image." : ""))
    .requiredOption("--url <image-url>", "Image URL from search or read-chunk")
    .requiredOption("--dest <file>", "New local file in an existing directory (no overwrite)")
    .action(async (options: { url: string; dest: string }) => {
      const context = await personalContext(program, runtime);
      emit(program, runtime, await readImage(context.clientOptions, options.url, options.dest));
    });
  program
    .command("get-entity")
    .argument("<name>")
    .requiredOption("--source <source-id>")
    .action(async (name: string, options: { source: string }) => {
      const context = await personalContext(program, runtime);
      emit(
        program,
        runtime,
        await getEntityContext(context.client, options.source, name),
      );
    });
}

export function registerPersonalSagCommands(
  program: Command,
  runtime: PersonalSagRuntime,
): void {
  const edition = selectedEdition(runtime.environment);
  if (edition) {
    program.description(edition.web);
    for (const flag of program.options) if (["--profile", "--url"].includes(flag.long ?? "")) flag.hideHelp();
  } else addProfileCommands(program, runtime);
  addAuthCommands(program, runtime);
  addKnowledgeCommands(program, runtime, edition);
  if (edition?.features.includes("pcd")) {
    program.command("pcd").description("Production control documents")
      .command("search [identifier]").description("Match complete identifiers and ordered layers on the same row")
      .option("--identifier <id>", "Document number. Put a positional number before --source or after --")
      .option("--source <source-id...>", "Consumes all following IDs. Mark filters with --identifier, --device or --ref")
      .option("--source-id <id>", "One literal source ID, repeat for number-like IDs. Device sessions require a source",
        (id: string, previous: string[] = []) => [...previous, id])
      .option("--fastener <id>").option("--device <id>").option("--drawing <id>")
      .option("--ref <id>", "Referenced identifier").option("--item <id>", "Control item")
      .option("--revision <id>").option("--row-no <number>", "First-page row number (1-999)")
      .addOption(new Option("--revision-mode <mode>").choices(["all", "current", "historical", "unknown"]))
      .option("--layer-count <number>", "Require exactly 2 or 3 layers")
      .option("--entry <material>").option("--entry-mm <mm>")
      .option("--middle <material>").option("--middle-mm <mm>")
      .option("--exit <material>").option("--exit-mm <mm>").option("--total-mm <mm>")
      .addOption(new Option("--group-by <unit>", "Page by document (default), row or distinct parameter").choices(pcdGroups))
      .option("--page-size <number>", "Results per page (1-100)").option("--offset <number>", "Previous next_offset")
      .action(async (identifier: string | undefined, options: Record<string, string | string[]>) => {
        const filters = pcdFilters(identifier, options);
        if (!filters.identifier && Array.isArray(options.source) && options.source.length > 1) {
          runtime.writeStderr("Using all values after --source as source IDs. Use --identifier, --device or --ref for filters.\n");
        }
        emit(program, runtime, await searchPcd(await personalContext(program, runtime), filters));
      });
  }
  registerPersonalWrites(program, runtime, {
    context: () => personalContext(program, runtime),
    emit: (value) => emit(program, runtime, value),
  });
}
