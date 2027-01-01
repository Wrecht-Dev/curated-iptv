#!/usr/bin/env python3
"""Daily dead-stream checker + auto-replacer for curated.m3u.

Flow (the scheduled workflow invokes this script bare, so the daily
pipeline lives here):
  1. Refresh raw source playlists (unless --offline).
  2. Rebuild curated.m3u from the sources (build.py) — without this the
     playlist can only shrink. Skipped by --probe-only / --dry-run, or
     when a non-default --playlist is given.
  3. Probe every stream URL concurrently (HLS-aware).
  4. Retest the quarantine file: channels that probe live again are
     resurrected into the playlist (after the rebuild, so they survive it).
  5. For each dead channel: find a live replacement URL by name-match
     (exact first, then fuzzy) and verify the candidate actually plays.
  6. Replace what's fixable; quarantine the rest.
  7. Backup, rewrite playlist + quarantine, write report (URLs redacted).

Stdlib only. Run manually:  ./check_streams.py
Old behavior (probe only): ./check_streams.py --probe-only
Report-only (no writes):    ./check_streams.py --dry-run
Skip source refresh:        ./check_streams.py --offline
Refresh sources only:       ./check_streams.py --refresh-only
Built-in logic tests:       ./check_streams.py --self-test
"""
import argparse, difflib, os, re, shutil, sys, time, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

HOME = os.path.expanduser("~")
BASE = os.environ.get("IPTV_HOME") or os.path.dirname(os.path.abspath(__file__))
PLAYLIST = os.path.join(BASE, "curated.m3u")
RAW_DIR = os.path.join(BASE, "raw")
QUARANTINE = os.path.join(BASE, "quarantine.m3u")

# URLs the CI probe cannot reach but which are verified live from the
# playlist consumer's own egress (CDN properties that reject datacenter
# IPs). Exempt channels skip the probe and are always kept; drop an entry
# here once its stream dies for real.
PROBE_EXEMPT_URLS = {
    "https://jmp2.uk/stvp-USBD300017KE",  # ABC (WABC New York) - Samsung TV Plus / Akamai
}
REPORT_DIR = os.path.join(BASE, "reports")
BACKUPS = os.path.join(BASE, "backups")
KEEP_BACKUPS = 5

UA = "VLC/3.0.20 LibVLC/3.0.20"

RAW_SOURCES = [
    "https://raw.githubusercontent.com/BuddyChewChew/app-m3u-generator/main/playlists/plutotv_us.m3u",
    "https://raw.githubusercontent.com/BuddyChewChew/app-m3u-generator/main/playlists/plex_us.m3u",
    "https://raw.githubusercontent.com/BuddyChewChew/app-m3u-generator/main/playlists/samsungtvplus_us.m3u",
    "https://raw.githubusercontent.com/BuddyChewChew/app-m3u-generator/main/playlists/roku_all.m3u",
    "https://raw.githubusercontent.com/BuddyChewChew/app-m3u-generator/main/playlists/tubi_all.m3u",
    "https://raw.githubusercontent.com/BuddyChewChew/xumo-playlist-generator/main/playlists/xumo_playlist.m3u",
    "https://raw.githubusercontent.com/BuddyChewChew/lg-playlist-generator/main/lg_channels_us.m3u",
    "https://raw.githubusercontent.com/BuddyChewChew/localnow-playlist-generator/main/localnow.m3u",
    "https://iptv-org.github.io/iptv/countries/us.m3u",
]

TAG = re.compile(
    r"\s*\((?:\d{3,4}p|United States|US|Not 24/7)\)|\s*\[(?:Geo-blocked|Not 24/7)\]", re.I
)

# ---------------------------------------------------------------- parsing

def clean_name(name):
    name = name.replace("\u2019", "'").replace("\u2018", "'").replace(" & ", " and ")
    prev = None
    while prev != name:
        prev = name
        name = TAG.sub("", name).strip()
    return re.sub(r"\s+", " ", name)

