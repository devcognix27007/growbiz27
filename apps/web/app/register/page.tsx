"use client";
import { useState } from "react";
import { useRouter } from "next/navigation";
import Link from "next/link";
import { register } from "@/lib/api";

const PACKS = [
  ["manufacturer", "Manufacturer"], ["exporter", "Exporter"], ["distributor", "Distributor"],
  ["services", "Services"], ["general", "Other"],
];

export default function Register() {
  const router = useRouter();
  const [f, setF] = useState({ name: "", email: "", password: "", org_name: "", org_type: "business", industry_pack: "manufacturer", country: "IN" });
  const [err, setErr] = useState("");
  const [busy, setBusy] = useState(false);
  const set = (k: string) => (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) => setF({ ...f, [k]: e.target.value });
  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true); setErr("");
    try { await register(f); router.replace("/"); }
    catch (x: any) { setErr(x.message); } finally { setBusy(false); }
  }
  return (
    <div className="auth">
      <form className="card stack" onSubmit={submit}>
        <div className="logo">GrowBiz</div>
        <h1>Create your workspace</h1>
        <div><label>Your name</label><input required value={f.name} onChange={set("name")} /></div>
        <div><label>Work email</label><input type="email" required value={f.email} onChange={set("email")} /></div>
        <div><label>Password (10+ characters, letters and numbers)</label><input type="password" required minLength={10} autoComplete="new-password" value={f.password} onChange={set("password")} /></div>
        <div><label>Company name</label><input required value={f.org_name} onChange={set("org_name")} /></div>
        <div className="row">
          <div className="grow"><label>Account type</label>
            <select value={f.org_type} onChange={set("org_type")}><option value="business">Business</option><option value="agency">Agency</option></select></div>
          <div className="grow"><label>Industry</label>
            <select value={f.industry_pack} onChange={set("industry_pack")}>{PACKS.map(([v, l]) => <option key={v} value={v}>{l}</option>)}</select></div>
        </div>
        {err && <div className="err">{err}</div>}
        <button className="btn primary" disabled={busy}>{busy ? "Creating..." : "Create account"}</button>
        <div className="small muted">Have an account? <Link href="/login" style={{ color: "var(--brand)" }}>Sign in</Link></div>
      </form>
    </div>
  );
}
