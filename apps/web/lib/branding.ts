import webPackage from "@/package.json";

export const PRODUCT_VERSION = webPackage.version;
export const AIM_DESKTOP = process.env.NEXT_PUBLIC_AIM_DESKTOP === "1";
export const PRODUCT_ICON = AIM_DESKTOP ? "/aim-kb.png" : "/shanghuo-emblem.png";
export const DEFAULT_AGENT_NAME = "AIDesigner";
export const DEFAULT_AGENT_AVATAR = "AI";
