"use client";

import * as React from "react";
import { FlaskConical } from "lucide-react";
import { useTranslations } from "next-intl";

import { SettingsRow } from "@/components/features/settings-section";
import { Button } from "@/components/ui/button";
import { Field, FieldDescription, FieldLabel } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Spinner } from "@/components/ui/spinner";
import { ApiError, testJevModelConfig } from "@/lib/api";
import { getSearchStrategiesDisabled } from "@/lib/retrieval-config";
import type { Capabilities, ModelConfig, ModelConfigPatch } from "@/lib/types";

const JEV_DEFAULT_MODEL = "jev-latest";
const JEV_ENDPOINTS = {
  "302": "https://api.302.ai/typesafeai/v1/systemone",
  official: "https://api.typesafe.ai/v1/systemone",
} as const;
type JevProvider = keyof typeof JEV_ENDPOINTS | "custom";
type SavedJevDraft = {
  endpoint: string;
  model: string;
  timeout: number;
  failurePolicy: ModelConfig["jev_failure_policy"];
};

function providerForEndpoint(endpoint: string): JevProvider {
  if (!endpoint.trim() || endpoint.trim() === JEV_ENDPOINTS["302"]) return "302";
  if (endpoint.trim() === JEV_ENDPOINTS.official) return "official";
  return "custom";
}

