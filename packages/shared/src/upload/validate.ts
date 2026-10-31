// Client-side checks that mirror the API's rules, so users get instant feedback.
// The server re-validates everything; these are only for UX.

export const ALLOWED_TYPES: Record<string, string> = {
  ".pdf": "application/pdf",
  ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  ".txt": "text/plain",
  ".md": "text/markdown",
  ".markdown": "text/markdown",
};

export const ACCEPT_ATTRIBUTE = Object.keys(ALLOWED_TYPES).join(",");

export type FileLike = { name: string; size: number };

export type Validation = { ok: true; mime: string } | { ok: false; error: string };

export function extensionOf(name: string): string {
  const dot = name.lastIndexOf(".");
  return dot > 0 ? name.slice(dot).toLowerCase() : "";
}

export function validateFile(
  file: FileLike,
  limits: { maxBytes: number; remainingQuotaBytes?: number | null },
): Validation {
  const ext = extensionOf(file.name);
  const mime = ALLOWED_TYPES[ext];
  if (!mime) {
    const list = Object.keys(ALLOWED_TYPES).join(", ");
    return { ok: false, error: `This file type isn't supported. Allowed: ${list}.` };
  }
  if (file.size === 0) return { ok: false, error: "This file is empty." };
  if (file.size > limits.maxBytes) {
    return { ok: false, error: `This file is larger than the ${Math.floor(limits.maxBytes / 1e6)} MB limit.` };
  }
  if (limits.remainingQuotaBytes != null && file.size > limits.remainingQuotaBytes) {
    return { ok: false, error: "Your organisation doesn't have enough storage left for this file." };
  }
  return { ok: true, mime };
}

/** Stable identity of a local file across page reloads (for resuming). */
export function fingerprint(file: FileLike & { lastModified?: number }): string {
  return `${file.name}:${file.size}:${file.lastModified ?? 0}`;
}
