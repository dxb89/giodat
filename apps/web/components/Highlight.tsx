// Search snippets come back with <em>…</em> around matches. Render them as
// React text nodes + <mark>, never via innerHTML: the rest of the snippet is
// document text, which is untrusted.
export function Highlight({ text }: { text: string }) {
  const parts = text.split(/(<em>.*?<\/em>)/g);
  return (
    <>
      {parts.map((p, i) =>
        p.startsWith("<em>") && p.endsWith("</em>") ? <mark key={i}>{p.slice(4, -5)}</mark> : <span key={i}>{p}</span>,
      )}
    </>
  );
}
