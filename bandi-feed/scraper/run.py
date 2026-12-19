#!/usr/bin/env python3
"""Scraper di bandi e notizie sulla formazione.

  python scraper/run.py raccogli   legge le fonti, scrive data/candidates.json (solo pagine NUOVE e datate)
  python scraper/run.py unisci     unisce l'analisi di Claude (data/analysis.json) all'archivio data/items.json
Senza argomenti esegue prima raccogli e poi unisci (uso locale, senza analisi di Claude).
"""
import datetime as dt, email.utils, io, json, os, re, sys, time
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests, yaml
from bs4 import BeautifulSoup
from pypdf import PdfReader

ROOT = Path(__file__).resolve().parent.parent
CFG = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
AN = CFG["analysis"]
DATA = ROOT / "data"
ITEMS_F, SEEN_F, CAND_F, AN_F = (DATA / n for n in ("items.json", "seen.json", "candidates.json", "analysis.json"))
TODAY = dt.date.today().isoformat()
CUTOFF = (dt.date.today() - dt.timedelta(days=CFG.get("max_giorni", 183))).isoformat()
FIELDS = ("ente", "tipo", "destinatari", "scadenza", "importo", "sintesi", "rilevanza", "perche", "ruoli")
SKIP_EXT = (".pdf", ".zip", ".jpg", ".png", ".doc", ".docx", ".xls", ".xlsx")
MESI = {m: i for i, m in enumerate("gennaio febbraio marzo aprile maggio giugno luglio agosto settembre ottobre novembre dicembre".split(), 1)}
S = requests.Session()
S.headers["User-Agent"] = CFG.get("user_agent", "bandi-feed")


def load(path, default):
    return json.loads(path.read_text("utf-8")) if path.exists() else default


def get(url):
    """GET con 3 tentativi sui timeout/errori di connessione (403/404 non si ripetono)."""
    for attempt in range(3):
        try:
            r = S.get(url, timeout=(15, 60))
            r.raise_for_status()
            time.sleep(CFG.get("delay", 1))
            return r
        except (requests.ConnectionError, requests.Timeout):
            if attempt == 2:
                raise
            time.sleep(4 * (attempt + 1))


# ---------- criteri e filtro ----------
def pat(t):
    t = t.lower()
    return r"\b" + re.escape(t) + (r"\b" if len(t) <= 4 and t[-1].isalnum() else "")


def text_hits(text):
    """(punti, criteri trovati, posizione del primo): ogni criterio conta una sola volta."""
    low, pts, terms, pos = text.lower(), 0, [], None
    for g in CFG["priority"]:
        for crit in g["termini"]:
            variants = crit if isinstance(crit, list) else [crit]
            ms = [m for m in (re.search(pat(v), low) for v in variants) if m]
            if ms:
                pts += g["peso"]
                terms.append(variants[0])
                if pos is None:
                    pos = min(m.start() for m in ms)
    return pts, terms, pos


def find_snippet(text, width=300):
    """(estratto, criterio) se il testo supera la soglia; None se è fuori tema."""
    pts, terms, pos = text_hits(text)
    if pts < CFG.get("soglia", 2):
        return None
    a, b = max(0, pos - width), min(len(text), pos + width)
    return " ".join(text[a:b].split()), terms[0]


# ---------- date ----------
DATE = re.compile(r"\b(\d{1,2})[/.](\d{1,2})[/.](20\d\d)\b|\b(\d{1,2})(?:°|º)? (" + "|".join(MESI) + r") (20\d\d)\b")
DL_KW = re.compile(r"scadenz|entro il|entro e non oltre|fino al|sino al|termine|chiusura")
PUB_META = {"article:published_time", "og:article:published_time", "datepublished", "dc.date.issued",
            "dcterms.created", "dc.date", "date", "pubdate", "publish_date"}


def date_matches(text):
    out = []
    for m in DATE.finditer(text.lower()):
        d, mo, y = (int(m[1]), int(m[2]), int(m[3])) if m[1] else (int(m[4]), MESI[m[5]], int(m[6]))
        try:
            out.append((dt.date(y, mo, d).isoformat(), m.start()))
        except ValueError:
            pass
    return out


def dates_in(text):
    return [d for d, _ in date_matches(text)]


def norm(v):
    """Data ISO (non futura) da '2026-12-15T10:00', '15/12/2026' o 'Tue, 15 Dec 2026'; None se non valida."""
    v = str(v or "").strip()
    d = v[:10] if re.match(r"20\d\d-\d\d-\d\d", v) else (dates_in(v) or [None])[0]
    if not d:
        try:
            d = email.utils.parsedate_to_datetime(v).date().isoformat()
        except Exception:
            return None
    return d if d <= TODAY else None


def iso(v):
    return v if isinstance(v, str) and re.fullmatch(r"20\d\d-\d\d-\d\d", v) else None


