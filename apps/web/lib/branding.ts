import webPackage from "@/package.json";
import editionIcon from "edition-icon.png";

export const PRODUCT_VERSION = webPackage.version;
export const AIM_DESKTOP = process.env.NEXT_PUBLIC_AIM_DESKTOP === "1";
export const PRODUCT_ICON = process.env.NEXT_PUBLIC_AIM_CUSTOM_ICON === "1"
  ? editionIcon.src : "/shanghuo-emblem.png";
// The unscoped API keeps its original agent, even when the UI title changes.
export const DEFAULT_AGENT_NAME =
  (process.env.NEXT_PUBLIC_AIM_EDITION && process.env.NEXT_PUBLIC_AIM_PRODUCT) || "AIDesigner";
export const DEFAULT_AGENT_AVATAR = "AI";
