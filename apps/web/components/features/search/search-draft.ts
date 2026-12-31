import { createContext, type RefObject } from "react";
import type { SearchImageAttachment, SearchScope } from "./search-provider";

// Only unsent input can cross an edition recheck. Results, requests and
// credentials always belong to the verified workspace that produced them.
export interface SearchDraft {
  owner: string;
  route: string;
  query: string;
  imageAttachment: SearchImageAttachment | null;
  scoped: SearchScope[];
}

export const SearchDraftContext = createContext<RefObject<SearchDraft | null> | null>(null);
