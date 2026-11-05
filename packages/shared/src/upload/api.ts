// The slice of the searchsvc API the upload queue needs. The web app
// implements it with server actions (tokens stay server-side); tests fake it.
import { ApiError } from "../http.ts";

export type InitMeta = { filename: string; size: number; mime: string; sha256: string; comment?: string };

export type UploadInstructions =
  | { type: "single"; method: "POST"; url: string; fields: Record<string, string>; expires_at: number }
  | { type: "single"; method: "PUT"; url: string; headers: Record<string, string>; expires_at: number }
  | {
      type: "multipart";
      part_size: number;
      num_parts: number;
      parts: { n: number; url: string }[];
      expires_at: number;
    };

export type FileBody = {
  file_id: string;
  filename: string;
  mime: string;
  size: number;
  version: number;
  current_version: number | null;
  status: string;
  reason: string | null;
  reason_code: string | null;
  /** waiting in the pipeline longer than usual (older APIs don't send it) */
  delayed?: boolean;
  uploaded_by?: string;
  comment?: string;
  created_at?: number;
  updated_at?: number;
  role?: string;
  shared?: boolean;
  owner_id?: string;
  upload?: UploadInstructions;
  uploaded_parts?: number[];
  deduplicated?: boolean;
  unchanged?: boolean;
  verification?: string;
};

export interface UploadApi {
  init(meta: InitMeta, idempotencyKey: string): Promise<FileBody>;
  newVersion(fileId: string, meta: InitMeta, idempotencyKey: string, ifMatch?: number): Promise<FileBody>;
  status(fileId: string): Promise<FileBody>;
  batchStatus(ids: string[]): Promise<{ files: FileBody[]; missing: string[] }>;
  complete(fileId: string): Promise<FileBody>;
  cancel(fileId: string): Promise<unknown>;
}

/** Server actions can't throw rich errors to the browser (Next.js redacts
 *  them in production), so they return this and the client unwraps it. */
export type ActionResult<T> =
  | { ok: true; data: T }
  | { ok: false; status: number; code: string; message: string };

export function unwrap<T>(result: ActionResult<T>): T {
  if (result.ok) return result.data;
  throw new ApiError(result.status, result.code, result.message);
}

/** The user's login expired. Upload server actions return this instead of
 *  redirecting to the login page, which would navigate away and kill every
 *  upload in progress. Presigned storage URLs keep working meanwhile. */
export const SESSION_EXPIRED = "session_expired";

export function isSessionExpired(err: unknown): boolean {
  return err instanceof ApiError && (err.status === 401 || err.code === SESSION_EXPIRED);
}
