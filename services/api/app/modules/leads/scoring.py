"""Explainable ICP fit score (0-100). Every point comes with a reason the user sees."""
from __future__ import annotations

from typing import Any

BUYER_WORDS = {
    "importer": ("importer", "import ", "imports", "importing"),
    "distributor": ("distributor", "distribution", "dealer", "stockist"),
    "wholesaler": ("wholesale", "wholesaler", "trader", "trading"),
    "retailer": ("retail", "retailer", "store", "shop"),
    "manufacturer": ("manufacturer", "manufacturing", "factory", "mill", "producer"),
    "brand": ("brand", "label", "collection"),
}


def score(cand: dict[str, Any], icp: dict[str, Any]) -> tuple[int, list[dict[str, Any]]]:
    enr = cand.get("enrichment") or {}
    hay = " ".join(str(x) for x in (
        cand.get("name"), cand.get("description"), enr.get("summary"), enr.get("industry"),
        " ".join(enr.get("products") or []), enr.get("text_sample"))).lower()
    reasons: list[dict[str, Any]] = []
    total = 0

    def add(points: int, why: str) -> None:
        nonlocal total
        total += points
        reasons.append({"points": points, "reason": why})

    countries = [c.upper() for c in icp.get("countries") or []]
    country = (enr.get("country") or cand.get("country") or "").upper()
    if countries and country:
        if country in countries:
            add(25, f"In a target country ({country})")
        else:
            add(-10, f"Outside target countries ({country})")

    kws = [k.lower() for k in icp.get("keywords") or [] if k.strip()]
    hits = [k for k in kws if k in hay]
    if hits:
        add(min(35, 15 + 10 * (len(hits) - 1)), "Mentions " + ", ".join(hits[:4]))

    wanted = icp.get("buyer_types") or []
    matched = [b for b in wanted if any(w in hay for w in BUYER_WORDS.get(b, (b,)))]
    if enr.get("business_type") in wanted and enr.get("business_type") not in matched:
        matched.append(enr["business_type"])
    if matched:
        add(20, "Buyer type: " + ", ".join(matched))

    if enr.get("emails") or enr.get("phones") or enr.get("whatsapp"):
        add(10, "Public business contact found")
    if enr.get("reachable"):
        add(10, "Website is live")

    bad = [k.lower() for k in icp.get("exclude_keywords") or [] if k.strip() and k.lower() in hay]
    if bad:
        add(-30, "Excluded keyword: " + ", ".join(bad[:3]))
    return max(0, min(100, total)), reasons
