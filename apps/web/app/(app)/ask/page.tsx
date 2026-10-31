import { AskBox } from "@/components/AskBox";

export default function AskPage() {
  return (
    <>
      <h1>Ask your documents</h1>
      <p className="muted">
        Answers only use documents you can access, with links to the pages they came from.
      </p>
      <AskBox />
    </>
  );
}