def find_key(o, key):
    if isinstance(o, dict):
        if key in o:
            return o[key]
        o = list(o.values())
    if isinstance(o, list):
        for v in o:
            r = find_key(v, key)
            if r:
                return r


def meta_date(soup):
    """Data di PUBBLICAZIONE dichiarata nella pagina (meta, JSON-LD, <time>); mai quella di modifica."""
    for m in soup.find_all("meta"):
        if (m.get("property") or m.get("name") or m.get("itemprop") or "").lower() in PUB_META and norm(m.get("content")):
            return norm(m["content"])
    for sc in soup.find_all("script", type="application/ld+json"):
        try:
            v = find_key(json.loads(sc.string or ""), "datePublished")
        except ValueError:
            continue
        if norm(v):
            return norm(v)
    t = soup.find("time", attrs={"itemprop": "datePublished"}) or soup.find("time", attrs={"datetime": True})
    return norm(t.get("datetime")) if t else None


def text_date(lead):
    """Data dal testo: 'Pubblicato il ...' oppure la data subito sotto il titolo (se non è una scadenza)."""
    low = lead.lower()
    for m in re.finditer(r"pubblicat|data di pubblicazione", low):
        ds = [d for d in dates_in(low[m.start(): m.start() + 70]) if d <= TODAY]
        if ds:
            return ds[0]
    for d, pos in date_matches(low[:400]):
        if d <= TODAY and not DL_KW.search(low[max(0, pos - 40): pos]):
            return d
    return None


def ctx_date(a):
    """Data scritta accanto al link nella pagina elenco, se c'è."""
    for p in list(a.parents)[:3]:
        txt = p.get_text(" ")
        if len(txt) > 500 or len({x["href"] for x in p.find_all("a", href=True)}) > 1:
            break                      # il contenitore ha più notizie: la data non sarebbe di questo link
        ds = [d for d in dates_in(txt) if d <= TODAY]
        if ds:
            return ds[0]
    return None


def find_deadline(text):
    """Data più lontana citata vicino a 'scadenza', 'entro il', 'fino al'...; None se non c'è."""
    low, found = text.lower(), []
    for m in DL_KW.finditer(low):
        found += dates_in(low[m.start(): m.end() + 90])
    return max(found) if found else None


def read_feed(url):
    """[(link, titolo, data pubblicazione)] da un feed RSS/Atom; [] se non leggibile."""
    try:
        root = ET.fromstring(get(url).content)
    except Exception:
        return []
    out = []
    for it in root.iter():
        if it.tag.split("}")[-1] not in ("item", "entry"):
            continue
        g = lambda n: next((c for c in it if c.tag.split("}")[-1] == n), None)
        link, title = g("link"), g("title")
        href = ((link.get("href") or link.text or "") if link is not None else "").strip()
        d = g("pubDate") if g("pubDate") is not None else g("published") if g("published") is not None else g("date")
        if href:
            out.append((href, (title.text or "").strip() if title is not None else "", norm(d.text) if d is not None else None))
    return out


def keep(it):
    """Tiene la notizia se non è scaduta e non è più vecchia di max_giorni."""
    return it["found"] >= CUTOFF and not (it.get("scadenza") and it["scadenza"] < TODAY)


# ---------- fonti ----------
def scrape_burc(src, seen):
    soup = BeautifulSoup(get(src["url"]).text, "html.parser")
    a = soup.find("a", href=re.compile("BurcPdfOutput"))        # il primo è il più recente
    if not a:
        print("  nessun bollettino trovato")
        return []
    pdf = urljoin(src["url"], a["href"]).split(";jsessionid")[0]
    stem = pdf.rsplit("/", 1)[-1].removesuffix(".pdf")           # Burc_2026_12_14_15_38
    if stem in seen:
        print(f"  {stem}: già analizzato (nessun nuovo bollettino)")
        return []
    y, mo, d = stem.split("_")[1:4]
    date = f"{y}-{int(mo):02d}-{int(d):02d}"
    if date < CUTOFF:
        seen.add(stem)
        return []
    row = a.find_parent(["tr", "li", "div"])
    m = re.search(r"BURC n\.\s*(\d+)", row.get_text(" ") if row else "")
    label = f"BURC n. {m.group(1)}" if m else stem
    pages = [p.extract_text() or "" for p in PdfReader(io.BytesIO(get(pdf).content)).pages]
    out = []
    for n in [n for n, t in enumerate(pages) if find_snippet(t)][: src["max_pages"]]:
        text = pages[n] + "\n" + (pages[n + 1] if n + 1 < len(pages) else "")   # gli avvisi continuano
        out.append({"id": f"{pdf}#page={n + 1}", "source": src["name"], "url": f"{pdf}#page={n + 1}", "found": date,
                    "title": f"{label}, pag. {n + 1}", "testo": " ".join(text.split())[:4000],
                    "snippet": find_snippet(text)[0], "multi": True, "_seen": stem})
    if not out:
        seen.add(stem)
    print(f"  {label} del {date}: {len(pages)} pagine, {len(out)} candidate")
    return out


