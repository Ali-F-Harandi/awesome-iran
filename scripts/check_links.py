#!/usr/bin/env python3
"""
awesome-iran — link health & redirect inspector.

Walks every entry in data/sites.json, probes it over the network, and:

  * rewrites `mainLink` when a site has permanently moved to a new domain,
  * records every move it makes in data/redirects.json (append-only history),
  * writes a compact current-health snapshot to data/health.json,
  * renders a Markdown report into the Actions run summary.

Only the Python standard library is used, so it runs on a bare runner.

    python scripts/check_links.py                     # report only
    python scripts/check_links.py --apply             # write the changes
    python scripts/check_links.py --policy all        # also normalise www / https
    python scripts/check_links.py --only 25,190       # a subset, by id

Policies
--------
strict     (default) only a move to a *different* site, e.g. animex.click -> animex.pro
canonical  also http->https, subdomain and path normalisation, but never www
all        everything, including adding or dropping `www.`

Pin a site so the bot never touches it:

    { "id": 25, ..., "pinLink": true }
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import ssl
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urljoin, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SITES_PATH = os.path.join(ROOT, "data", "sites.json")
REDIRECTS_PATH = os.path.join(ROOT, "data", "redirects.json")
HEALTH_PATH = os.path.join(ROOT, "data", "health.json")

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "fa-IR,fa;q=0.9,en-US;q=0.8,en;q=0.7",
    "Accept-Encoding": "gzip, deflate",
    "Cache-Control": "no-cache",
}

TIMEOUT = 15
MAX_HOPS = 6
RETRIES = 2
WORKERS = int(os.environ.get("CHECK_WORKERS", "24"))

# Enough of the public-suffix list to tell "same site?" apart for the TLDs in use.
MULTI_LABEL_SUFFIXES = {
    "co.uk", "org.uk", "me.uk", "ac.uk", "gov.uk",
    "com.au", "net.au", "org.au", "co.jp", "or.jp", "ne.jp",
    "com.br", "com.tr", "com.cn", "com.my", "com.sg", "com.hk",
    "co.in", "co.kr", "co.nz", "co.za", "co.il", "com.ar",
    "com.mx", "com.tw", "com.pk", "ac.ir", "co.ir", "org.ir", "gov.ir",
}

# A server that answers with these is up; it just refuses foreign datacenters,
# which is the norm for Iranian sites and says nothing about the site's health.
BLOCKED_CODES = {401, 403, 405, 406, 409, 418, 429, 451, 503, 520, 521, 522, 526}


# --------------------------------------------------------------------------
# URL helpers
# --------------------------------------------------------------------------

class _NoRedirect(HTTPRedirectHandler):
    """Hand 3xx responses back to us instead of following them."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = build_opener(_NoRedirect)


def normalize_url(url: str) -> str:
    """A URL that is safe both in JSON and in an href attribute."""
    parts = urlsplit(url.strip())
    scheme = (parts.scheme or "https").lower()
    netloc = parts.netloc.lower()
    path = quote(parts.path or "/", safe="/%:@!$&'()*+,;=-._~")
    query = quote(parts.query, safe="=&%:@!$'()*+,;/?-._~")
    return urlunsplit((scheme, netloc, path, query, ""))


