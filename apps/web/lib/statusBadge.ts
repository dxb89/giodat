import { FAILED_SERVER, processingLabel, reasonMessage } from "@searchsvc/shared/upload";
import type { FileItem } from "@searchsvc/shared/types";

export type BadgeFile = Pick<FileItem, "status" | "reason_code" | "reason" | "current_version" | "version" | "delayed">;
export type Badge = { tone: "ok" | "error" | "busy"; text: string; title?: string };

/** A file's status badge (GLOSSARY "Ready"): a file is ready while it has a current version, whatever its
 *  newer version did. The row shows the latest version, so its state decides only what isn't covered by that. */
export function statusBadge(file: BadgeFile): Badge {
  if (file.status === "indexed") return { tone: "ok", text: "Ready" };
  if (file.status === "deleted") {
    // the latest version was canceled or deleted: a new version the user dropped (the file is still
    // ready), or the last try of a file with nothing usable. That one sits under the list's "Failed"
    // filter, but the badge says what happened ("Failed" in the glossary: the service couldn't finish)
    if (file.current_version) return { tone: "ok", text: "Ready" };
    return { tone: "error", text: file.reason_code === "canceled" ? "Canceled" : "Deleted",
      title: reasonMessage(file.reason_code, file.reason) };
  }
  if (FAILED_SERVER.has(file.status)) {
    // a failed *new version* doesn't make the file unusable
    return { tone: "error", text: file.current_version ? `v${file.version} failed` : "Failed",
      title: reasonMessage(file.reason_code, file.reason) };
  }
  return { tone: "busy", text: processingLabel(file.status, file.delayed ?? false) };
}