def scrape_site(src, seen):
    hosts = src.get("hosts") or [urlparse(src["url"]).netloc.removeprefix("www.")]
    pats = [re.compile(p) for p in src.get("link_patterns", [])]
    ok_host = lambda u: any(urlparse(u).netloc.removeprefix("www.").endswith(x) for x in hosts)
    cand, feeds = {}, list(src.get("feeds", []))
    for lp in src["listing_pages"]:
        try:
            soup = BeautifulSoup(get(lp).text, "html.parser")
        except Exception as e:
            print(f"  {lp}: {e}")
            continue
        for l in soup.find_all("link", href=True):                # feed RSS/Atom dichiarato dalla pagina
            if "alternate" in (l.get("rel") or []) and re.search("rss|atom", l.get("type") or ""):
                feeds.append(urljoin(lp, l["href"]))
        for a in soup.find_all("a", href=True):
            u = urljoin(lp, a["href"]).split("#")[0].split("?")[0]
            ok = any(p.search(u) for p in pats) if pats else len(a.get_text(strip=True)) >= 30
            if ok and ok_host(u) and u != lp and not u.lower().endswith(SKIP_EXT):
                cand.setdefault(u, {"date": ctx_date(a)})
    for f in dict.fromkeys(feeds):
        for link, _t, d in read_feed(f):
            if ok_host(link) and not link.lower().endswith(SKIP_EXT):
                cand.setdefault(link, {})
                if d:
                    cand[link]["date"] = d
    gia = sum(1 for u in cand if u in seen)
    new, vecchie, fuori, senza = [u for u in cand if u not in seen], 0, [], []
    for u in list(new):                    # data già nota dall'elenco o dal feed: se troppo vecchia, non scarico nemmeno la pagina
        if cand[u].get("date") and cand[u]["date"] < CUTOFF:
            seen.add(u)
            vecchie += 1
            new.remove(u)
    new.sort(key=lambda u: cand[u].get("date") or "", reverse=True)    # prima le più recenti
    todo, out = new[: src["max_pages_per_run"]], []
    for u in todo:
        try:
            soup = BeautifulSoup(get(u).text, "html.parser")
            md = meta_date(soup)
            for t in soup(["nav", "header", "footer", "script", "style"]):
                t.decompose()
            h1 = soup.find("h1")
            title = " ".join(h1.get_text().split()) if h1 else u
            box = soup.find("main") or soup.find("article") or soup
            lead = " ".join(box.get_text(" ").split())
            pd, sd = md or cand[u].get("date") or text_date(lead[:4000]), False
            if not pd:
                if not src.get("accetta_senza_data", CFG.get("accetta_senza_data", True)):
                    seen.add(u)
                    senza.append(title)
                    continue
                pd, sd = TODAY, True
            if pd < CUTOFF:
                seen.add(u)
                vecchie += 1
                continue
            meta = soup.find("meta", attrs={"name": "description"})
            text = f"{title}. {meta.get('content', '') if meta else ''} {soup.get_text(' ')}"
            hit = find_snippet(text)
            if not hit:
                seen.add(u)
                fuori.append((title, text_hits(text)[0]))
                continue
            paras = [" ".join(p.get_text(" ").split()) for p in box.find_all("p")]
            body = " ".join(p for p in paras if len(p) >= 60)[:1500] or hit[0]   # parte dal primo paragrafo vero
            out.append({"id": u, "source": src["name"], "url": u, "found": pd, "title": title, "testo": body,
                        "snippet": hit[0], "termini": text_hits(text)[1], "full": True,
                        "scadenza": find_deadline(text), "senza_data": sd, "_seen": u})
        except Exception as e:
            print(f"  {u}: {e}")
    print(f"  {len(cand)} link ({gia} già letti), {len(todo)} nuovi letti: {len(out)} candidati, {len(fuori)} fuori tema, "
          f"{vecchie} oltre {CFG.get('max_giorni', 183)} giorni, {len(senza)} escluse perché senza data, "
          f"{sum(c['senza_data'] for c in out)} candidati datati alla rilevazione")
    for t, p in fuori[:2]:
        print(f"    fuori tema ({p} pt): {t[:70]}")
    for t in senza[:2]:
        print(f"    senza data: {t[:70]}")
    return out


