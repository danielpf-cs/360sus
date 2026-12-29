import { Suspense } from "react";
import { Explorer } from "@/components/explorer";

export default function Home() {
  return <Suspense fallback={<main className="profile-page-loading" aria-busy="true">Carregando 360SUS…</main>}><Explorer /></Suspense>;
}