def norm_key(name):
    return re.sub(r"[^a-z0-9]+", "", clean_name(name).lower())

def parse_m3u(text):
    """-> list of dicts: name, logo, group, url (raw order preserved)."""
    entries, extinf = [], None
    for ln in text.splitlines():
        ln = ln.strip()
        if ln.startswith("#EXTINF"):
            extinf = ln
        elif extinf and ln and not ln.startswith("#"):
            stripped = re.sub(r'\s+\S+="[^"]*"', "", extinf)
            name = stripped.split(",", 1)[-1].strip()
            m = re.search(r'tvg-logo="([^"]*)"', extinf)
            g = re.search(r'group-title="([^"]*)"', extinf)
            i = re.search(r'tvg-id="([^"]*)"', extinf)
            entries.append({
                "name": name,
                "logo": m.group(1) if m else "",
                "group": g.group(1) if g else "Uncategorized",
                "tvg_id": i.group(1) if i else "",
                "url": strip_sensitive_params(ln),
            })
            extinf = None
    return entries

def serialize(entries, header="#EXTM3U x-tvg-url=\"https://i.mjh.nz/all/epg.xml.gz,https://i.mjh.nz/PlutoTV/us.xml.gz,https://i.mjh.nz/Plex/us.xml.gz,https://i.mjh.nz/SamsungTVPlus/us.xml.gz,https://i.mjh.nz/Roku/all.xml.gz\""):
    out, seen_groups = [header], []
    for e in entries:
        if e["group"] not in seen_groups:
            seen_groups.append(e["group"])
    for g in seen_groups:
        members = [e for e in entries if e["group"] == g]
        out += ["", f"# --- {g} ({len(members)}) ---"]
        for e in members:
            out.append(f'#EXTINF:-1 tvg-id="{e.get("tvg_id", "")}" tvg-name="{e["name"]}" '
                       f'tvg-logo="{e["logo"]}" '
                       f'group-title="{e["group"]}",{e["name"]}')
            out.append(strip_sensitive_params(e["url"]))
    return "\n".join(out) + "\n"

# ---------------------------------------------------------------- probing

def looks_live(status, ctype, body):
    """Liveness decision from raw response facts (unit-testable)."""
    if status in (401, 403, 404, 410, 451):          # hard-dead signals
        return False
    if status != 200:
        return False
    low = ctype.lower()
    head = body[:256].lstrip().lower()
    if b"#extm3u" in head:
        return True
    if "mpegurl" in low or "x-mpegurl" in low or "vnd.apple" in low:
        return True
    if low.startswith("video/") or low == "application/octet-stream":
        return True
    if head.startswith(b"<!doctype") or head.startswith(b"<html"):
        return False                                  # error page masquerading
    return False

def fetch(url, timeout, max_bytes=262144):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.headers.get("Content-Type", ""), r.read(max_bytes), r.geturl()

def fetch_full(url, timeout, cap=64 * 1024 * 1024):
    """Read the ENTIRE response body (chunked, sanity-capped).

    For source playlist downloads only: the probe cap above (256 KB) cut
    large sources off mid-file, silently dropping their tail channels from
    the replacement pool. Probing keeps the cap; downloads must not.
    """
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        chunks, total = [], 0
        while True:
            chunk = r.read(1 << 18)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > cap:
                raise ValueError(f"download exceeds {cap} bytes: {url}")
        return r.status, r.headers.get("Content-Type", ""), b"".join(chunks), r.geturl()

SENSITIVE_PARAM = re.compile(r"token|api[-_]?key|auth|passw|secret|session", re.I)

