import { redirect } from "next/navigation";

import { devLogin, ssoLogin } from "@/app/actions";
import { auth, authProviders } from "@/auth";
import { first, safeNextPath } from "@searchsvc/shared/format";

type Props = { searchParams: Promise<Record<string, string | string[] | undefined>> };

export default async function LoginPage({ searchParams }: Props) {
  const session = await auth();
  const params = await searchParams;
  const next = safeNextPath(first(params.next));
  if (session?.accessToken && !params.expired) redirect(next);

  return (
    <main className="login">
      <h1>searchsvc</h1>
      <p className="muted">Upload, search and ask questions about your documents.</p>
      {params.expired ? <p className="notice warn">Your session expired. Sign in again.</p> : null}
      {authProviders.oidc ? (
        <form action={ssoLogin}>
          <input type="hidden" name="next" value={next} />
          <button className="primary">Sign in with single sign-on</button>
        </form>
      ) : null}
      {authProviders.dev ? (
        <form action={devLogin} className="card form-grid">
          <input type="hidden" name="next" value={next} />
          <p className="notice warn">Development login</p>
          <label>
            User id
            <input name="user_id" defaultValue="alice" pattern="[A-Za-z0-9_-]{1,64}" required />
          </label>
          <label>
            Organisation (tenant) id
            <input name="tenant_id" defaultValue="acme" pattern="[A-Za-z0-9_-]{1,64}" required />
          </label>
          <label>
            Name
            <input name="name" defaultValue="Alice" maxLength={100} />
          </label>
          <label>
            Email
            <input name="email" type="email" defaultValue="alice@acme.test" />
          </label>
          <button className="primary">Sign in</button>
        </form>
      ) : null}
    </main>
  );
}