export function useJevConfig({
  capabilities, storageName, saving, strategy, savedStrategy,
}: {
  capabilities: Capabilities | null;
  storageName: string | null;
  saving: boolean;
  strategy: ModelConfig["search_strategy"];
  savedStrategy: ModelConfig["search_strategy"] | null;
}) {
  const t = useTranslations("KnowledgeConfig");
  const strategies = useTranslations("SearchStrategies");
  const [jevProvider, setJevProvider] = React.useState<JevProvider>("302");
  const [jevEndpoint, setJevEndpoint] = React.useState<string>(JEV_ENDPOINTS["302"]);
  const [savedJevEndpoint, setSavedJevEndpoint] = React.useState("");
  const [jevModel, setJevModel] = React.useState(JEV_DEFAULT_MODEL);
  const [jevKey, setJevKey] = React.useState("");
  const [jevKeySet, setJevKeySet] = React.useState(false);
  const [jevTimeout, setJevTimeout] = React.useState(30);
  const [jevFailurePolicy, setJevFailurePolicy] =
    React.useState<ModelConfig["jev_failure_policy"]>("error");
  const [savedJevDraft, setSavedJevDraft] = React.useState<SavedJevDraft | null>(null);
  const [testingJev, setTestingJev] = React.useState(false);
  const [jevTestResult, setJevTestResult] = React.useState<{ ok: boolean; message: string } | null>(null);
  let validEndpoint = false;
  try {
    const url = new URL(jevEndpoint.trim());
    validEndpoint = ["http:", "https:"].includes(url.protocol) && !url.username && !url.password;
  } catch { /* An empty or incomplete draft cannot enable JEV. */ }
  const jevDraftReady = validEndpoint && Boolean(jevModel.trim());
  const disabledStrategies = getSearchStrategiesDisabled(capabilities, strategies, jevDraftReady);
  const jevStorageUnsupported = disabledStrategies.multi_jev?.reason === "vector_provider_lacks_lexical";
  const jevUnsupported = jevStorageUnsupported || disabledStrategies.multi_jev?.reason === "unsupported_backend";
  const invalidJevDraft = !jevUnsupported && (
    (Boolean(jevEndpoint.trim()) && !jevDraftReady)
    || !jevModel.trim()
    || !Number.isFinite(jevTimeout) || jevTimeout < 0.1 || jevTimeout > 120
    || (strategy === "multi_jev" && !jevDraftReady)
  );

  const hydrate = React.useCallback((config: ModelConfig) => {
    const endpoint = config.jev_endpoint?.trim() || JEV_ENDPOINTS["302"];
    const model = config.jev_model?.trim() || JEV_DEFAULT_MODEL;
    const timeout = config.jev_ranking_timeout_seconds ?? 30;
    const failurePolicy = config.jev_failure_policy ?? "error";
    setJevProvider(providerForEndpoint(config.jev_endpoint ?? ""));
    setJevEndpoint(endpoint);
    setSavedJevEndpoint(config.jev_endpoint ?? "");
    setJevModel(model);
    setJevKey("");
    setJevKeySet(config.jev_api_key_set ?? false);
    setJevTimeout(timeout);
    setJevFailurePolicy(failurePolicy);
    // Display defaults are a preview; only edits or explicitly enabling JEV save them.
    setSavedJevDraft({ endpoint, model, timeout, failurePolicy });
    setJevTestResult(null);
  }, []);

  function selectJevProvider(provider: JevProvider) {
    setJevProvider(provider);
    setJevTestResult(null);
    if (provider === "custom") return;
    const endpoint = JEV_ENDPOINTS[provider];
    if (endpoint !== jevEndpoint.trim()) setJevKey("");
    setJevEndpoint(endpoint);
    setJevModel(JEV_DEFAULT_MODEL);
  }

  function jevPatch(): ModelConfigPatch {
    return {
      jev_endpoint: jevEndpoint.trim() || null,
      jev_model: jevModel.trim(),
      jev_ranking_timeout_seconds: jevTimeout,
      jev_failure_policy: jevFailurePolicy,
      ...(jevKey.trim() ? { jev_api_key: jevKey.trim() } : {}),
    };
  }

  async function testJev() {
    setTestingJev(true);
    setJevTestResult(null);
    try {
      setJevTestResult(await testJevModelConfig(jevPatch()));
    } catch (error) {
      setJevTestResult({ ok: false, message: error instanceof ApiError ? error.message : t("jevTestFailed") });
    } finally {
      setTestingJev(false);
    }
  }

  const jevChanged = savedJevDraft !== null && (
    jevEndpoint.trim() !== savedJevDraft.endpoint
    || jevModel.trim() !== savedJevDraft.model
    || jevTimeout !== savedJevDraft.timeout
    || jevFailurePolicy !== savedJevDraft.failurePolicy
    || Boolean(jevKey.trim())
    || (strategy === "multi_jev" && savedStrategy !== "multi_jev")
  );

  return {
    hydrate,
    disabledStrategies,
    blocked: testingJev || invalidJevDraft,
    patch: !jevUnsupported && jevChanged ? jevPatch() : {},
    languageNote: t("jevLanguageNote"),
    row: (
      <SettingsRow title={t("jevTitle")} description={jevStorageUnsupported
        ? t("jevStorageUnavailable", { provider: storageName ?? "" })
        : t("jevDescription")}>
        {jevStorageUnsupported ? (
          <div className="space-y-2 text-sm leading-6 text-muted-foreground">
            <p>{savedStrategy === "multi_jev"
              ? t("jevStorageSelectCompatible", { strategy: strategies("vectorLabel") })
              : t("jevStorageUnchanged")}</p>
            <p>{t("jevStorageNoChanges")}</p>
          </div>
        ) : (
          <>
            <fieldset disabled={jevUnsupported || saving || testingJev} className="grid min-w-0 gap-4 sm:grid-cols-2">
              <Field className="sm:col-span-2">
                <FieldLabel htmlFor="kb-jev-provider">{t("jevProvider")}</FieldLabel>
                <Select value={jevProvider} onValueChange={(value) => selectJevProvider(value as JevProvider)}>
                  <SelectTrigger id="kb-jev-provider"><SelectValue /></SelectTrigger>
                  <SelectContent>
                    <SelectItem value="302">302.AI</SelectItem>
                    <SelectItem value="official">{t("jevProviderOfficial")}</SelectItem>
                    <SelectItem value="custom">{t("jevProviderCustom")}</SelectItem>
                  </SelectContent>
                </Select>
                <FieldDescription>{t("jevProviderDescription")}</FieldDescription>
              </Field>
              <Field className="sm:col-span-2">
                <FieldLabel htmlFor="kb-jev-endpoint">{t("jevEndpoint")}</FieldLabel>
                <Input id="kb-jev-endpoint" type="url" placeholder="https://…" value={jevEndpoint}
                  readOnly={jevProvider !== "custom"}
                  onChange={(event) => { setJevEndpoint(event.target.value); setJevKey(""); setJevTestResult(null); }} />
                <FieldDescription>{t("jevEndpointDescription")}</FieldDescription>
              </Field>
              <Field>
                <FieldLabel htmlFor="kb-jev-model">{t("jevModel")}</FieldLabel>
                <Input id="kb-jev-model" value={jevModel}
                  onChange={(event) => { setJevModel(event.target.value); setJevTestResult(null); }} />
                <FieldDescription>{t("jevModelDescription")}</FieldDescription>
              </Field>
              <Field>
                <FieldLabel htmlFor="kb-jev-api-key">{t("jevKey")}</FieldLabel>
                <Input id="kb-jev-api-key" type="password" autoComplete="new-password" value={jevKey}
                  placeholder={jevKeySet && jevEndpoint.trim() === savedJevEndpoint ? t("jevKeyConfigured")
                    : jevProvider === "custom" ? t("jevKeyOptional")
                      : t("jevKeyProviderPlaceholder", { provider: jevProvider === "302" ? "302.AI" : "TypeSafe" })}
                  onChange={(event) => { setJevKey(event.target.value); setJevTestResult(null); }} />
                {jevProvider !== "custom" && <FieldDescription>{t("jevKeyProviderDescription", { provider: jevProvider === "302" ? "302.AI" : "TypeSafe" })}</FieldDescription>}
                <FieldDescription>{t("jevKeyDescription")}</FieldDescription>
              </Field>
              <Field>
                <FieldLabel htmlFor="kb-jev-timeout">{t("jevTimeout")}</FieldLabel>
                <Input id="kb-jev-timeout" type="number" min={0.1} max={120} step={0.1} value={jevTimeout}
                  onChange={(event) => { setJevTimeout(Number(event.target.value)); setJevTestResult(null); }} />
                <FieldDescription>{t("jevTimeoutDescription")}</FieldDescription>
              </Field>
              <Field>
                <FieldLabel htmlFor="kb-jev-failure-policy">{t("jevFailurePolicy")}</FieldLabel>
                <Select value={jevFailurePolicy} onValueChange={(value) => {
                  setJevFailurePolicy(value as ModelConfig["jev_failure_policy"]); setJevTestResult(null);
                }}>
                  <SelectTrigger id="kb-jev-failure-policy"><SelectValue /></SelectTrigger>
                  <SelectContent>
                    <SelectItem value="error">{t("jevError")}</SelectItem>
                    <SelectItem value="fallback_to_score">{t("jevFallback")}</SelectItem>
                  </SelectContent>
                </Select>
              </Field>
            </fieldset>
            {jevUnsupported && <p className="text-sm text-muted-foreground">{strategies("unsupportedBackend")}</p>}
            {invalidJevDraft && <p role="alert" className="text-sm text-destructive">{t("jevInvalidDraft")}</p>}
            <div className="mt-3 flex flex-wrap items-center gap-3">
              <Button type="button" variant="outline" size="sm" onClick={() => void testJev()}
                disabled={jevUnsupported || !jevDraftReady || invalidJevDraft || saving || testingJev}>
                {testingJev ? <Spinner /> : <FlaskConical />}
                {testingJev ? t("jevTesting") : t("jevTest")}
              </Button>
              {jevTestResult && <p role={jevTestResult.ok ? "status" : "alert"}
                className={jevTestResult.ok ? "text-sm text-muted-foreground" : "text-sm text-destructive"}>{jevTestResult.message}</p>}
            </div>
          </>
        )}
      </SettingsRow>
    ),
  };
}