def strip_sensitive_params(url):
    """Remove credential query parameters from a stream URL entirely.

    Some upstream source playlists embed a shared credential parameter in
    every stream URL. Playlists this pipeline writes are committed to a
    public repo, so credentials must never pass through: URLs are stripped
    at parse time (nothing downstream ever sees them) and again at
    serialize time. A URL that only works with its credential simply
    probes dead and stays out of the playlist.
    """
    try:
        parts = urllib.parse.urlsplit(url)
        if not parts.query:
            return url
        q = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
             if not SENSITIVE_PARAM.search(k)]
        return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(q)))
    except Exception:
        return re.sub(r"([?&])[^=&#\s]*?(?:token|api[-_]?key|auth|passw|secret|session)[^=&#\s]*=[^&#\s]*&?",
                      r"\1", url, flags=re.I).rstrip("?&")

def redact_url(url):
    """Mask credential parameter values before a URL lands in a report file
    (reports are committed to a public repo; stream URLs may carry tokens)."""
    try:
        parts = urllib.parse.urlsplit(url)
        if not parts.query:
            return url
        q = [(k, "REDACTED" if SENSITIVE_PARAM.search(k) else v)
             for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)]
        return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(q)))
    except Exception:
        return re.sub(r"([?&][^=&#\s]+)=[^&#\s]+", r"\1=REDACTED", url)

def first_variant(body, base_url):
    """If body is a master playlist, return the first variant URL."""
    lines = body.decode("utf-8", "replace").splitlines()
    for i, ln in enumerate(lines):
        if ln.startswith("#EXT-X-STREAM-INF"):
            m = re.search(r'URI="([^"]+)"', ln)
            if m:
                return urllib.parse.urljoin(base_url, m.group(1))
            for nxt in lines[i + 1:]:
                if nxt.strip() and not nxt.startswith("#"):
                    return urllib.parse.urljoin(base_url, nxt.strip())
    return None

def probe(url, timeout=12, retries=2):
    """True if the stream responds with a usable manifest/media."""
    for attempt in range(retries):
        try:
            status, ctype, body, final = fetch(url, timeout)
            if not looks_live(status, ctype, body):
                return False
            if b"#EXT-X-STREAM-INF" in body:          # master -> check a variant
                v = first_variant(body, final)
                if v and v != url:
                    try:
                        s2, c2, b2, _ = fetch(v, timeout)
                        return looks_live(s2, c2, b2)
                    except Exception:
                        return False
            return True
        except urllib.error.HTTPError as e:
            if e.code in (401, 403, 404, 410, 451):
                return False
        except Exception:
            pass
        time.sleep(1.5 * (attempt + 1))
    return False

# ---------------------------------------------------------------- sources

def refresh_raw(timeout=60):
    os.makedirs(RAW_DIR, exist_ok=True)
    for url in RAW_SOURCES:
        dest = os.path.join(RAW_DIR, re.sub(r"[^A-Za-z0-9._-]", "_", url.split("/")[-1]))
        try:
            _, _, data, _ = fetch_full(url, timeout)
            with open(dest, "wb") as f:
                f.write(data)
        except Exception as e:
            print(f"  ! refresh failed for {url}: {e}")

def load_raw_index():
    """norm_key -> list of replacement URLs from all raw playlists."""
    index = {}
    for fn in sorted(os.listdir(RAW_DIR)):
        if not fn.endswith((".m3u", ".m3u8")):
            continue
        try:
            with open(os.path.join(RAW_DIR, fn), encoding="utf-8", errors="replace") as f:
                for e in parse_m3u(f.read()):
                    index.setdefault(norm_key(e["name"]), []).append(e["url"])
        except OSError:
            pass
    return index

def find_replacement(name, index, min_ratio):
    """Return a candidate URL (not yet verified) for a dead channel name."""
    k = norm_key(name)
    if k and k in index:
        return index[k][0], 1.0
    best, ratio = None, 0.0
    for cand in index:
        r = difflib.SequenceMatcher(None, k, cand).ratio()
        if r > ratio:
            best, ratio = cand, r
    if best and ratio >= min_ratio:
        return index[best][0], ratio
    return None, ratio

# ---------------------------------------------------------------- backup

