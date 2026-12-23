const SENSITIVE_KEYS = new Set([
  "authorization",
  "authorization_code",
  "confirmation_token",
  "confirmationtoken",
  "restart_confirmation",
  "restartconfirmation",
  "token",
  "access_token",
  "accesstoken",
  "refresh_token",
  "refreshtoken",
  "device_code",
  "devicecode",
  "exchange_ticket",
  "exchangeticket",
  "code_verifier",
  "codeverifier",
  "password",
  "secret",
  "secretkey",
  "secret_key",
  "ticket",
]);

const BEARER_TOKEN = /\bBearer\s+[^\s"',}\]]+/giu;

function redactString(value: string): string {
  return value.replace(BEARER_TOKEN, "Bearer [REDACTED]");
}

export function redact(value: unknown): unknown {
  if (typeof value === "string") {
    return redactString(value);
  }
  if (Array.isArray(value)) {
    return value.map((item) => redact(item));
  }
  if (value && typeof value === "object") {
    return Object.fromEntries(
      Object.entries(value).map(([key, item]) => {
        const normalizedKey = key.toLowerCase();
        return [key, SENSITIVE_KEYS.has(normalizedKey) ? "[REDACTED]" : redact(item)];
      }),
    );
  }
  return value;
}
