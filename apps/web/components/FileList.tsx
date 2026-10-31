import Link from "next/link";

import { FileTable } from "@/components/ui";
import { tryApi } from "@/lib/api";
import { first } from "@searchsvc/shared/format";
import { ApiError } from "@searchsvc/shared/http";
import type { FileItem } from "@searchsvc/shared/types";

import { ErrorNotice } from "./ui";

type Params = Record<string, string | string[] | undefined>;

/** Server component: filterable, paginated list for /files and /shared. */
export async function FileList({ scope, params, base }: { scope: "mine" | "shared"; params: Params; base: string }) {
  const q = first(params.q) ?? "";
  const status = first(params.status) ?? "";
  const sort = first(params.sort) === "name" ? "name" : "updated";
  const page = await tryApi<{ files: FileItem[]; next_cursor: string | null }>("/v1/files", {
    query: { scope, q, status, sort, cursor: first(params.cursor), limit: 50 },
  });
  if (page instanceof ApiError) return <ErrorNotice error={page} />;
  const next = page.next_cursor
    ? `${base}?${new URLSearchParams({ q, status, sort, cursor: page.next_cursor }).toString()}`
    : null;
  return (
    <>
      <form className="filters" method="get">
        <input name="q" placeholder="Filter by name" defaultValue={q} maxLength={200} />
        <select name="status" defaultValue={status} aria-label="Status">
          <option value="">Any status</option>
          <option value="ready">Ready</option>
          <option value="processing">Processing</option>
          <option value="failed">Failed</option>
        </select>
        <select name="sort" defaultValue={sort} aria-label="Sort">
          <option value="updated">Recently updated</option>
          <option value="name">Name</option>
        </select>
        <button>Apply</button>
      </form>
      <FileTable files={page.files} showOwner={scope === "shared"} />
      {next ? <Link className="pager" href={next}>Next page →</Link> : null}
    </>
  );
}
