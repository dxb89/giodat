import { FileList } from "@/components/FileList";

type Props = { searchParams: Promise<Record<string, string | string[] | undefined>> };

export default async function SharedPage({ searchParams }: Props) {
  return (
    <>
      <h1>Shared with me</h1>
      <FileList scope="shared" params={await searchParams} base="/shared" />
    </>
  );
}
