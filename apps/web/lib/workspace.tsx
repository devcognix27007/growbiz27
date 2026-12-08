"use client";
import { createContext, useContext } from "react";

export type Me = { id: string; email: string; name: string; workspaces: { id: string; name: string; kind: string; org_type: string; role: string; via_agency: boolean }[] };
export type Ws = { id: string; name: string; kind: string; org_type: string; industry_pack: string; your_role: string; settings: any };
export const WsCtx = createContext<{ me: Me; ws: Ws; reload: () => void } | null>(null);
export function useWs() {
  const c = useContext(WsCtx);
  if (!c) throw new Error("useWs outside workspace");
  return c;
}
const RANK: Record<string, number> = { viewer: 0, agent: 1, manager: 2, admin: 3, owner: 4 };
export const can = (role: string, min: string) => (RANK[role] ?? -1) >= RANK[min];
