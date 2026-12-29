import { PCD_ENABLED } from "@/lib/edition";

type Messages = typeof import("../messages/zh-CN.json");

// Keep the imported locale untouched. Only send enabled search copy to the browser.
export function editionMessages(messages: Messages) {
  const productName = process.env.NEXT_PUBLIC_AIM_PRODUCT;
  const slogan = process.env.NEXT_PUBLIC_AIM_SLOGAN;
  const agent = process.env.NEXT_PUBLIC_AIM_AGENT;
  return {
    ...messages,
    Metadata: {
      ...messages.Metadata,
      productName: productName || messages.Metadata.productName,
      description: slogan || messages.Metadata.description,
    },
    AppSidebar: { ...messages.AppSidebar, brandTagline: agent || messages.AppSidebar.brandTagline },
    Login: { ...messages.Login, hero: slogan || messages.Login.hero },
    Pcd: PCD_ENABLED ? messages.Pcd : {},
    AgentActivity: {
      ...messages.AgentActivity,
      tools: {
        ...messages.AgentActivity.tools,
        searchPcd: PCD_ENABLED ? messages.AgentActivity.tools.searchPcd : "",
      },
    },
  };
}