def host_of(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower().strip(".")
    except ValueError:
        return ""


def strip_www(host: str) -> str:
    return host[4:] if host.startswith("www.") else host


def registrable(host: str) -> str:
    """eTLD+1 approximation — enough to answer 'is this the same site?'."""
    labels = [label for label in strip_www(host).split(".") if label]
    if len(labels) <= 2:
        return ".".join(labels)
    if ".".join(labels[-2:]) in MULTI_LABEL_SUFFIXES and len(labels) >= 3:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def same_site(a: str, b: str) -> bool:
    host_a, host_b = host_of(a), host_of(b)
    if not host_a or not host_b:
        return False
    if strip_www(host_a) == strip_www(host_b):
        return True
    return registrable(host_a) == registrable(host_b)


# --------------------------------------------------------------------------
# Probing
# --------------------------------------------------------------------------

@dataclass
class Probe:
    site_id: int
    name: str
    start_url: str
    status: str = "unknown"   # ok | moved | blocked | dead | timeout | dns | tls
    http_status: int | None = None
    final_url: str | None = None
    chain: list[str] = field(default_factory=list)
    ms: int = 0
    note: str = ""
    server: str = ""

    def as_health(self) -> dict:
        entry: dict = {"status": self.status, "http": self.http_status}
        if self.status == "moved" and self.final_url:
            entry["finalUrl"] = self.final_url
        if self.note:
            entry["note"] = self.note
        return entry


def _open(url: str):
    return OPENER.open(Request(url, headers=HEADERS, method="GET"), timeout=TIMEOUT)


def _close(resp) -> None:
    try:
        resp.close()
    except Exception:  # noqa: BLE001
        pass


def probe_once(raw: str) -> tuple[str, int | None, str | None, list[str], str, str]:
    """Follow one URL by hand.

    Returns (status, first_status_code, final_url, chain, note, server).
    The status code reported is the one the *first* hop answered with, so a
    301 stays a 301 even though we end up on a 200 at the end of the chain.
    """
    chain: list[str] = []
    current = raw
    seen: set[str] = set()
    first_code: int | None = None

    for _ in range(MAX_HOPS):
        if current in seen:
            return "dead", first_code, None, chain, "redirect loop", ""
        seen.add(current)
        chain.append(current)

        try:
            resp = _open(current)
        except HTTPError as exc:
            code = int(exc.code)
            server = (exc.headers.get("Server") or "") if exc.headers else ""
            location = (exc.headers.get("Location") if exc.headers else None) or ""
            _close(exc)
            if first_code is None:
                first_code = code
            if 300 <= code < 400:
                if not location:
                    return "dead", code, None, chain, "redirect without Location", server
                current = urljoin(current, location.strip())
                continue
            if code in BLOCKED_CODES:
                return "blocked", first_code, None, chain, f"HTTP {code}", server
            if code in (404, 410):
                return "dead", first_code, None, chain, f"HTTP {code}", server
            if 500 <= code < 600:
                return "dead", first_code, None, chain, f"HTTP {code}", server
            return "blocked", first_code, None, chain, f"HTTP {code}", server

        except (socket.timeout, TimeoutError):
            return "timeout", first_code, None, chain, f"no answer in {TIMEOUT}s", ""
        except ssl.SSLCertVerificationError as exc:
            return "tls", first_code, None, chain, f"certificate: {exc.verify_message or 'invalid'}", ""
        except ssl.SSLError as exc:
            return "tls", first_code, None, chain, f"ssl: {exc.reason or exc}", ""
        except URLError as exc:
            reason = exc.reason
            if isinstance(reason, socket.timeout):
                return "timeout", first_code, None, chain, f"no answer in {TIMEOUT}s", ""
            if isinstance(reason, ssl.SSLCertVerificationError):
                return "tls", first_code, None, chain, f"certificate: {reason.verify_message or 'invalid'}", ""
            if isinstance(reason, socket.gaierror):
                return "dns", first_code, None, chain, "domain does not resolve", ""
            return "dead", first_code, None, chain, f"connection failed: {reason}", ""
        except Exception as exc:  # noqa: BLE001 — one bad site must not kill the run
            return "dead", first_code, None, chain, f"{type(exc).__name__}: {exc}", ""
        else:
            code = int(resp.status)
            server = resp.headers.get("Server") or ""
            final = resp.geturl() or current
            _close(resp)
            if first_code is None:
                first_code = code
            return ("ok" if len(chain) == 1 else "moved"), first_code, final, chain, "", server

    return "dead", first_code, None, chain, f"more than {MAX_HOPS} hops", ""


def probe(site: dict) -> Probe:
    site_id = int(site.get("id") or 0)
    name = str(site.get("name") or "")
    raw = str(site.get("mainLink") or "").strip()
    result = Probe(site_id=site_id, name=name, start_url=raw)

    if not raw.lower().startswith(("http://", "https://")):
        result.status, result.note = "dead", "not an absolute URL"
        return result

    started = time.monotonic()
    status = http = final = None
    chain: list[str] = []
    note = server = ""

    for attempt in range(RETRIES + 1):
        status, http, final, chain, note, server = probe_once(raw)
        # Only retry transport-level failures; an HTTP status will not change.
        if status not in ("timeout", "dead") or attempt == RETRIES:
            break
        time.sleep(1.5 * (attempt + 1))

    result.status = status or "dead"
    result.http_status = http
    result.final_url = final
    result.chain = chain
    result.note = note
    result.server = server
    result.ms = int((time.monotonic() - started) * 1000)
    if result.status == "moved" and not result.final_url:
        result.final_url = chain[-1] if len(chain) > 1 else None
    return result


# --------------------------------------------------------------------------
# Classification
# --------------------------------------------------------------------------

def classify(p: Probe) -> str:
    if p.status != "moved" or not p.final_url:
        return p.status

    start, final = p.start_url, p.final_url
    if same_site(start, final):
        if strip_www(host_of(start)) != strip_www(host_of(final)):
            return "subdomain_move"
        if host_of(start) != host_of(final):
            return "www_normalized"
        if urlsplit(start).scheme == "http" and urlsplit(final).scheme == "https":
            return "scheme_upgrade"
        return "path_move"
    return "cross_domain_move"


POLICIES = {
    "strict": {"cross_domain_move"},
    "canonical": {"cross_domain_move", "scheme_upgrade", "subdomain_move", "path_move"},
    "all": {"cross_domain_move", "scheme_upgrade", "subdomain_move", "path_move", "www_normalized"},
}


# --------------------------------------------------------------------------
# I/O
# --------------------------------------------------------------------------

def read_text(path: str) -> tuple[str | None, bool]:
    """Text without a leading BOM, plus whether the file carried one.

    Editors on Windows like to add a BOM; json.loads rejects it and rewriting
    without it would turn a one-line change into a whole-file diff.
    """
    if not os.path.exists(path):
        return None, False
    with open(path, "r", encoding="utf-8", newline="") as fh:
        raw = fh.read()
    if raw.startswith("\ufeff"):
        return raw[1:], True
    return raw, False


def read_json(path: str, default):
    text, _ = read_text(path)
    if text is None:
        return default
    return json.loads(text)


def write_json(path: str, data) -> bool:
    """Write only when the bytes would actually change.

    Indent 2, raw UTF-8 and LF with no trailing newline is exactly how the
    hand-maintained sites.json is formatted, so an unchanged entry keeps its
    byte-identical line and the git diff stays readable.
    """
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    previous, had_bom = read_text(path)
    if previous == payload:
        return False
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        if had_bom:
            fh.write("\ufeff")
        fh.write(payload)
    return True


def emit(name: str, value) -> None:
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as fh:
            fh.write(f"{name}={value}\n")


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--apply", action="store_true", help="write results back into data/")
    parser.add_argument("--policy", default=os.environ.get("LINK_POLICY", "strict"),
                        choices=sorted(POLICIES))
    parser.add_argument("--only", default="", help="comma separated site ids")
    parser.add_argument("--json-out", default="", help="dump detailed probe results here")
    args = parser.parse_args(list(argv) if argv is not None else None)

    sites = read_json(SITES_PATH, None)
    if not isinstance(sites, list):
        print(f"cannot read a site list from {SITES_PATH}", file=sys.stderr)
        return 2

    only = {int(x) for x in args.only.split(",") if x.strip().isdigit()}
    targets = [s for s in sites if not only or int(s.get("id") or 0) in only]

    print(f"probing {len(targets)} sites with {WORKERS} workers, policy={args.policy}",
          file=sys.stderr)
    results: list[Probe] = []
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = {pool.submit(probe, site): site for site in targets}
        for done, future in enumerate(as_completed(futures), 1):
            try:
                results.append(future.result())
            except Exception as exc:  # noqa: BLE001
                site = futures[future]
                results.append(Probe(
                    site_id=int(site.get("id") or 0),
                    name=str(site.get("name") or ""),
                    start_url=str(site.get("mainLink") or ""),
                    status="dead",
                    note=f"worker crashed: {exc}",
                ))
            if done % 100 == 0:
                print(f"  … {done}/{len(targets)}", file=sys.stderr)

    results.sort(key=lambda r: r.site_id)
    now = datetime.now(timezone.utc)
    stamp, today = now.strftime("%Y-%m-%dT%H:%M:%SZ"), now.strftime("%Y-%m-%d")

    allowed = POLICIES[args.policy]
    by_id = {int(s.get("id") or 0): s for s in sites}
    pinned = {int(s.get("id") or 0) for s in sites if s.get("pinLink")}
    counts: dict[str, int] = {}
    changes: list[dict] = []
    held_back: list[dict] = []

    for probe_result in results:
        kind = classify(probe_result)
        counts[kind] = counts.get(kind, 0) + 1
        if kind not in allowed or not probe_result.final_url:
            continue

        site = by_id.get(probe_result.site_id)
        if site is None:
            continue
        candidate = normalize_url(probe_result.final_url)
        old_url = str(site.get("mainLink") or "")
        if candidate.rstrip("/") == old_url.rstrip("/"):
            continue

        record = {
            "siteId": probe_result.site_id,
            "name": probe_result.name,
            "oldUrl": old_url,
            "newUrl": candidate,
            "kind": kind,
            "detectedAt": today,
        }
        if probe_result.site_id in pinned:
            held_back.append(record)
        else:
            changes.append(record)

    # ---- health snapshot: no timings, so a quiet day produces no diff ----
    health = {
        "generatedAt": stamp,
        "total": len(results),
        "summary": dict(sorted(counts.items(), key=lambda kv: -kv[1])),
        "sites": {str(p.site_id): p.as_health() for p in results},
    }

    # ---- append-only redirect history ----
    history = read_json(REDIRECTS_PATH, [])
    if not isinstance(history, list):
        history = []
    # Whatever is already on disk must survive this run: the set is compared
    # again right before the write and the run aborts instead of losing rows.
    previous = {(h.get("siteId"), h.get("newUrl")) for h in history}
    known = {(h.get("siteId"), h.get("newUrl")) for h in history}
    chains = {p.site_id: p.chain for p in results}
    for record in changes:
        if (record["siteId"], record["newUrl"]) in known:
            continue
        history.append({**record, "chain": chains.get(record["siteId"], [])})
    history.sort(key=lambda h: (str(h.get("detectedAt") or ""), int(h.get("siteId") or 0)))

    # ---- console report ----
    print(f"\ntotal={len(results)}  policy={args.policy}  to-update={len(changes)}")
    for kind, amount in sorted(counts.items(), key=lambda kv: -kv[1]):
        print(f"  {kind:<20} {amount}")

    if changes:
        print("\n--- link updates ---")
        for c in changes:
            print(f"  #{c['siteId']:<4} {c['name'][:26]:<26} {c['oldUrl']}")
            print(f"{'':>8} -> {c['newUrl']}  [{c['kind']}]")
    if held_back:
        print("\n--- pinned, not touched ---")
        for c in held_back:
            print(f"  #{c['siteId']:<4} {c['name'][:26]:<26} -> {c['newUrl']}")

    if args.json_out:
        write_json(args.json_out, [
            {"id": p.site_id, "name": p.name, "url": p.start_url, "status": p.status,
             "kind": classify(p), "http": p.http_status, "finalUrl": p.final_url,
             "ms": p.ms, "note": p.note, "server": p.server, "chain": p.chain}
            for p in results
        ])

    if args.apply:
        for record in changes:
            by_id[record["siteId"]]["mainLink"] = record["newUrl"]
        sites_written = write_json(SITES_PATH, sites) if changes else False
        missing = previous - {(h.get("siteId"), h.get("newUrl")) for h in history}
        if missing:
            raise SystemExit(
                f"refusing to write: {len(missing)} redirect-history rows would be lost"
            )
        redirects_written = write_json(REDIRECTS_PATH, history)
        # health.json is a snapshot of the whole catalogue: a partial run
        # (--only) must never shrink it to a handful of entries.
        health_written = False if only else write_json(HEALTH_PATH, health)
        print(f"\nsites.json updated: {sites_written}  "
              f"redirects.json updated: {redirects_written}  "
              f"health.json updated: {health_written}")
        emit("changes", len(changes))
        emit("files", ",".join(
            name for name, wrote in (
                ("data/sites.json", sites_written),
                ("data/redirects.json", redirects_written),
                ("data/health.json", health_written),
            ) if wrote
        ))
    else:
        print("\n(dry run — nothing written; add --apply)")

    emit("dead", sum(1 for p in results if p.status in ("dead", "timeout", "dns", "tls")))
    emit("blocked", counts.get("blocked", 0))
    write_summary(results, changes, held_back, counts, args.policy)
    return 0


def write_summary(results, changes, held_back, counts, policy) -> None:
    """Markdown table for the Actions run page; ignored when run locally."""
    out = os.environ.get("GITHUB_STEP_SUMMARY")
    if not out:
        return

    lines = [
        "## گزارش بررسی لینک‌ها",
        "",
        f"**سایت‌های بررسی‌شده:** {len(results)} · **سیاست:** `{policy}` · "
        f"**لینک به‌روزشده:** {len(changes)}",
        "",
        "| نتیجه | تعداد | معنی |",
        "| --- | --- | --- |",
    ]
    meaning = {
        "ok": "سالم",
        "moved": "ریدایرکت",
        "www_normalized": "فقط www",
        "path_move": "همان دامنه، مسیر دیگر",
        "scheme_upgrade": "http → https",
        "subdomain_move": "زیردامنه دیگر",
        "cross_domain_move": "دامنه‌ی جدید",
        "blocked": "دسترسی رد شد (احتمالاً IP خارجی)",
        "dead": "خطا / از کار افتاده",
        "timeout": "بی‌پاسخ",
        "dns": "دامنه resolve نمی‌شود",
        "tls": "خطای گواهی SSL",
    }
    for kind, amount in sorted(counts.items(), key=lambda kv: -kv[1]):
        lines.append(f"| `{kind}` | {amount} | {meaning.get(kind, '')} |")

    if changes:
        lines += ["", "### لینک‌های به‌روزشده", "",
                  "| # | سایت | قبل | بعد | نوع |", "| --- | --- | --- | --- | --- |"]
        for c in changes[:60]:
            lines.append(
                f"| {c['siteId']} | {c['name']} | `{c['oldUrl']}` | `{c['newUrl']}` | {c['kind']} |"
            )

    if held_back:
        lines += ["", "### با `pinLink` قفل شده‌اند (تغییر نکردند)", ""]
        for c in held_back:
            lines.append(f"- #{c['siteId']} {c['name']}: `{c['oldUrl']}` → `{c['newUrl']}`")

    broken = [p for p in results if p.status in ("dead", "timeout", "dns", "tls")]
    if broken:
        lines += ["", f"### {len(broken)} سایت نیازمند رسیدگی", "",
                  "| # | سایت | وضعیت | جزئیات |", "| --- | --- | --- | --- |"]
        for p in broken[:80]:
            lines.append(f"| {p.site_id} | {p.name} | {p.status} | {p.note or '—'} |")

    with open(out, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


if __name__ == "__main__":
    raise SystemExit(main())