def rotate_backup(path):
    os.makedirs(BACKUPS, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    shutil.copy2(path, os.path.join(BACKUPS, f"curated.{stamp}.m3u"))
    olds = sorted(os.listdir(BACKUPS))
    for old in olds[:-KEEP_BACKUPS]:
        os.remove(os.path.join(BACKUPS, old))

# ---------------------------------------------------------------- main

def run_pipeline_build():
    """Rebuild curated.m3u from the refreshed sources via build.py.

    The pre-rebuild playlist is backed up first. A failed build aborts the
    run: build.py writes its output in one shot at the end, so the existing
    playlist is still intact and nothing gets probed or rewritten.
    """
    import subprocess
    if os.path.exists(PLAYLIST):
        rotate_backup(PLAYLIST)
    env = dict(os.environ, IPTV_HOME=BASE)
    r = subprocess.run([sys.executable, os.path.join(BASE, "build.py")],
                       env=env, capture_output=True, text=True)
    print(r.stdout, end="")
    if r.returncode != 0:
        print(r.stderr, file=sys.stderr)
        raise SystemExit(f"build.py failed ({r.returncode}); playlist left untouched")

def run(args):
    # Daily pipeline: refresh sources, then rebuild the playlist from them
    # before probing. (Quarantine resurrection happens after the rebuild,
    # inside the probe phase, so resurrected channels survive it.)
    refreshed = False
    if (not args.dry_run and not args.probe_only
            and os.path.abspath(args.playlist) == os.path.abspath(PLAYLIST)):
        if not args.offline:
            print("Refreshing source playlists...")
            refresh_raw()
            refreshed = True
        print("Rebuilding playlist from sources...")
        run_pipeline_build()

    with open(args.playlist, encoding="utf-8") as f:
        header_line = f.readline().strip()
    entries = parse_m3u(open(args.playlist, encoding="utf-8").read())
    if header_line.startswith("#EXTM3U"):
        global_hdr = header_line
    else:
        global_hdr = None
    print(f"Probing {len(entries)} channels ({args.workers} workers, {args.timeout}s timeout)...")

    results = {}
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = {pool.submit(probe, e["url"], args.timeout): e for e in entries}
        for fut in as_completed(futs):
            e = futs[fut]
            results[e["url"]] = fut.result()

    for e in entries:
        if e["url"] in PROBE_EXEMPT_URLS:
            results[e["url"]] = True

    dead = [e for e in entries if not results[e["url"]]]
    print(f"  alive: {len(entries) - len(dead)}   dead: {len(dead)}")

    # --- quarantine resurrection: retest previously quarantined channels.
    # Any that probe live again return to the playlist; the rest stay
    # quarantined. Without this the playlist can only ever shrink.
    q_entries = []
    if os.path.exists(QUARANTINE):
        q_entries = parse_m3u(open(QUARANTINE, encoding="utf-8").read())
    in_playlist = {e["url"] for e in entries} | {norm_key(e["name"]) for e in entries}
    q_candidates = [q for q in q_entries
                    if q["url"] not in in_playlist
                    and norm_key(q["name"]) not in in_playlist]
    resurrected, q_still_dead = [], []
    if q_candidates:
        print(f"Retesting {len(q_candidates)} quarantined channels...")
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            qfuts = {pool.submit(probe, q["url"], args.timeout): q for q in q_candidates}
            for fut in as_completed(qfuts):
                q = qfuts[fut]
                (resurrected if fut.result() else q_still_dead).append(q)
        for q in resurrected:
            print(f"  resurrected: {q['name']}")

    if not dead and not resurrected:
        write_report(len(entries), [], [], args.dry_run)
        print("All streams healthy. Nothing to do.")
        return

    if args.dry_run:
        print("\nDEAD (dry run, no changes):")
        for e in dead:
            print(f"  [{e['group']}] {e['name']}  {e['url']}")
        if resurrected:
            print("\nWOULD RESURRECT (dry run, no changes):")
            for q in resurrected:
                print(f"  [{q['group']}] {q['name']}  {q['url']}")
        return

    if not args.offline and not refreshed:
        print("Refreshing source playlists...")
        refresh_raw()
    index = load_raw_index()
    print(f"Replacement index: {len(index)} channel names from {RAW_DIR}")

    replaced, quarantined, keep = [], [], []
    for e in entries:
        if results[e["url"]]:
            keep.append(e)
            continue
        cand, ratio = find_replacement(e["name"], index, args.min_ratio)
        if cand and cand != e["url"] and probe(cand, args.timeout):
            old = e["url"]
            e["url"] = cand
            keep.append(e)
            replaced.append((e["name"], old, cand, ratio))
            print(f"  replaced: {e['name']} (match {ratio:.0%})")
        else:
            quarantined.append(e)
            print(f"  quarantined: {e['name']}")

    # resurrected channels rejoin the playlist alongside the survivors
    keep.extend(resurrected)

    # write playlist in original order, stable groups
    order = {id(e): i for i, e in enumerate(entries)}
    keep.sort(key=lambda e: order.get(id(e), len(entries)))
    rotate_backup(args.playlist)
    with open(args.playlist, "w", encoding="utf-8") as f:
        f.write(serialize(keep, global_hdr or serialize.__defaults__[0]))
    # quarantine file is rewritten (not appended): still-dead holdovers plus
    # today's newly quarantined, deduped by URL
    remaining_q, seen_q = [], set()
    for q in q_still_dead + quarantined:
        if q["url"] not in seen_q:
            seen_q.add(q["url"])
            remaining_q.append(q)
    with open(QUARANTINE, "w", encoding="utf-8") as f:
        f.write(serialize(remaining_q))
    write_report(len(entries), dead, replaced, False, quarantined, resurrected)

def write_report(total, dead, replaced, dry, quarantined=None, resurrected=None):
    os.makedirs(REPORT_DIR, exist_ok=True)
    path = os.path.join(REPORT_DIR, f"{datetime.now():%Y-%m-%d}.txt")
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] "
                f"total={total} dead={len(dead)} replaced={len(replaced)} "
                f"quarantined={len(quarantined or [])} "
                f"resurrected={len(resurrected or [])}{' (dry-run)' if dry else ''}\n")
        for name, old, new, r in replaced:
            f.write(f"  REPLACED {name}\n    old: {redact_url(old)}\n"
                    f"    new: {redact_url(new)} (match {r:.0%})\n")
        for e in (quarantined or []):
            f.write(f"  QUARANTINED [{e['group']}] {e['name']}  {redact_url(e['url'])}\n")
        for e in (resurrected or []):
            f.write(f"  RESURRECTED [{e['group']}] {e['name']}  {redact_url(e['url'])}\n")
    print(f"Report: {path}")

