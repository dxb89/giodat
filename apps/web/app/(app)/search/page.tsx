import Link from "next/link";

import { Highlight } from "@/components/Highlight";
import { ErrorNotice } from "@/components/ui";
import { tryApi } from "@/lib/api";
import { first } from "@searchsvc/shared/format";
import { ApiError } from "@searchsvc/shared/http";
import type { Facet, SearchResponse } from "@searchsvc/shared/types";

type Props = { searchParams: Promise<Record<string, string | string[] | undefined>> };

function facetHref(params: Record<string, string>, key: string, value: string): string {
  const next = { ...params, [key]: params[key] === value ? "" : value };
  return `/search?${new URLSearchParams(Object.entries(next).filter(([, v]) => v)).toString()}`;
}

export default async function SearchPage({ searchParams }: Props) {
  const p = await searchParams;
  const params = {
    q: first(p.q) ?? "", types: first(p.types) ?? "", scope: first(p.scope) ?? "", owner: first(p.owner) ?? "",
    after: first(p.after) ?? "", before: first(p.before) ?? "",
  };
  const res = params.q
    ? await tryApi<SearchResponse>("/v1/search", { query: { ...params, facets: true, k: 20, cursor: first(p.cursor) } })
    : null;
  // filters/facet links leave `cursor` out, so changing the search starts again at page one
  const nextHref = res && !(res instanceof ApiError) && res.next_cursor
    ? `/search?${new URLSearchParams({ ...Object.fromEntries(Object.entries(params).filter(([, v]) => v)), cursor: res.next_cursor }).toString()}`
    : null;

  return (
    <>
      <h1>Search</h1>
      <form className="filters search-form" method="get">
        <input name="q" placeholder="Search your documents" defaultValue={params.q} maxLength={512} autoFocus />
        <select name="scope" defaultValue={params.scope} aria-label="Scope">
          <option value="">Everything</option>
          <option value="mine">My files</option>
          <option value="shared">Shared with me</option>
        </select>
        <label className="small">From <input type="date" name="after" defaultValue={params.after} /></label>
        <label className="small">Before <input type="date" name="before" defaultValue={params.before} /></label>
        {params.types ? <input type="hidden" name="types" value={params.types} /> : null}
        {params.owner ? <input type="hidden" name="owner" value={params.owner} /> : null}
        <button className="primary">Search</button>
      </form>

      {res instanceof ApiError ? <ErrorNotice error={res} /> : null}
      {res && !(res instanceof ApiError) ? (
        <div className="search-layout">
          <aside className="facets">
            <FacetGroup title="Type" facets={res.facets?.type ?? []} param="types" params={params} />
            <FacetGroup title="Owner" facets={res.facets?.owner ?? []} param="owner" params={params} />
          </aside>
          <section>
            {res.results.length === 0 ? <p className="muted">No matches. Try other words or fewer filters.</p> : null}
            <ol className="results">
              {res.results.map((r) => (
                <li key={r.file_id} className="card">
                  <Link href={`/files/${r.file_id}${r.page ? `?page=${r.page}` : ""}`} className="result-title">
                    {r.filename}
                  </Link>
                  <span className="muted small">
                    {" "}· {r.type}{r.page ? ` · page ${r.page}` : ""}{r.shared ? ` · shared by ${r.owner_name ?? r.owner_id}` : ""}
                  </span>
                  <p className="snippet"><Highlight text={r.snippet} /></p>
                </li>
              ))}
            </ol>
            {nextHref ? <Link href={nextHref} className="pager">More results →</Link> : null}
            <p className="muted small">
              Not finding it? <Link href="/ask">Ask a question</Link> instead.
            </p>
          </section>
        </div>
      ) : null}
    </>
  );
}

function FacetGroup({ title, facets, param, params }: {
  title: string; facets: Facet[]; param: "types" | "owner"; params: Record<string, string>;
}) {
  if (facets.length === 0) return null;
  return (
    <div className="facet">
      <h3>{title}</h3>
      <ul>
        {facets.map((f) => (
          <li key={f.value}>
            <Link href={facetHref(params, param, f.value)} className={params[param] === f.value ? "active" : undefined}>
              {f.name ?? f.value}
            </Link>{" "}
            <span className="muted small" title={f.approximate ? "Estimated" : undefined}>
              {f.approximate ? "~" : ""}{f.count}
            </span>
          </li>
        ))}
      </ul>
    </div>
  );
}
