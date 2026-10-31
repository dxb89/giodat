"use client";

export default function ConsoleError({ error, reset }: { error: Error & { digest?: string }; reset: () => void }) {
  return (
    <div className="notice error">
      <strong>Something went wrong.</strong> {error.message}
      {error.digest ? <span className="muted"> (ref {error.digest})</span> : null}
      <div>
        <button onClick={reset}>Try again</button>
      </div>
    </div>
  );
}