def self_test():
    # name cleaning / normalization
    assert clean_name("Cartoon Network (United States) (720p) [Geo-blocked]") == "Cartoon Network"
    assert norm_key("Nick-Jr. Pluto TV (720p)") == norm_key("Nick Jr Pluto TV")
    # parse/serialize roundtrip
    sample = ('#EXTM3U\n# --- G1 (1) ---\n'
              '#EXTINF:-1 tvg-name="A" tvg-logo="l.png" group-title="G1",A\nhttp://x/a.m3u8\n')
    es = parse_m3u(sample)
    assert len(es) == 1 and es[0]["name"] == "A" and es[0]["group"] == "G1"
    assert "A" in serialize(es) and "http://x/a.m3u8" in serialize(es)
    # liveness logic
    assert looks_live(200, "application/vnd.apple.mpegurl", b"#EXTM3U\n#EXTINF:6,\nseg.ts")
    assert looks_live(200, "video/mp2t", b"\x47\x40\x00\x10")
    assert not looks_live(404, "text/html", b"#EXTM3U")
    assert not looks_live(200, "text/html", b"<!doctype html><html>error</html>")
    assert not looks_live(403, "application/vnd.apple.mpegurl", b"#EXTM3U")
    # master-variant extraction
    master = b'#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nvid/720p.m3u8\n'
    assert first_variant(master, "http://h/a.m3u8") == "http://h/vid/720p.m3u8"
    # fuzzy replacement
    fake = {norm_key("Cartoon Network West"): ["http://c/w"], norm_key("Boomerang"): ["http://b/"]}
    url, r = find_replacement("Cartoon Network West", fake, 0.85)
    assert url == "http://c/w" and r == 1.0
    url, r = find_replacement("Cartoon Network East", fake, 0.85)
    assert url == "http://c/w" and r >= 0.85
    assert find_replacement("Totally Unrelated Show", fake, 0.85)[0] is None
    # credential stripping: playlist output must never carry credential params
    assert strip_sensitive_params("https://h/x.m3u8?X-Plex-Token=SECRET&foo=bar") == "https://h/x.m3u8?foo=bar"
    assert strip_sensitive_params("https://h/x.m3u8?X-Plex-Token=SECRET") == "https://h/x.m3u8"
    assert strip_sensitive_params("https://h/x.m3u8") == "https://h/x.m3u8"
    _es = parse_m3u('#EXTM3U\n#EXTINF:-1 tvg-name="A" group-title="G",A\nhttps://h/a.m3u8?X-Plex-Token=SECRET\n')
    assert _es[0]["url"] == "https://h/a.m3u8"
    assert "SECRET" not in serialize(_es) and "X-Plex-Token" not in serialize(_es)
    # credential redaction for report output
    assert "SECRET" not in redact_url("https://h/x.m3u8?X-Plex-Token=SECRET&foo=bar")
    assert "foo=bar" in redact_url("https://h/x.m3u8?X-Plex-Token=SECRET&foo=bar")
    assert redact_url("https://h/x.m3u8") == "https://h/x.m3u8"
    # full-download regression: a source larger than the 256 KB probe cap
    # must download whole and parse to its full channel count
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    big = "#EXTM3U\n" + "".join(
        f'#EXTINF:-1 tvg-name="Ch {i}" group-title="G",Ch {i}\nhttp://x/{i}.m3u8\n'
        for i in range(4000))  # ~280 KB > 262144-byte cap
    class _H(BaseHTTPRequestHandler):
        def do_GET(self):
            body = big.encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *a):
            pass
    srv = HTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}/big.m3u"
        _, _, data, _ = fetch_full(url, 10)
        assert len(data) == len(big.encode()), (len(data), len(big.encode()))
        assert len(parse_m3u(data.decode())) == 4000
        _, _, capped, _ = fetch(url, 10)
        assert len(capped) == 262144  # probe path still caps reads
    finally:
        srv.shutdown()
    print("self-test: all assertions passed")

def main():
    global PLAYLIST
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--playlist", default=PLAYLIST)
    p.add_argument("--raw-dir", default=RAW_DIR)
    p.add_argument("--timeout", type=int, default=12)
    p.add_argument("--workers", type=int, default=20)
    p.add_argument("--min-ratio", type=float, default=0.85)
    p.add_argument("--offline", action="store_true", help="use cached raw playlists")
    p.add_argument("--probe-only", action="store_true",
                   help="skip the source rebuild; only probe/repair the existing playlist")
    p.add_argument("--refresh-only", action="store_true",
                   help="download source playlists into raw/ and exit")
    p.add_argument("--dry-run", action="store_true", help="report dead streams only")
    p.add_argument("--self-test", action="store_true")
    args = p.parse_args()
    PLAYLIST = args.playlist
    if args.raw_dir != RAW_DIR:
        globals()["RAW_DIR"] = args.raw_dir
    if args.self_test:
        self_test()
        return
    if args.refresh_only:
        print("Refreshing source playlists...")
        refresh_raw()
        print(f"Sources downloaded to {RAW_DIR}")
        return
    run(args)

if __name__ == "__main__":
    main()
