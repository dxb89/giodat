// Fail fast with a useful message when the stack isn't up, instead of 20
// tests each timing out on page.goto.
const WEB_URL = process.env.WEB_URL ?? "http://localhost:3001";
const API_URL = process.env.E2E_API_URL ?? "http://localhost:8000";

async function reachable(url: string): Promise<string | null> {
  try {
    const res = await fetch(url, { redirect: "manual", signal: AbortSignal.timeout(5_000) });
    return res.status < 500 ? null : `HTTP ${res.status}`;
  } catch (err) {
    return err instanceof Error ? err.message : String(err);
  }
}

export default async function globalSetup(): Promise<void> {
  const problems = (
    await Promise.all([
      reachable(`${API_URL}/healthz`).then((e) => (e ? `API ${API_URL}/healthz: ${e}` : null)),
      reachable(`${WEB_URL}/login`).then((e) => (e ? `web app ${WEB_URL}/login: ${e}` : null)),
    ])
  ).filter(Boolean);
  if (problems.length) {
    throw new Error(
      `The stack isn't reachable:\n  ${problems.join("\n  ")}\n` +
        "Start it from the repo root with `docker compose up -d --build` (first start: ClamAV needs a few minutes), " +
        "or point WEB_URL / E2E_API_URL at a running deployment with dev login enabled.",
    );
  }
}
