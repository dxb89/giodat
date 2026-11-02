"use client";

import Link from "next/link";
import { useEffect, useState } from "react";

import { AUTH_CHANNEL, SIGNED_IN_MESSAGE } from "@/lib/authChannel";

// Landing page for re-authenticating without leaving a page that has uploads
// in progress: the uploader opens /login?expired=1&next=/signed-in in a popup
// (or a tab, if popups are blocked); this tells it the new session cookie is
// in place, then closes itself.
export default function SignedIn() {
  const [closed, setClosed] = useState(true);
  useEffect(() => {
    const msg = { type: SIGNED_IN_MESSAGE };
    (window.opener as Window | null)?.postMessage(msg, window.location.origin);
    try {
      const ch = new BroadcastChannel(AUTH_CHANNEL); // reaches other tabs too (no opener)
      ch.postMessage(msg);
      ch.close();
    } catch {
      // BroadcastChannel unavailable: the opener message above is enough
    }
    window.close();
    // still open (not a script-opened window): say so
    const t = setTimeout(() => setClosed(false), 300);
    return () => clearTimeout(t);
  }, []);
  if (closed) return null;
  return (
    <main className="login">
      <h1>You're signed in</h1>
      <p>Your uploads will continue in the other tab. You can close this one.</p>
      <p><Link href="/files">Go to my files</Link></p>
    </main>
  );
}
