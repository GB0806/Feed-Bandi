#!/usr/bin/env python3
"""Legge le fonti in config.yaml, analizza con Claude e aggiorna data/items.json."""
import datetime as dt, io, json, re, time
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests, yaml
from bs4 import BeautifulSoup
from pypdf import PdfReader

import analyze

ROOT = Path(__file__).resolve().parent.parent
CFG = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
AN = CFG["analysis"]
ITEMS_F, SEEN_F = ROOT / "data" / "items.json", ROOT / "data" / "seen.json"
def pat(t):
    t = t.lower()
    return r"\b" + re.escape(t) + (r"\b" if len(t) <= 4 and t[-1].isalnum() else "")


TODAY = dt.date.today().isoformat()
FIELDS = ("ente", "tipo", "destinatari", "scadenza", "importo", "sintesi", "rilevanza", "perche", "ruoli")
S = requests.Session()
S.headers["User-Agent"] = CFG.get("user_agent", "bandi-feed")


def get(url):
    """GET con 3 tentativi sui timeout/errori di connessione (gli errori HTTP come 403/404 non si ripetono)."""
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


MESI = {m: i for i, m in enumerate("gennaio febbraio marzo aprile maggio giugno luglio agosto settembre ottobre novembre dicembre".split(), 1)}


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
    """(estratto, criterio) se il testo supera la soglia; l'estratto è centrato sul criterio più pesante."""
    pts, terms, pos = text_hits(text)
    if pts < CFG.get("soglia", 2):
        return None
    a, b = max(0, pos - width), min(len(text), pos + width)
    return " ".join(text[a:b].split()), terms[0]


def page_date(soup, text):
    """Data di pubblicazione da meta, <time> o prima data nel testo; None se non trovata."""
    for tag in (soup.find("meta", attrs={"property": "article:published_time"}),
                soup.find("time", attrs={"datetime": True})):
        v = (tag.get("content") or tag.get("datetime")) if tag else None
        if v and re.match(r"20\d\d-\d\d-\d\d", v) and v[:10] <= TODAY:
            return v[:10]
    head = text[:3000].lower()
    m = re.search(r"\b(\d{1,2})[/.](\d{1,2})[/.](20\d\d)\b", head)
    if m:
        d, mo, y = map(int, m.groups())
    else:
        m = re.search(r"\b(\d{1,2}) (" + "|".join(MESI) + r") (20\d\d)\b", head)
        if not m:
            return None
        d, mo, y = int(m.group(1)), MESI[m.group(2)], int(m.group(3))
    try:
        iso = dt.date(y, mo, d).isoformat()
    except ValueError:
        return None
    return iso if iso <= TODAY else None


def score(it):
    """Criteri soddisfatti = criteri distinti trovati: 3+ alta (verde), 2 media (arancione), 1 bassa (gialla)."""
    text = " ".join(str(it.get(k) or "") for k in ("title", "sintesi", "snippet", "perche", "testo")).lower()
    if not it.get("full"):                      # i criteri delle pagine intere sono già stati calcolati
        it["termini"] = text_hits(text)[1]
    it["termini"] = list(dict.fromkeys(it.get("termini") or []))
    n = len(it["termini"])
    it["criteri"] = it["punteggio"] = n
    it["priorita"] = "alta" if n >= 3 else "media" if n == 2 else "bassa"
    r = {x for x in (it.get("ruoli") or []) if x in CFG["ruoli"]}
    for ruolo, termini in CFG["ruoli"].items():
        if any(re.search(pat(t), text) for t in termini):
            r.add(ruolo)
    it["ruoli"] = sorted(r)


def to_items(source, url, date, text, title, body=None, terms=None):
    """Schede per un testo: con Claude se c'è la chiave, altrimenti solo l'estratto.
    body = inizio dell'articolo (per l'anteprima); terms = criteri trovati nel testo intero."""
    hit = find_snippet(text)
    extra = {"termini": terms, "full": True} if terms else {}
    if not analyze.enabled():
        return [{"id": url, "source": source, "url": url, "found": date, "title": title,
                 "snippet": hit[0], "testo": body or hit[0], **extra}] if hit else []
    out = []
    for s in analyze.analyze(text, source, AN):
        try:
            if int(s.get("rilevanza") or 0) < AN["min_rilevanza"]:
                continue
        except (TypeError, ValueError):
            continue
        out.append({"id": f"{url}::{str(s['titolo'])[:80]}", "source": source, "url": url,
                    "found": date, "title": s["titolo"], "testo": body or s.get("estratto"),
                    **{k: s.get(k) for k in FIELDS}, **extra})
    return out


