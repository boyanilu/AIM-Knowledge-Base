/** Wake open document details after a control action, including paused documents. */
export const DOCUMENT_CHANGED_EVENT = "sag:document-changed";

export function notifyDocumentChanged(sourceId: string, documentId: string) {
  window.dispatchEvent(new CustomEvent(DOCUMENT_CHANGED_EVENT, { detail: { sourceId, documentId } }));
}

/** Creating a source or publishing its first documents can create the shared indexes. */
export const SOURCE_PROVISIONED_EVENT = "sag:source-provisioned";

export function notifySourceProvisioned() {
  window.dispatchEvent(new Event(SOURCE_PROVISIONED_EVENT));
}
