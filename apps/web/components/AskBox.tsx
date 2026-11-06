"use client";

import Link from "next/link";
import { useState, useTransition } from "react";

import { askQuestion } from "@/app/actions";
import type { AskResponse } from "@giodat/shared/types";

/** Split "text [1] more [2]" into text and citation markers, rendered as
 *  plain text + links (never as HTML: answers derive from untrusted documents). */
function renderAnswer(answer: string, res: AskResponse) {
  const byN = new Map(res.citations.map((c) => [c.n, c]));
  return answer.split(/(\[\d{1,3}\])/g).map((part, i) => {
    const m = /^\[(\d{1,3})\]$/.exec(part);
    const c = m ? byN.get(Number(m[1])) : undefined;
    if (!c) return <span key={i}>{part}</span>;
    return (
      <Link key={i} className="cite" href={`/files/${c.file_id}${c.page ? `?page=${c.page}` : ""}`} title={c.filename}>
        {c.n}
      </Link>
    );
  });
}

export function AskBox() {
  const [question, setQuestion] = useState("");
  const [scope, setScope] = useState("all");
  const [res, setRes] = useState<AskResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [pending, start] = useTransition();

  const submit = () =>
    start(async () => {
      setError(null);
      const r = await askQuestion(question, { scope });
      if (r.ok) setRes(r.data);
      else setError(r.status === 429 ? "You're asking too fast. Wait a moment and try again." : r.message);
    });

  return (
    <div className="ask">
      <form
        onSubmit={(e) => {
          e.preventDefault();
          if (question.trim()) submit();
        }}
      >
        <textarea
          value={question}
          onChange={(e) => setQuestion(e.target.value)}
          maxLength={1000}
          rows={3}
          placeholder="Ask a question about your documents…"
          aria-label="Question"
          onKeyDown={(e) => {
            if (e.key === "Enter" && (e.metaKey || e.ctrlKey) && question.trim()) submit();
          }}
        />
        <div className="ask-controls">
          <select value={scope} onChange={(e) => setScope(e.target.value)} aria-label="Search in">
            <option value="all">All my documents</option>
            <option value="mine">Only files I own</option>
            <option value="shared">Only files shared with me</option>
          </select>
          <button className="primary" disabled={pending || !question.trim()}>
            {pending ? "Thinking…" : "Ask"}
          </button>
        </div>
      </form>

      {error ? <p className="notice error">{error}</p> : null}
      {res ? (
        <article className="card answer">
          <p className="answer-text">{renderAnswer(res.answer, res)}</p>
          {res.citations.length > 0 ? (
            <ol className="sources">
              {res.citations.map((c) => (
                <li key={c.n} value={c.n}>
                  <Link href={`/files/${c.file_id}${c.page ? `?page=${c.page}` : ""}`}>{c.filename}</Link>
                  {c.page ? <span className="muted small"> · page {c.page}</span> : null}
                  <span className="muted small"> · v{c.version}</span>
                  <blockquote>{c.snippet.replace(/<\/?em>/g, "")}</blockquote>
                </li>
              ))}
            </ol>
          ) : (
            <p className="muted small">No sources were found for this answer.</p>
          )}
          {res.degraded ? (
            <p className="muted small" role="note">
              The answer service was {res.degraded === "busy" ? "busy" : "unavailable"}, so these are the most relevant
              passages from your documents.
            </p>
          ) : res.model ? <p className="muted small">Answered by {res.model}. Check important facts in the sources.</p> : null}
        </article>
      ) : null}
    </div>
  );
}
