import { redirect } from "next/navigation";

import { devLogin, ssoLogin } from "@/app/actions";
import { auth, authProviders } from "@/auth";

type Props = { searchParams: Promise<Record<string, string | string[] | undefined>> };

export default async function LoginPage({ searchParams }: Props) {
  const session = await auth();
  const params = await searchParams;
  if (session?.accessToken && !params.expired) redirect("/");

  return (
    <main className="login">
      <h1>searchsvc admin</h1>
      {params.expired ? <p className="notice warn">Your session expired. Sign in again.</p> : null}

      {authProviders.oidc ? (
        <form action={ssoLogin}>
          <button className="primary">Sign in with single sign-on</button>
        </form>
      ) : null}

      {authProviders.dev ? (
        <form action={devLogin} className="card form-grid">
          <p className="notice warn">Development login: mints a token with the API&apos;s dev secret.</p>
          <label>
            User id
            <input name="user_id" defaultValue="root" pattern="[A-Za-z0-9_-]{1,64}" required />
          </label>
          <label>
            Tenant id
            <input name="tenant_id" defaultValue="acme" pattern="[A-Za-z0-9_-]{1,64}" required />
          </label>
          <label>
            Email
            <input name="email" type="email" defaultValue="root@acme.test" />
          </label>
          <fieldset>
            <legend>Roles</legend>
            <label className="inline">
              <input type="checkbox" name="roles" value="tenant_admin" defaultChecked /> tenant_admin
            </label>
            <label className="inline">
              <input type="checkbox" name="roles" value="platform_admin" /> platform_admin
            </label>
          </fieldset>
          <button className="primary">Sign in</button>
        </form>
      ) : null}

      {!authProviders.oidc && !authProviders.dev ? (
        <p className="notice error">No sign-in method configured. Set OIDC_ISSUER (or ALLOW_DEV_LOGIN for dev).</p>
      ) : null}
    </main>
  );
}
