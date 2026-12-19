import { existsSync, readFileSync, renameSync, rmSync, writeFileSync } from "node:fs";
import path from "node:path";

// Store just one numeric port. The API separately enforces HTTP and literal IPv4 loopback.
export function localMineruPort(directory: string): number | null {
  const file = path.join(directory, "mineru-loopback-port");
  if (!existsSync(file)) return null;
  const value = readFileSync(file, "utf8");
  return /^[1-9]\d{3,4}$/.test(value) && isPort(Number(value)) ? Number(value) : null;
}

function isPort(value: unknown): value is number {
  return typeof value === "number" && Number.isInteger(value) && value >= 1024 && value <= 65535;
}

export function setLocalMineruPort(directory: string, port: unknown): void {
  const file = path.join(directory, "mineru-loopback-port");
  if (port === null) {
    rmSync(file, { force: true });
  } else {
    if (!isPort(port)) throw new Error("请输入 1024 到 65535 之间的端口号");
    const pending = file + ".tmp";
    writeFileSync(pending, String(port), { mode: 0o600 });
    renameSync(pending, file);
  }
}