# ---------- punteggio ----------
def score(it):
    """Criteri soddisfatti = criteri distinti trovati: 3+ alta (verde), 2 media (arancione), 1 bassa (gialla)."""
    text = " ".join(str(it.get(k) or "") for k in ("title", "sintesi", "snippet", "perche", "testo")).lower()
    if not it.get("full"):
        it["termini"] = text_hits(text)[1]
    it["scadenza"] = iso(it.get("scadenza")) or find_deadline(text)
    it["termini"] = list(dict.fromkeys(it.get("termini") or []))
    n = len(it["termini"])
    it["criteri"] = it["punteggio"] = n
    it["priorita"] = "alta" if n >= 3 else "media" if n == 2 else "bassa"
    r = {x for x in (it.get("ruoli") or []) if x in CFG["ruoli"]}
    for ruolo, termini in CFG["ruoli"].items():
        if any(re.search(pat(t), text) for t in termini):
            r.add(ruolo)
    it["ruoli"] = sorted(r)


# ---------- fasi ----------
def raccogli():
    seen = set(load(SEEN_F, []))
    cands = []
    for src in CFG["sources"]:
        print(src["name"])
        try:
            new = {"burc": scrape_burc, "site": scrape_site}[src["type"]](src, seen)
        except Exception as e:              # una fonte rotta non ferma le altre
            print(f"  ERRORE: {e}")
            continue
        for c in new:
            c.setdefault("regione", src.get("regione"))
            c.setdefault("tema", src.get("tema"))
            c.setdefault("termini", text_hits(c["testo"])[1])
        cands += new
    cands.sort(key=lambda c: (len(c["termini"]), c["found"]), reverse=True)
    cap = CFG.get("max_candidati", 40)
    for c in cands[:cap]:
        seen.add(c.pop("_seen"))
    for c in cands[cap:]:                   # oltre il limite: restano da leggere alla prossima esecuzione
        c.pop("_seen")
    DATA.mkdir(exist_ok=True)
    CAND_F.write_text(json.dumps(cands[:cap], ensure_ascii=False, indent=1), "utf-8")
    SEEN_F.write_text(json.dumps(sorted(seen), indent=0), "utf-8")
    print(f"Candidati da valutare: {len(cands[:cap])} (rimandati: {len(cands[cap:])})")
    if os.environ.get("GITHUB_OUTPUT"):
        open(os.environ["GITHUB_OUTPUT"], "a").write(f"n={len(cands[:cap])}\n")


def unisci():
    items, cands = load(ITEMS_F, []), {c["id"]: c for c in load(CAND_F, [])}
    try:
        analysis = load(AN_F, None)
    except ValueError:
        analysis = None
    by_id = {}
    for e in analysis if isinstance(analysis, list) else []:
        if isinstance(e, dict) and e.get("id") in cands:
            by_id.setdefault(e["id"], []).append(e)
    print("Analisi di Claude:", "disponibile" if by_id else "NON disponibile (si tengono gli estratti)")
    new, scartati, senza = [], 0, 0
    for cid, c in cands.items():
        base = {k: v for k, v in c.items() if k != "multi"}
        if not by_id.get(cid):              # nessuna analisi: resta l'estratto trovato dal filtro
            senza += 1
            new.append({**base, "testo": c["snippet"] if c.get("multi") else c["testo"]})
            continue
        for e in by_id[cid]:
            try:
                if e.get("rilevante") is False or int(e.get("rilevanza") or 0) < AN.get("min_rilevanza", 2):
                    scartati += 1
                    continue
            except (TypeError, ValueError):
                scartati += 1
                continue
            it = {**base, **{k: e.get(k) for k in FIELDS}}
            it["scadenza"] = iso(e.get("scadenza")) or (None if c.get("multi") else c.get("scadenza"))
            if c.get("multi"):
                it["title"] = e.get("titolo") or c["title"]
                it["testo"] = e.get("estratto") or c["snippet"]
                it["id"] = f"{cid}::{str(it['title'])[:80]}"
                it["full"] = False
                it.pop("termini", None)
            new.append(it)
    known = {i["id"] for i in items}
    items += [i for i in new if i["id"] not in known]
    for i in items:
        score(i)
    n0 = len(items)
    items = [i for i in items if keep(i)]
    items.sort(key=lambda i: (i["found"], i.get("criteri") or 0), reverse=True)
    ITEMS_F.write_text(json.dumps(items, ensure_ascii=False, indent=1), "utf-8")
    for f in (CAND_F, AN_F):
        f.unlink(missing_ok=True)
    print(f"Nuove: {len(new)} (scartate da Claude: {scartati}, senza analisi: {senza}). "
          f"Rimosse {n0 - len(items)} scadute o oltre {CFG.get('max_giorni', 183)} giorni. In archivio: {len(items)}")


if __name__ == "__main__":
    fase = sys.argv[1] if len(sys.argv) > 1 else "tutto"
    if fase in ("raccogli", "tutto"):
        raccogli()
    if fase in ("unisci", "tutto"):
        unisci()
