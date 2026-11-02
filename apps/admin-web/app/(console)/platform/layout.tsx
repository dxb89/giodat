import type { ReactNode } from "react";

import { ErrorNotice } from "@/components/ui";
import { tryApi } from "@/lib/api";
import { ApiError } from "@searchsvc/shared/http";
import type { Me } from "@searchsvc/shared/types";

// The tenant console's API has no platform routes (they'd 404), and /v1/me says so:
// show why instead of an HTTP error. The API still refuses on its own either way.
export default async function PlatformLayout({ children }: { children: ReactNode }) {
  const me = await tryApi<Me>("/v1/me");
  if (me instanceof ApiError) return <ErrorNotice error={me} />;
  if (!me.user.is_platform_admin) {
    return (
      <div className="notice warn">
        <strong>No access.</strong> The platform pages are for operators with the <code>platform_admin</code> role,
        on the operator console.
      </div>
    );
  }
  return children;
}
