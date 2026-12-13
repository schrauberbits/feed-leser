#!/usr/bin/env python3
"""Feed-Leser: holt alle Feeds, gruppiert ähnliche Meldungen ohne Sprachmodell und schreibt news.json.

Aufruf: python scripts/abruf.py --feeds feeds.json --daten <ordner> [--ohne-modell-test]

Im Ordner <daten> liegen der Stand des letzten Laufs (zustand.json, vektoren.npz) und das Ergebnis news.json.
Gruppiert wird mit einem kleinen Ähnlichkeitsmodell (fastembed, paraphrase-multilingual-MiniLM-L12-v2):
Es übersetzt Schlagzeile und Teaser in Zahlen, ähnliche Meldungen liegen nah beieinander. Es schreibt keine Texte.
"""
import argparse, calendar, concurrent.futures as cf, hashlib, html, json, os, re, sys, time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin

import feedparser
import numpy as np
import requests

MODELL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
UA = "Mozilla/5.0 (compatible; Feed-Leser/1.0; +https://github.com/schrauberbits/feed-leser)"
JETZT = int(time.time() * 1000)
TAG = 86400 * 1000


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def text(s):
    """HTML entfernen, Entities auflösen, Leerraum glätten. Kein Kürzen."""
    s = re.sub(r"(?is)<(script|style).*?</\1>", " ", s or "")
    s = re.sub(r"(?s)<[^>]+>", " ", s)
    s = html.unescape(s)
    s = re.sub(r"\[\s*mehr\s*\]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def bild(e):
    for k in ("media_thumbnail", "media_content"):
        for m in e.get(k) or []:
            u = m.get("url")
            if u and (m.get("medium") in (None, "image") or re.search(r"\.(jpe?g|png|webp|gif)", u, re.I)):
                return u
    for l in e.get("links") or []:
        if l.get("rel") == "enclosure" and str(l.get("type", "")).startswith("image"):
            return l.get("href")
    for l in e.get("enclosures") or []:
        if str(l.get("type", "")).startswith("image"):
            return l.get("href")
    roh = (e.get("summary") or "") + " ".join(c.get("value", "") for c in e.get("content") or [])
    m = re.search(r'<img[^>]+src=["\']([^"\']+)["\']', roh, re.I)
    return html.unescape(m.group(1)) if m else None


def zeit(e, fallback):
    for k in ("published_parsed", "updated_parsed"):
        t = e.get(k)
        if t:
            return min(calendar.timegm(t) * 1000, JETZT)   # feedparser liefert UTC
    for k in ("published", "updated"):
        try:
            return min(int(parsedate_to_datetime(e[k]).timestamp() * 1000), JETZT)
        except Exception:
            pass
    return fallback


def teaser(e):
    s = text(e.get("summary") or "")
    if not s:
        for c in e.get("content") or []:
            s = text(c.get("value", ""))
            if s:
                break
    return s


def logo(p, basis, roh=b""):
    """Logo der Nachrichtenseite aus dem Feed: RSS <image>, Atom <logo> oder <icon>, iTunes-Bild;
    relative Adressen aufgelöst. Für RSS 1.0 (RDF), dessen <image> feedparser nicht ausliest, wird der Feedkopf
    (alles vor dem ersten Beitrag) direkt durchsucht."""
    f = p.feed or {}
    bild_ = f.get("image") or {}
    for u in (bild_.get("href"), bild_.get("url"), f.get("logo"), f.get("icon")):
        if isinstance(u, str) and u.strip():
            return urljoin(basis, u.strip())
    kopf = roh.decode("utf-8", "replace") if isinstance(roh, bytes) else (roh or "")
    m = re.search(r"<(?:\w+:)?(?:item|entry)[\s>]", kopf)
    kopf = kopf[:m.start()] if m else kopf
    for muster in (r"<(?:\w+:)?image\b[^>]*>.*?<(?:\w+:)?url>\s*(?:<!\[CDATA\[)?\s*([^<\]\s]+)",
                   r"<(?:\w+:)?image\b[^>]*\brdf:resource=[\"']([^\"']+)",
                   r"<itunes:image\b[^>]*\bhref=[\"']([^\"']+)"):
        m = re.search(muster, kopf, re.I | re.S)
        if m:
            return urljoin(basis, html.unescape(m.group(1).strip()))
    return ""


def seitensymbol(seite):
    """Ersatz, wenn der Feed kein Logo nennt: Symbol der Startseite (apple-touch-icon vor icon), sonst ""."""
    try:
        r = requests.get(seite, headers={"User-Agent": UA, "Accept": "text/html,*/*"}, timeout=20)
        r.raise_for_status()
        kopf = r.text[:300000]
        funde = []
        for tag in re.findall(r"<link\b[^>]*>", kopf, re.I):
            rel = re.search(r"\brel=[\"']([^\"']+)", tag, re.I)
            href = re.search(r"\bhref=[\"']([^\"']+)", tag, re.I)
            if not rel or not href or "icon" not in rel.group(1).lower() or "mask" in rel.group(1).lower():
                continue
            groesse = max([int(x) for x in re.findall(r"(\d+)x\d+", tag)] or [0])
            vorrang = 2 if "apple-touch-icon" in rel.group(1).lower() else 1
            funde.append((vorrang, groesse, urljoin(r.url, html.unescape(href.group(1).strip()))))
        return max(funde)[2] if funde else ""
    except Exception as ex:
        log("SYMBOL", seite, f"{type(ex).__name__}: {ex}"[:200])
        return ""


def hole(feed, alt):
    """Ein Feed: liefert (url, eintraege|None, fehler|None, etag, modified, kopf) mit kopf = {logo, link} oder None."""
    kopf = {"User-Agent": UA, "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*"}
    # Bedingt abrufen erst, wenn das Logo schon einmal gelesen wurde; sonst käme bei 304 nie ein Feedkopf an.
    if "logo" in alt:
        if alt.get("etag"):
            kopf["If-None-Match"] = alt["etag"]
        if alt.get("modified"):
            kopf["If-Modified-Since"] = alt["modified"]
    try:
        r = requests.get(feed["url"], headers=kopf, timeout=25)
        if r.status_code == 304:
            return feed["url"], [], None, alt.get("etag"), alt.get("modified"), None
        r.raise_for_status()
        p = feedparser.parse(r.content)
        if p.bozo and not p.entries:
            return feed["url"], None, f"kein lesbarer Feed ({type(p.bozo_exception).__name__})", None, None, None
        link = (p.feed or {}).get("link") or ""
        info = {"logo": logo(p, link or feed["url"], r.content), "link": urljoin(feed["url"], link) if link else ""}
        return feed["url"], p.entries, None, r.headers.get("ETag"), r.headers.get("Last-Modified"), info
    except Exception as ex:
        return feed["url"], None, f"{type(ex).__name__}: {ex}"[:300], None, None, None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--feeds", required=True)
    ap.add_argument("--daten", required=True)
    ap.add_argument("--ohne-modell-test", action="store_true", help="nur für Tests: Zufallsvektoren statt Modell")
    a = ap.parse_args()

    cfg = json.load(open(a.feeds, encoding="utf-8"))
    feeds = cfg["feeds"]
    tage = cfg.get("tage", 7)
    schwelle = cfg.get("aehnlichkeit", 0.72)
    fenster = cfg.get("gruppenfenster_stunden", 48) * 3600 * 1000
    gem_max = cfg.get("gems_max_pro_woche", 3)

    os.makedirs(a.daten, exist_ok=True)
    zpfad = os.path.join(a.daten, "zustand.json")
    z = json.load(open(zpfad, encoding="utf-8")) if os.path.exists(zpfad) else {}
    artikel = z.get("artikel", {})          # id -> {t,l,s,b,f,p,g(ruppe)}
    fstat = z.get("feeds", {})              # url -> {etag, modified, fehler, fehlerSeit, letzterErfolg}
    gruppen = z.get("gruppen", {})          # gid -> {c: Mittelpunkt (Liste), n, letzte}

    # 1) Feeds holen (parallel)
    neu = []
    with cf.ThreadPoolExecutor(max_workers=16) as ex:
        for url, eintraege, fehler, etag, mod, info in ex.map(lambda f: hole(f, fstat.get(f["url"], {})), feeds):
            st = fstat.setdefault(url, {})
            if fehler:
                st["fehler"] = fehler
                st.setdefault("fehlerSeit", JETZT)
                log("FEHLER", url, fehler)
                continue
            st.pop("fehler", None); st.pop("fehlerSeit", None)
            st["letzterErfolg"] = JETZT
            st["etag"], st["modified"] = etag, mod
            if info is not None:
                st["logo"], st["link"] = info["logo"], info["link"]
            fi = next(i for i, f in enumerate(feeds) if f["url"] == url)
            for e in eintraege:
                link = e.get("link") or e.get("id")
                titel = text(e.get("title") or "")
                if not link or not titel:
                    continue
                aid = hashlib.sha1(link.encode("utf-8")).hexdigest()[:12]
                if aid in artikel:
                    artikel[aid]["f"] = fi
                    continue
                artikel[aid] = {"t": titel, "l": link, "s": teaser(e), "b": bild(e), "f": fi,
                                "p": zeit(e, JETZT), "e": JETZT}
                neu.append(aid)

    # 1b) Feeds ohne Logo: Symbol der Startseite, höchstens einmal am Tag neu nachsehen
    def startseite(f):
        st = fstat.get(f["url"], {})
        basis = st.get("link") or f["url"]
        m = re.match(r"https?://[^/]+", basis)
        return m.group(0) + "/" if m else None
    offen_ = [f for f in feeds if fstat.get(f["url"], {}).get("letzterErfolg") and not fstat[f["url"]].get("logo")
              and fstat[f["url"]].get("symbolGeprueft", 0) < JETZT - TAG and startseite(f)]
    if offen_:
        with cf.ThreadPoolExecutor(max_workers=8) as ex:
            for f, sym in zip(offen_, ex.map(lambda f: seitensymbol(startseite(f)), offen_)):
                fstat[f["url"]]["symbol"] = sym
                fstat[f["url"]]["symbolGeprueft"] = JETZT

    # 2) Alte Artikel entfernen (Fenster: tage)
    grenze = JETZT - tage * TAG
    for aid in [k for k, v in artikel.items() if v["p"] < grenze]:
        del artikel[aid]
    # Artikel nicht mehr abonnierter Feeds entfernen
    urls = {f["url"] for f in feeds}
    for k in [k for k in fstat if k not in urls]:
        del fstat[k]

    # 3) Vektoren (nur für neue Artikel rechnen, alte aus dem Speicher)
    vpfad = os.path.join(a.daten, "vektoren.npz")
    vek = {}
    if os.path.exists(vpfad):
        d = np.load(vpfad, allow_pickle=False)
        vek = {i: v for i, v in zip(d["ids"].tolist(), d["v"])}
    fehlt = [aid for aid in artikel if aid not in vek]
    if fehlt:
        texte = [artikel[i]["t"] + ". " + artikel[i]["s"] for i in fehlt]
        if a.ohne_modell_test:
            mat = np.zeros((len(fehlt), 384))       # Test: Wörter-Hash statt Modell
            for r, t in enumerate(texte):
                for w in re.findall(r"\w{4,}", t.lower()):
                    mat[r, int(hashlib.md5(w[:6].encode()).hexdigest(), 16) % 384] += 1
            mat += 1e-6
        else:
            from fastembed import TextEmbedding
            mat = np.array(list(TextEmbedding(MODELL, cache_dir=os.environ.get("FASTEMBED_CACHE_PATH")).embed(texte, batch_size=64)))
        mat = mat / np.linalg.norm(mat, axis=1, keepdims=True)
        for i, v in zip(fehlt, mat.astype(np.float32)):
            vek[i] = v
    vek = {i: v for i, v in vek.items() if i in artikel}
    ids = list(vek)
    np.savez_compressed(vpfad, ids=np.array(ids), v=np.array([vek[i] for i in ids], dtype=np.float32).reshape(len(ids), -1))

    # 4) Gruppieren: neue Artikel der Zeit nach einer passenden Gruppe zuordnen, sonst eigene Gruppe.
    #    Bestehende Zuordnungen bleiben stabil, damit „gelesen“ und „N neu“ verlässlich sind.
    for gid in list(gruppen):
        gruppen[gid]["c"] = np.array(gruppen[gid]["c"], dtype=np.float32)
    for aid in sorted((i for i in artikel if "g" not in artikel[i]), key=lambda i: artikel[i]["p"]):
        v, p = vek[aid], artikel[aid]["p"]
        best, bsim = None, schwelle
        for gid, g in gruppen.items():
            if abs(p - g["letzte"]) > fenster:
                continue
            sim = float(np.dot(v, g["c"]) / (np.linalg.norm(g["c"]) or 1))
            if sim >= bsim:
                best, bsim = gid, sim
        if best is None:
            best = "g" + aid
            gruppen[best] = {"c": v.copy(), "n": 0, "letzte": p}
        g = gruppen[best]
        g["c"] = (g["c"] * g["n"] + v) / (g["n"] + 1)
        g["n"] += 1
        g["letzte"] = max(g["letzte"], p)
        artikel[aid]["g"] = best

    mitglieder = {}
    for aid, x in artikel.items():
        mitglieder.setdefault(x["g"], []).append(aid)
    gruppen = {gid: g for gid, g in gruppen.items() if gid in mitglieder}

    # 5) Feed-Status und Gems (Feeds mit höchstens gem_max Beiträgen in den letzten 7 Tagen)
    woche = JETZT - 7 * TAG
    zaehl = {}
    for x in artikel.values():
        if x["p"] >= woche:
            zaehl[x["f"]] = zaehl.get(x["f"], 0) + 1
    fout = []
    for i, f in enumerate(feeds):
        st = fstat.get(f["url"], {})
        n = zaehl.get(i, 0)
        fout.append({"name": f["name"], "url": f["url"], "seite": f.get("seite", "Allgemein"),
                     "fehler": st.get("fehler"), "fehlerSeit": st.get("fehlerSeit"),
                     "letzterErfolg": st.get("letzterErfolg"), "beitraege7": n,
                     "logo": st.get("logo") or st.get("symbol") or None, "link": st.get("link") or None,
                     "gem": bool(st.get("letzterErfolg")) and n <= gem_max})

    gout = []
    for gid, ms in mitglieder.items():
        ms.sort(key=lambda i: artikel[i]["p"], reverse=True)
        c = gruppen[gid]["c"]
        mitte = max(ms, key=lambda i: float(np.dot(vek[i], c)))   # Schlagzeile, die dem Kern am nächsten liegt
        gout.append({"id": gid, "titel": artikel[mitte]["t"], "a": ms})

    news = {"stand": JETZT, "feeds": fout, "gruppen": gout,
            "artikel": {k: {kk: vv for kk, vv in v.items() if kk not in ("g", "e")} for k, v in artikel.items()}}
    with open(os.path.join(a.daten, "news.json"), "w", encoding="utf-8") as fh:
        json.dump(news, fh, ensure_ascii=False, separators=(",", ":"))
    for g in gruppen.values():
        g["c"] = [round(float(x), 5) for x in g["c"]]
    with open(zpfad, "w", encoding="utf-8") as fh:
        json.dump({"artikel": artikel, "feeds": fstat, "gruppen": gruppen}, fh, ensure_ascii=False, separators=(",", ":"))

    mehr = sum(1 for g in gout if len(g["a"]) > 1)
    log(f"OK {len(feeds)} Feeds, {sum(1 for f in fout if f['fehler'])} mit Fehler, {len(neu)} neu, "
        f"{len(artikel)} Artikel, {mehr} Themen mit mehreren Meldungen")


if __name__ == "__main__":
    main()
