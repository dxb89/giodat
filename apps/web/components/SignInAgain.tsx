"use client";

import { useEffect, useState } from "react";

import { AUTH_CHANNEL, REAUTH_URL, SIGNED_IN_MESSAGE } from "@/lib/authChannel";

/** Banner shown when the login expires mid-upload. Signing in happens in a
 *  popup so this page (and the files the user picked, which only exist in its
 *  memory) survives; the popup reports back and uploads resume. */
export function SignInAgain({ waiting, onSignedIn }: { waiting: number; onSignedIn: () => void }) {
  const [blocked, setBlocked] = useState(false);

  useEffect(() => {
    const onMessage = (e: MessageEvent) => {
      if (e.origin === window.location.origin && e.data?.type === SIGNED_IN_MESSAGE) onSignedIn();
    };
    window.addEventListener("message", onMessage);
    let ch: BroadcastChannel | null = null;
    try {
      ch = new BroadcastChannel(AUTH_CHANNEL);
      ch.onmessage = (e) => e.data?.type === SIGNED_IN_MESSAGE && onSignedIn();
    } catch {
      ch = null;
    }
    return () => {
      window.removeEventListener("message", onMessage);
      ch?.close();
    };
  }, [onSignedIn]);

  const open = () => {
    const w = window.open(REAUTH_URL, "searchsvc-signin", "popup,width=480,height=700");
    if (!w) setBlocked(true);
  };

  return (
    <div className="notice warn signin-again" role="alert">
      <span>
        Your session expired. {waiting === 1 ? "1 upload is" : `${waiting} uploads are`} paused, nothing is lost.
      </span>
      <button className="primary" onClick={open}>Sign in again</button>
      {blocked ? (
        <span className="small">
          Popup blocked: <a href={REAUTH_URL} target="_blank" rel="opener">sign in in a new tab</a>, then{" "}
          <button className="link" onClick={onSignedIn}>continue</button>.
        </span>
      ) : null}
    </div>
  );
}
