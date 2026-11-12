// Response shapes of the Giodat admin API.
// Hand-written to match giodat/admin.py + usage.py; regenerate the full
// contract with `npm run gen:api` (writes lib/openapi.d.ts from the API's OpenAPI schema).

export type Tenant = {
  tenant_id: string;
  name: string;
  plan: string;
  status: "active" | "suspended";
  quota_bytes: number;
  used_bytes: number;
  used_pct: number | null;
  rate_multiplier: number;
  keep_versions: number;
  created_at: number;
  billing_customer_id?: string | null; // operators only
};

export type TenantStats = {
  files: number;
  versions: number;
  users_active: number;
  users_deactivated: number;
  storage_bytes: number;
};

export type TenantDetail = { tenant: Tenant; stats: TenantStats };

export type Account = {
  user_id: string;
  email: string | null;
  display_name: string;
  status: "active" | "deactivated";
  created_at: number;
  last_seen_at: number;
};

export type UsagePoint = {
  day: string;
  storage_bytes: number;
  files: number;
  versions: number;
  users: number;
  uploads: number;
  downloads: number;
  searches: number;
  asks: number;
  llm_tokens: number;
};

export type UsageSeries = {
  tenant_id: string | null;
  days: number;
  since: string;
  until: string;
  points: UsagePoint[];
  totals: Pick<UsagePoint, "uploads" | "downloads" | "searches" | "asks" | "llm_tokens">;
  latest: Pick<UsagePoint, "storage_bytes" | "files" | "versions" | "users">;
};

export type AuditEvent = {
  id: number;
  at: number;
  actor: string;
  action: string;
  file_id: string | null;
  details: Record<string, unknown>;
  trace_id: string | null;
};

export type Me = {
  user: { user_id: string; email: string | null; display_name: string; is_admin: boolean; is_platform_admin: boolean };
  tenant: { tenant_id: string; name: string; plan: string; quota_bytes: number; used_bytes: number };
};

export type Page<K extends string, T> = { [key in K]: T[] } & { next_cursor: string | null };

// ------------------------------------------------------------------ end-user app
export type FileItem = {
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
  uploaded_by: string;
  comment: string;
  created_at: number;
  updated_at: number;
  role: "owner" | "editor" | "viewer";
  owner_id?: string;
  shared?: boolean;
};

export type FileVersion = {
  version: number;
  status: string;
  current: boolean;
  filename: string;
  mime: string;
  size: number;
  sha256: string;
  uploaded_by: string;
  comment: string;
  reason: string | null;
  reason_code: string | null;
  created_at: number;
};

export type ShareEntry = {
  user_id: string;
  role: "viewer" | "editor";
  email: string | null;
  display_name: string;
  granted_by: string;
  created_at: number;
};

export type SearchResult = {
  file_id: string;
  filename: string;
  page: number | null;
  chunk_no: number | null;
  snippet: string;
  score: number;
  owner_id: string;
  owner_name?: string;
  shared: boolean;
  version: number;
  type: string;
};

/** `approximate`: the bucket was too big to access-check every file, so the count is estimated. */
export type Facet = { value: string; name?: string; count: number; approximate?: boolean };

export type SearchResponse = {
  query: string;
  mode: string;
  filters: { types: string[]; owner: string | null; scope: string; after: string | null; before: string | null };
  results: SearchResult[];
  /** null on the last page; pass back as `cursor` for the next one */
  next_cursor: string | null;
  facets?: { type: Facet[]; owner: Facet[] };
};

export type Citation = {
  n: number;
  file_id: string;
  filename: string;
  page: number | null;
  version: number;
  snippet: string;
};

export type AskResponse = {
  question: string;
  answer: string;
  citations: Citation[];
  grounded: boolean;
  model: string | null;
  /** Set when the model was busy or unavailable: the answer quotes the most relevant passages instead (GLOSSARY
   *  "Answer"). Optional: an older API doesn't send it. */
  degraded?: "busy" | "unavailable" | null;
};

// ---------------------------------------------------------------- billing (DESIGN_LOG 53)
export type AiTokens = Record<string, { input: number; output: number }>;

export type BillingAdjustment = {
  period: string;
  meter: string;
  amount: string;
  reason: string;
  actor_id?: string; // operators only
  created_at: number;
};

/** A period's meters: frozen once closed, so far until then. Quantities only: prices are the provider's. */
export type BillingPeriod = {
  period: string;
  closed: boolean;
  closed_at?: number;
  seats: number;
  seat_list: string[];
  storage_gb_months: string;
  ai_tokens: AiTokens;
  pushed?: boolean; // operators only
  adjustments: BillingAdjustment[];
};

export type BillingSummary = {
  period: string;
  closed: true;
  closed_at: number;
  seats: number;
  storage_gb_months: string;
  ai_tokens: AiTokens;
  pushed?: boolean; // operators only
};

export type BillingView = {
  tenant_id: string;
  period: BillingPeriod;
  closed_periods: BillingSummary[];
  billing_customer_id?: string | null;
};

export type BillingExport = { filename: string; csv: string };

export type BillingOverview = {
  period: string;
  tenants: ((BillingSummary | { period: string; closed: false }) & { tenant_id: string; linked: boolean })[];
};

