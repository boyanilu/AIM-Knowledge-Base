import { execFile } from "node:child_process";
import { promisify } from "node:util";
import { confirm, input } from "@inquirer/prompts";
import { Command, CommanderError, Option } from "commander";
import pkg from "../../package.json" with { type: "json" };
import { createCredentialStore } from "../products/sag-personal/authentication/credentials.js";
import { registerPersonalSagCommands } from "../products/sag-personal/commands/register.js";
import { SagClient } from "../products/sag-personal/knowledge/client.js";
import { defaultConfigPath } from "../products/sag-personal/profile/paths.js";
import { ConfigStore } from "../products/sag-personal/profile/store.js";
import { CliError, exitCodes, toCliError } from "../shared/cli/errors.js";
import { failure, success } from "../shared/cli/result.js";
import { renderJson } from "../shared/output/json.js";
import { renderNdjson } from "../shared/output/ndjson.js";
import { redact } from "../shared/output/redaction.js";

async function openBrowser(url: string) {
  if (!["https:", "http:"].includes(new URL(url).protocol)) throw new Error("Invalid approval URL");
  const windows = process.platform === "win32";
  const opener = windows ? "rundll32.exe" : process.platform === "darwin" ? "open" : "xdg-open";
  await promisify(execFile)(opener, windows ? ["url.dll,FileProtocolHandler", url] : [url], {
    windowsHide: true, timeout: 10_000,
  });
}

const { version } = pkg;
const stdout = (value: string) => { process.stdout.write(value); };
const stderr = (value: string) => { process.stderr.write(value); };
const program = new Command("aimkb")
  .description("Search and manage your personal knowledge in AIM-KB")
  .exitOverride()
  .showHelpAfterError()
  .option("--json", "Output a stable JSON envelope")
  .addOption(new Option("--output <format>", "Output format").choices(["human", "ndjson"]).conflicts("json"))
  .option("--quiet", "Output only essential values")
  .option("--profile <name>", "Use a saved connection profile")
  .option("--url <origin>", "Use a service origin without saving it")
  .option("--yes", "Confirm an operation only with explicit user approval");

function writeNdjson(data: unknown) {
  stdout(renderNdjson(program.args, success(data)));
}

program.command("version").action(() => {
  const { json, output } = program.opts();
  const data = { name: program.name(), version };
  if (output === "ndjson") writeNdjson(data);
  else stdout(json ? renderJson(success(data)) : data.name + " " + version + "\n");
});

async function main() {
  const args = process.argv.slice(2);
  // Commander may fail before it has parsed the output flags.
  const json = args.includes("--json");
  const ndjson = args.some((arg, i) =>
    arg === "--output=ndjson" || (arg === "--output" && args[i + 1] === "ndjson"));
  if (json || ndjson) program.configureOutput({ writeErr: () => {} });
  try {
    const { store, warning } = await createCredentialStore();
    if (warning) stderr("Warning: " + warning + "\n");
    registerPersonalSagCommands(program, {
      configStore: new ConfigStore(defaultConfigPath()),
      credentialStore: store,
      environment: process.env,
      createClient: options => new SagClient(options),
      openBrowser,
      promptName: () => input({ message: "AIM-KB user name" }, { output: process.stderr }),
      confirm: message => confirm({ message, default: false }, { output: process.stderr }),
      writeStdout: stdout,
      writeStderr: stderr,
      writeNdjson,
    });
    await program.parseAsync(process.argv);
    return exitCodes.success;
  } catch (error) {
    if (error instanceof CommanderError && error.exitCode === 0) return exitCodes.success;
    const cliError = error instanceof CommanderError
      ? new CliError("INVALID_ARGUMENT", error.message, { exitCode: exitCodes.invalidArgument })
      : toCliError(error);
    if (json) stdout(renderJson(failure(cliError)));
    else if (ndjson) stdout(renderNdjson(program.args, failure(cliError)));
    else {
      stderr("Error [" + cliError.code + "]: " + cliError.message + "\n");
      if (cliError.hint) stderr("Hint: " + cliError.hint + "\n");
      if (process.env.SAG_DEBUG === "1" && cliError.cause instanceof Error) {
        stderr(String(redact(cliError.cause.stack ?? cliError.cause.message)) + "\n");
      }
    }
    return cliError.exitCode;
  }
}

process.exitCode = await main();
