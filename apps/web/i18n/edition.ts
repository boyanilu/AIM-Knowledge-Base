import { JEV_ENABLED, PCD_ENABLED } from "@/lib/edition";

type Messages = typeof import("../messages/zh-CN.json");

function retrievalMessages(messages: Record<string, string>) {
  if (JEV_ENABLED) return messages;
  return Object.fromEntries(Object.entries(messages).filter(
    ([key]) => !/^(?:jev|multiJev)/.test(key) && key !== "unsupportedBackend",
  ));
}

// Keep the imported locale untouched. Only send enabled feature copy to the browser.
export function editionMessages(messages: Messages) {
  const productName = process.env.NEXT_PUBLIC_AIM_PRODUCT;
  const slogan = process.env.NEXT_PUBLIC_AIM_SLOGAN;
  return {
    ...messages,
    Metadata: {
      ...messages.Metadata,
      productName: productName || messages.Metadata.productName,
      description: slogan || messages.Metadata.description,
    },
    Login: { ...messages.Login, hero: slogan || messages.Login.hero },
    KnowledgeConfig: retrievalMessages(messages.KnowledgeConfig),
    SearchStrategies: retrievalMessages(messages.SearchStrategies),
    RetrievalStatus: retrievalMessages(messages.RetrievalStatus),
    Pcd: PCD_ENABLED ? messages.Pcd : {},
    PcdDemo: PCD_ENABLED ? messages.PcdDemo : {},
    PcdProcess: PCD_ENABLED ? messages.PcdProcess : {},
    PcdGenerate: PCD_ENABLED ? messages.PcdGenerate : {},
    PcdInspection: PCD_ENABLED ? messages.PcdInspection : {},
    AgentActivity: {
      ...messages.AgentActivity,
      tools: {
        ...messages.AgentActivity.tools,
        searchPcd: PCD_ENABLED ? messages.AgentActivity.tools.searchPcd : "",
      },
    },
  };
}