def scrape_burc(src, seen):
    soup = BeautifulSoup(get(src["url"]).text, "html.parser")
    a = soup.find("a", href=re.compile("BurcPdfOutput"))        # il primo è il più recente
    if not a:
        print("  nessun bollettino trovato")
        return []
    pdf = urljoin(src["url"], a["href"]).split(";jsessionid")[0]
    stem = pdf.rsplit("/", 1)[-1].removesuffix(".pdf")           # Burc_2026_12_14_15_38
    if stem in seen:
        print(f"  {stem}: già analizzato")
        return []
    y, mo, d = stem.split("_")[1:4]
    date = f"{y}-{int(mo):02d}-{int(d):02d}"
    row = a.find_parent(["tr", "li", "div"])
    m = re.search(r"BURC n\.\s*(\d+)", row.get_text(" ") if row else "")
    label = f"BURC n. {m.group(1)}" if m else stem
    pages = [p.extract_text() or "" for p in PdfReader(io.BytesIO(get(pdf).content)).pages]
    cands = [n for n, t in enumerate(pages) if find_snippet(t)]
    out, titles, errors = [], set(), 0
    for n in cands[: src["max_pages"]]:
        text = pages[n] + "\n" + (pages[n + 1] if n + 1 < len(pages) else "")  # gli avvisi continuano
        try:
            for it in to_items(src["name"], f"{pdf}#page={n + 1}", date, text, f"{label}, pag. {n + 1}"):
                if it["title"].lower() not in titles:
                    titles.add(it["title"].lower())
                    out.append(it)
        except Exception as e:
            errors += 1
            print(f"  pag. {n + 1}: {e}")
    if not errors:
        seen.add(stem)                      # se ci sono stati errori, riprova alla prossima esecuzione
    print(f"  {label}: {len(pages)} pagine, {len(cands)} candidate, {len(out)} risultati")
    return out


def scrape_site(src, seen):
    hosts = src.get("hosts") or [urlparse(src["url"]).netloc.removeprefix("www.")]
    pats = [re.compile(p) for p in src.get("link_patterns", [])]
    urls = []
    for lp in src["listing_pages"]:
        try:
            soup = BeautifulSoup(get(lp).text, "html.parser")
        except Exception as e:
            print(f"  {lp}: {e}")
            continue
        for a in soup.find_all("a", href=True):
            u = urljoin(lp, a["href"]).split("#")[0].split("?")[0]
            h = urlparse(u).netloc.removeprefix("www.")
            # con i pattern: solo i link che li rispettano; senza: link con testo da titolo (30+ caratteri)
            ok = any(p.search(u) for p in pats) if pats else len(a.get_text(strip=True)) >= 30
            if (ok and any(h.endswith(x) for x in hosts) and u != lp and u not in urls
                    and not u.lower().endswith((".pdf", ".zip", ".jpg", ".png"))):
                urls.append(u)
    out = []
    for u in [u for u in urls if u not in seen][: src["max_pages_per_run"]]:
        try:
            soup = BeautifulSoup(get(u).text, "html.parser")
            for t in soup(["nav", "header", "footer", "script", "style"]):
                t.decompose()
            h1 = soup.find("h1")
            title = " ".join(h1.get_text().split()) if h1 else u
            meta = soup.find("meta", attrs={"name": "description"})
            text = f"{title}. {meta.get('content', '') if meta else ''} {soup.get_text(' ')}"
            if find_snippet(text):
                box = soup.find("main") or soup.find("article") or soup
                paras = [" ".join(p.get_text(" ").split()) for p in box.find_all("p")]
                body = " ".join(p for p in paras if len(p) >= 60)[:1500] or None   # parte dal primo paragrafo vero
                out += to_items(src["name"], u, page_date(soup, text) or TODAY, text, title, body, text_hits(text)[1])
            seen.add(u)
        except Exception as e:
            print(f"  {u}: {e}")
    print(f"  {len(urls)} link trovati, {len(out)} risultati")
    return out


def main():
    items = json.loads(ITEMS_F.read_text("utf-8"))
    seen = set(json.loads(SEEN_F.read_text("utf-8")))
    known = {i["id"] for i in items}
    print("Analisi con Claude:", "attiva" if analyze.enabled() else "NON attiva (manca ANTHROPIC_API_KEY)")
    for src in CFG["sources"]:
        print(src["name"])
        try:
            new = {"burc": scrape_burc, "site": scrape_site}[src["type"]](src, seen)
        except Exception as e:              # una fonte rotta non ferma le altre
            print(f"  ERRORE: {e}")
            continue
        for i in new:
            i.setdefault("regione", src.get("regione"))
            i.setdefault("tema", src.get("tema"))
        items += [i for i in new if i["id"] not in known]
    for i in items:
        score(i)
    items.sort(key=lambda i: (i["found"], i.get("criteri") or 0), reverse=True)
    ITEMS_F.write_text(json.dumps(items, ensure_ascii=False, indent=1), "utf-8")
    SEEN_F.write_text(json.dumps(sorted(seen), indent=0), "utf-8")


if __name__ == "__main__":
    main()
