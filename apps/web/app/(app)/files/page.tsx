import { FileList } from "@/components/FileList";
import { Uploader } from "@/components/Uploader";

type Props = { searchParams: Promise<Record<string, string | string[] | undefined>> };

export default async function FilesPage({ searchParams }: Props) {
  const params = await searchParams;
  return (
    <>
      <h1>My files</h1>
      <Uploader />
      <FileList scope="mine" params={params} base="/files" />
    </>
  );
}
