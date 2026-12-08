"""Extract public business contact data from HTML: name, description, emails,
phones, WhatsApp numbers and social profiles. Standard library only."""
from __future__ import annotations

import html
import re
from html.parser import HTMLParser
from urllib.parse import unquote, urljoin, urlsplit

import phonenumbers

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,24}")
ROLE_LOCALS = {"info", "sales", "export", "exports", "enquiry", "enquiries", "inquiry", "contact", "marketing", "office",
               "admin", "support", "purchase", "purchasing", "procurement", "import", "imports", "hello", "business", "trade",
               "kontakt", "vertrieb", "verkauf", "einkauf", "service", "post", "mail", "team", "ventas", "contacto", "compras",
               "vendas", "commercial", "commerciale", "achats", "vente", "satis", "orders", "order", "accounts", "careers", "jobs", "hr"}
IGNORE_EMAIL_DOMAINS = {"example.com", "sentry.io", "wixpress.com", "domain.com", "email.com", "yourdomain.com"}
FREE_MAIL = {"gmail.com", "yahoo.com", "yahoo.co.in", "hotmail.com", "outlook.com", "rediffmail.com", "icloud.com"}
SOCIAL = {"linkedin.com": "linkedin", "facebook.com": "facebook", "instagram.com": "instagram",
          "twitter.com": "x", "x.com": "x", "youtube.com": "youtube"}
CONTACT_HINTS = ("contact", "kontakt", "impressum", "imprint", "contacto", "contatti", "contato", "contactez", "iletisim",
                 "reach-us", "get-in-touch", "enquiry", "inquiry", "about", "ueber-uns", "uber-uns")


class _Parser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.meta: dict[str, str] = {}
        self.links: list[tuple[str, str]] = []
        self.text: list[str] = []
        self._skip = 0
        self._in_title = False
        self._a: str | None = None
        self.alternates: dict[str, str] = {}
        self.lang = ""
        self._a_text: list[str] = []

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        if tag in ("script", "style", "noscript", "svg"):
            self._skip += 1
        elif tag == "title":
            self._in_title = True
        elif tag == "html":
            self.lang = a.get("lang", "").lower()
        elif tag == "link" and "alternate" in a.get("rel", "").lower() and a.get("hreflang") and a.get("href"):
            self.alternates.setdefault(a["hreflang"].lower(), a["href"])
        elif tag == "meta":
            key = (a.get("name") or a.get("property") or "").lower()
            if key and a.get("content"):
                self.meta[key] = a["content"]
        elif tag == "a" and a.get("href"):
            self._a, self._a_text = a["href"], []

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "svg") and self._skip:
            self._skip -= 1
        elif tag == "title":
            self._in_title = False
        elif tag == "a" and self._a is not None:
            self.links.append((self._a, " ".join(self._a_text).strip()))
            self._a = None

    def handle_data(self, data):
        if self._skip:
            return
        if self._in_title:
            self.title += data
        d = data.strip()
        if d:
            self.text.append(d)
            if self._a is not None:
                self._a_text.append(d)


def page_key(u: str) -> str:
    """Same page regardless of www, query string or trailing slash."""
    return (registered_domain(u) or "") + urlsplit(u).path.rstrip("/").lower()


def registered_domain(url_or_host: str) -> str | None:
    host = urlsplit(url_or_host if "//" in url_or_host else f"//{url_or_host}").hostname
    if not host:
        return None
    host = host.lower().rstrip(".")
    return host[4:] if host.startswith("www.") else host


