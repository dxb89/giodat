import { redirect } from "next/navigation";

import { auth } from "@/auth";

export default async function Home() {
  const session = await auth();
  redirect(session?.roles.includes("tenant_admin") ? "/usage" : "/platform");
}
