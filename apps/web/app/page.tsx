"use client";
import { useEffect } from "react";
import { useRouter } from "next/navigation";
import { api } from "@/lib/api";

export default function Home() {
  const router = useRouter();
  useEffect(() => {
    api("/auth/me")
      .then((me) => router.replace(me.workspaces?.length ? `/w/${me.workspaces[0].id}/inbox` : "/login"))
      .catch(() => router.replace("/login"));
  }, [router]);
  return <div className="auth muted">Loading...</div>;
}
