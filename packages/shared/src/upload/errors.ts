// User-facing messages for the API's machine-readable reason codes.
// Keep in sync with giodat.domain.ReasonCode. Localise by swapping this map.

export const REASON_MESSAGES: Record<string, string> = {
  malware: "This file was blocked because it contains malware.",
  type_mismatch: "The file's contents don't match its type (for example, a renamed file).",
  size_mismatch: "The upload was incomplete or changed while uploading. Try again.",
  checksum_mismatch: "The file was corrupted during upload. Try again.",
  too_large: "This file is larger than the upload limit.",
  archive_rejected: "This document is damaged, encrypted, or unsafe to open.",
  part_sizes: "The upload was incomplete. Try again.",
  extraction_failed: "We couldn't read this document. It may be damaged or password-protected.",
  too_many_pages: "This document has too many pages to process.",
  no_text: "We couldn't find any text in this document.",
  expired: "The upload wasn't finished in time. Try again.",
  canceled: "Upload canceled.",
  stuck: "Processing failed after several attempts. Try uploading again.",
  restore_failed: "Restoring this version failed. Try again.",
  pruned: "This old version was removed by your organisation's retention policy.",
  deleted: "This file was deleted.",
};

export function reasonMessage(code: string | null | undefined, fallback?: string | null): string {
  if (code && REASON_MESSAGES[code]) return REASON_MESSAGES[code];
  return fallback || "Something went wrong with this file.";
}

/** A file waiting in the pipeline longer than usual (the API's `delayed`: an outage or a long queue). */
export const DELAYED_MESSAGE = "Taking longer than usual: it will continue on its own";

/** Pipeline status -> what users see while a file is being processed. */
export function processingLabel(status: string, delayed = false): string {
  if (delayed && status !== "indexed") return DELAYED_MESSAGE;
  switch (status) {
    case "pending":
      return "Verifying…";
    case "uploaded":
      return "Scanning for threats…";
    case "scanned":
      return "Reading text…";
    case "extracted":
      return "Indexing…";
    case "indexed":
      return "Ready";
    default:
      return status;
  }
}