def parse(page_html: str, base_url: str, country: str | None = None) -> dict:
    p = _Parser()
    try:
        p.feed(page_html)
    except Exception:  # malformed HTML: keep what we have
        pass
    text = html.unescape(" ".join(p.text))[:200_000]
    site = registered_domain(base_url) or ""
    emails: dict[str, str] = {}
    phones: set[str] = set()
    whatsapp: set[str] = set()
    social: dict[str, str] = {}
    internal: list[tuple[str, str]] = []

    def add_email(raw: str) -> None:
        e = raw.strip().strip(".").lower()
        if not EMAIL_RE.fullmatch(e):
            return
        local, dom = e.split("@", 1)
        if dom in IGNORE_EMAIL_DOMAINS or dom.endswith((".png", ".jpg", ".webp", ".gif")):
            return
        if dom != site and not dom.endswith("." + site) and dom not in FREE_MAIL:
            return  # only the company's own (or its free-mail) addresses
        emails[e] = "role" if local.split("+")[0] in ROLE_LOCALS else "person"

    deob = re.sub(r"\s*[\[(]\s*at\s*[\])]\s*|\s+at\s+(?=[A-Za-z0-9-]+\s*[\[(]\s*dot)", "@", text, flags=re.I)
    deob = re.sub(r"\s*[\[(]\s*(?:dot|punkt)\s*[\])]\s*", ".", deob, flags=re.I)
    for m in EMAIL_RE.findall(deob):
        add_email(m)
    region = (country or "IN").upper()
    for m in phonenumbers.PhoneNumberMatcher(text, region):
        if phonenumbers.is_valid_number(m.number):
            phones.add(phonenumbers.format_number(m.number, phonenumbers.PhoneNumberFormat.E164))
        if len(phones) >= 10:
            break
    for href, label in p.links:
        h = href.strip()
        low = h.lower()
        if low.startswith("mailto:"):
            add_email(unquote(h[7:].split("?")[0]))
            continue
        if low.startswith("tel:"):
            try:
                n = phonenumbers.parse(unquote(h[4:]), region)
                if phonenumbers.is_valid_number(n):
                    phones.add(phonenumbers.format_number(n, phonenumbers.PhoneNumberFormat.E164))
            except phonenumbers.NumberParseException:
                pass
            continue
        absu = urljoin(base_url, h)
        parts = urlsplit(absu)
        host = (parts.hostname or "").lower()
        if host in ("wa.me", "api.whatsapp.com") or host.endswith(".whatsapp.com"):
            digits = re.sub(r"\D", "", parts.path) or re.sub(r"\D", "", dict(
                kv.split("=", 1) for kv in parts.query.split("&") if "=" in kv).get("phone", ""))
            if 8 <= len(digits) <= 15:
                whatsapp.add("+" + digits)
            continue
        for dom, key in SOCIAL.items():
            if host == dom or host.endswith("." + dom):
                if key == "linkedin" and "/company/" not in parts.path:
                    break
                social.setdefault(key, absu.split("?")[0])
                break
        else:
            if registered_domain(host) == site and parts.scheme in ("http", "https"):
                internal.append((absu.split("#")[0], label.lower()))

    en_url = None
    if not p.lang.startswith("en"):
        alt = next((v for k, v in p.alternates.items() if k == "en" or k.startswith("en-")), None)
        if alt:
            cand = urljoin(base_url, alt)
            if registered_domain(cand) == site and cand.rstrip("/") != base_url.rstrip("/"):
                en_url = cand
    if not en_url and not p.lang.startswith("en"):  # common pattern: an "English" / "EN" link
        en_url = next((u for u, label in internal if label in ("en", "english") or urlsplit(u).path.rstrip("/") in ("/en", "/en-gb", "/en-us")), None)

    contact_pages: list[str] = []
    seen_keys = {page_key(base_url)}
    for hint in CONTACT_HINTS:  # most useful pages first (contact, imprint) rather than page order
        for u, label in internal:
            path = urlsplit(u).path.lower()
            if (hint in path or hint in label) and page_key(u) not in seen_keys:
                seen_keys.add(page_key(u))
                contact_pages.append(u)
    name = (p.meta.get("og:site_name") or p.title or "").strip()
    name = re.split(r"\s[|\-–:]\s", name)[0].strip()[:160]
    return {
        "name": name,
        "description": (p.meta.get("description") or p.meta.get("og:description") or "").strip()[:600],
        "emails": emails,
        "phones": sorted(phones),
        "whatsapp": sorted(whatsapp),
        "social": social,
        "contact_pages": contact_pages[:3],
        "lang": p.lang[:5],
        "en_url": en_url,
        "page_key": page_key(base_url),
        "text": text[:6000],
    }


CC_TLDS = {"uk": "GB"}
GENERIC_TLDS = {"com", "net", "org", "biz", "info", "co", "io", "global", "online", "shop", "store", "eu", "asia", "trade"}


def guess_country(domain: str | None, phones: list[str]) -> str | None:
    """Country from the company's own phone numbers, else its country-code domain."""
    counts: dict[str, int] = {}
    for ph in phones:
        try:
            r = phonenumbers.region_code_for_number(phonenumbers.parse(ph))
        except phonenumbers.NumberParseException:
            continue
        if r and r != "ZZ":
            counts[r] = counts.get(r, 0) + 1
    if counts:
        return max(counts, key=counts.get)
    if domain:
        tld = domain.rsplit(".", 1)[-1].lower()
        if tld in CC_TLDS:
            return CC_TLDS[tld]
        if len(tld) == 2 and tld not in GENERIC_TLDS:
            return tld.upper()
    return None
