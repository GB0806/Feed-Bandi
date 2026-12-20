#!/usr/bin/env python3
"""Scraper di bandi e notizie sulla formazione.

  python scraper/run.py raccogli   legge tutte le fonti (bandi, MEPA, ANAC), scrive data/candidates.json (solo pagine NUOVE e datate)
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
BASE = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
DATA = ROOT / "data"
CAND_F, AN_F, STATO_F = (DATA / n for n in ("candidates.json", "analysis.json", "stato.json"))
TODAY = dt.date.today().isoformat()
SEZIONI = ["bandi"] + list(BASE.get("sezioni", {}))


def use(sez):
    """Seleziona la sezione (bandi, mepa, proloco): ognuna ha fonti, criteri e archivio propri."""
    global CFG, AN, CUTOFF, SEZ, ITEMS_F, SEEN_F
    SEZ = sez
    CFG = BASE if sez == "bandi" else {**BASE, **BASE["sezioni"][sez]}
    AN = CFG["analysis"]
    CUTOFF = (dt.date.today() - dt.timedelta(days=CFG.get("max_giorni", 183))).isoformat()
    pre = "" if sez == "bandi" else sez + "-"
    ITEMS_F, SEEN_F = DATA / f"{pre}items.json", DATA / f"{pre}seen.json"


use("bandi")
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
    gen = CFG.get("generico")           # termine generico: conta solo se non c'è nessun altro criterio (mai doppio conteggio)
    if gen and not terms:
        ms = [m for v in gen["varianti"] for m in re.finditer(pat(v), low)]
        if ms:
            pts += 1
            terms.append(gen["etichetta"])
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
    if it.get("scadenza") and it["scadenza"] < TODAY:
        return False
    if CFG.get("tieni_se_aperta") and it.get("scadenza"):      # procedura ancora aperta: resta anche se pubblicata da tempo
        return True
    return it["found"] >= CUTOFF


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


# ---------- fonti per gli acquisti pubblici (MEPA e ANAC) ----------
def cpv_norm(c):
    m = re.match(r"\s*(\d{8})(?:\s*-\s*(\d))?", str(c))
    return m[1] + ("-" + m[2] if m[2] else "") if m else None


def troppo_vecchia(pub, scad):
    """Più vecchia di max_giorni, a meno che la procedura sia ancora aperta (tieni_se_aperta)."""
    return bool(pub and pub < CUTOFF and not (CFG.get("tieni_se_aperta") and scad and scad >= TODAY))


def opp(src, id_, url, title, body, pub, scad, cpv=(), mostra="", **extra):
    """Candidato da dati strutturati: i criteri sono SOLO parole chiave e CPV presenti nei dati della fonte."""
    text = f"{title}. {body}"
    terms = text_hits(text)[1]
    codes = list(dict.fromkeys(filter(None, [cpv_norm(c) for c in cpv] + [cpv_norm(c) for c in re.findall(r"\b\d{8}-\d\b", text)])))
    verificati = {c[:8]: c for c in CFG.get("cpv", {}).get("codici", {})}
    match = list(dict.fromkeys(verificati[c[:8]] for c in codes if c[:8] in verificati))
    if match:
        terms.append(CFG["cpv"]["criterio"])
    if not terms:
        return None                                   # nessuna corrispondenza nei dati: non è un risultato
    tipo = {(c if isinstance(c, str) else c[0]): g.get("tipo", "diretta") for g in CFG["priority"] for c in g["termini"]}
    pert = "diretta" if match or any(tipo.get(t) == "diretta" for t in terms) else "correlata"
    corpo = " ".join(f"{body} {mostra}".split())          # i nomi degli enti non contano come corrispondenze
    return {"id": id_, "source": src["name"], "url": url, "found": pub or TODAY, "title": " ".join(title.split())[:200],
            "testo": corpo[:1500] or title, "snippet": corpo[:600] or title, "termini": terms, "full": True,
            "scadenza": scad, "senza_data": pub is None, "cpv": codes[:8], "cpv_match": match, "pertinenza": pert,
            "fonte_tipo": src.get("fonte"), **extra}


def d10(v):
    return str(v)[:10] if re.match(r"20\d\d-\d\d-\d\d", str(v or "")) else None


def ocds_releases(path):
    """Rilascio per rilascio da un file OCDS (.json, .jsonl, anche dentro .zip o .gz)."""
    import gzip, zipfile
    import ijson

    def releases_of(o):
        if isinstance(o, dict) and "releases" in o:
            yield from o["releases"]
        elif isinstance(o, dict) and ("tender" in o or "ocid" in o):
            yield o
        elif isinstance(o, list):
            for x in o:
                yield from releases_of(x)

    def parse(name, f):
        if name.endswith("l"):                         # .jsonl: un oggetto per riga
            for ln in f:
                if ln.strip():
                    yield from releases_of(json.loads(ln))
            return
        got = False
        for r in ijson.items(f, "releases.item"):      # pacchetto di rilasci, letto in streaming
            got = True
            yield r
        if not got:
            f.seek(0)
            yield from ijson.items(f, "item")          # file = lista di rilasci

    p = str(path).lower()
    if p.endswith(".zip"):
        with zipfile.ZipFile(path) as z:
            for n in z.namelist():
                if n.lower().endswith((".json", ".jsonl", ".gz")):
                    with z.open(n) as f:
                        g = gzip.open(f) if n.lower().endswith(".gz") else f
                        yield from parse(n.lower().removesuffix(".gz"), g)
    elif p.endswith(".gz"):
        with gzip.open(path) as f:
            yield from parse(p.removesuffix(".gz"), f)
    else:
        with open(path, "rb") as f:
            yield from parse(p, f)


def ocds_item(rel, src):
    t = rel.get("tender") or {}
    items = t.get("items") or []
    cls = [(i.get("classification") or {}) for i in items] + list(t.get("additionalClassifications") or [])
    cpv = [c.get("id") for c in cls if str(c.get("scheme", "CPV")).upper() == "CPV" and c.get("id")]
    title = t.get("title") or ""
    body = " ".join(str(x) for x in [t.get("description")] + [i.get("description") for i in items] if x)
    if not (title or body):
        return None
    per = t.get("tenderPeriod") or {}
    pub = d10(rel.get("date")) or d10(t.get("datePublished")) or d10(per.get("startDate"))
    scad = d10(per.get("endDate"))
    if (scad and scad < TODAY) or troppo_vecchia(pub, scad):
        return None
    ocid = str(rel.get("ocid") or rel.get("id") or "")
    cig = re.search(r"([0-9A-Z]{10})$", ocid)
    val = (t.get("value") or {}).get("amount")
    return opp(src, ocid, src["url"], title or body[:120], body, pub, scad, cpv, cig=cig[1] if cig else None, ocid=ocid,
               ente=(rel.get("buyer") or {}).get("name"), importo=float(val) if val is not None else None,
               tipo=t.get("procurementMethodDetails") or t.get("procurementMethod") or "Procedura di affidamento")


def anac_files(src):
    """Indirizzi dei file OCDS: elenco esplicito, poi API del portale (CKAN), poi pagina HTML, poi schema mensile storico."""
    if src.get("files"):
        return list(src["files"])
    trovati = []
    if src.get("api"):
        try:
            for pkg in get(src["api"]).json()["result"]["results"]:
                for r in pkg.get("resources", []):
                    if str(r.get("format", "")).upper() in ("JSON", "JSONL", "ZIP", "GZ") and r.get("url"):
                        trovati.append((str(r.get("last_modified") or r.get("created") or ""), r["url"]))
        except Exception as e:
            print(f"  API del portale non disponibile: {str(e)[:120]}")
    if not trovati and src.get("pagina"):
        try:
            rx = re.compile(src.get("file_pattern", r"\.(?:json|jsonl|zip|gz)(?:\?|$)"), re.I)
            html = BeautifulSoup(get(src["pagina"]).text, "html.parser")
            trovati = [("", urljoin(src["pagina"], a["href"])) for a in html.find_all("a", href=True) if rx.search(a["href"])]
        except Exception as e:
            print(f"  pagina del portale non disponibile: {str(e)[:120]}")
    if trovati:
        return [u for _, u in sorted(set(trovati), reverse=True)][: src.get("max_file", 2)]
    if src.get("schema_mensile"):             # ultima possibilità: schema storico dei file mensili (da verificare)
        primo = dt.date.today().replace(day=1)
        mesi = [primo, primo - dt.timedelta(days=1)]
        return [src["schema_mensile"].format(anno=d.year, mese=d.month) for d in mesi]
    raise RuntimeError("nessun file OCDS individuato (API e pagina del portale non utilizzabili): "
                       "inserisci gli indirizzi dei file in config, campo 'files'")


def scrape_anac(src, seen):
    """Dati aperti ANAC in formato OCDS (procedure sopra i 40.000 euro)."""
    import tempfile
    files, out, errori = anac_files(src), [], []
    cap = src.get("max_mb", 400) * 1_000_000
    for u in files:
        try:
            r = S.get(u, stream=True, timeout=(15, 120))
            r.raise_for_status()
        except requests.RequestException as e:
            errori.append(f"{u.rsplit('/', 1)[-1]}: {str(e)[:90]}")
            print(f"  {errori[-1]}")
            continue
        key = f"file:{u}|{r.headers.get('Last-Modified', '')}|{r.headers.get('Content-Length', '')}"
        if key in seen:
            r.close()
            continue
        with tempfile.NamedTemporaryFile(suffix="-" + u.rsplit("/", 1)[-1].split("?")[0]) as tmp:
            tot = 0
            for chunk in r.iter_content(1 << 20):
                tot += len(chunk)
                if tot > cap:
                    raise RuntimeError(f"file troppo grande (oltre {src.get('max_mb', 400)} MB): {u}")
                tmp.write(chunk)
            tmp.flush()
            n, mine = 0, []
            for rel in ocds_releases(tmp.name):
                n += 1
                try:
                    c = ocds_item(rel, src)
                except Exception:
                    continue
                if c:
                    c["_seen"] = key
                    mine.append(c)
        print(f"  {u.rsplit('/', 1)[-1]}: {n} procedure lette, {len(mine)} con corrispondenze")
        if not mine:
            seen.add(key)
        out += mine
    if errori and len(errori) == len(files):
        raise RuntimeError("; ".join(errori))
    return out


def parse_scheda(u, title, text, src):
    """Dati di una scheda bando di Acquisti in Rete PA, dal testo già compilato dal browser."""
    i = text.find(title) if title else -1
    body = text[i:] if i >= 0 else text
    cuts = [body.find(x) for x in ("Notizie correlate", "Bandi simili", "Iniziative simili", "Link veloci") if body.find(x) > 0]
    body = " ".join(body[: min(cuts) if cuts else len(body)].split())
    low = body.lower()
    stato = re.search(r"\b(Attivo|Sospeso|Revocato|Scaduto)\b", body)
    if stato and stato[1] != "Attivo":
        return None                                   # bando non più attivo
    after = lambda lab: (dates_in(low[low.find(lab): low.find(lab) + 90]) or [None])[0] if lab in low else None
    num = re.search(r"n\. bando\s*([\w./-]+)", low)
    return opp(src, u, u, title or "Scheda bando MEPA", body, after("data inizio"), after("data fine"),
               ente="Consip · Acquisti in Rete PA", tipo="Bando MEPA", numero=num[1] if num else None)


def money(v):
    """'€12,000.00' o '12.000,00 €' -> 12000.0; None se non leggibile."""
    m = re.search(r"\d[\d.,]*", v or "")
    if not m:
        return None
    n = m[0].rstrip(".,")
    if "," in n and "." in n:
        dec = "," if n.rfind(",") > n.rfind(".") else "."
        n = n.replace("." if dec == "," else ",", "").replace(dec, ".")
    elif "," in n or "." in n:
        sep = "," if "," in n else "."
        n = n.replace(sep, "") if n.count(sep) > 1 or len(n.split(sep)[-1]) == 3 else n.replace(sep, ".")
    try:
        return float(n)
    except ValueError:
        return None


def parse_vetrina(voci, text, src, url, tipo):
    """Voci di un elenco di Acquisti in Rete PA (bandi, RDO aperte, altri bandi), dal testo compilato dal browser.
    L'elenco mostra il titolo troncato a 70 caratteri e la prima area merceologica: i criteri si calcolano solo su questi dati."""
    text = re.sub(r"\s*/\s*", "/", text)
    starts, pos = [], 0
    for v in voci:
        i = text.find(v["t"], pos)
        if i >= 0:
            starts.append((i, v))
            pos = i + len(v["t"])
    out = []
    for n, (i, v) in enumerate(starts):
        fine = starts[n + 1][0] if n + 1 < len(starts) else len(text)
        seg = " ".join(text[i + len(v["t"]): fine].split())
        ini = starts[n - 1][0] + len(starts[n - 1][1]["t"]) if n else max(0, i - 200)
        if re.search(r"\b(sospes[oa]|revocat[oa]|scadut[oa]|desert[oa]|null[oa]|in esame|aggiudicat[oa])\b", text[max(ini, i - 200): i], re.I):
            continue                                   # procedura non attiva
        f = lambda rx: (re.search(rx, seg) or [None, None])[1]
        num = f(r"N\. bando\s+(\S+)") or f(r"N\. avviso\s+(\S+)")
        cat = f(r"Categorie\s+(.*?)\s+(?:\d+ Aree merceologiche|Attiv[oa] dal)") or ""
        d = re.search(r"Attiv[oa] dal (\d{1,2}/\d{1,2}/20\d\d)(?: al (\d{1,2}/\d{1,2}/20\d\d))?", seg)
        pub, scad = (dates_in(d[1])[0] if d else None), (dates_in(d[2])[0] if d and d[2] else None)
        if scad and scad < TODAY:
            continue                                   # scadenza già passata
        staz = f(r"Stazione appaltante\s+(.*?)(?=\s+(?:Ente committente|Valore|Categoria|Mostra)\b|$)")
        ente = f(r"Ente committente\s+(.*?)(?=\s+(?:Valore|Categoria|Mostra)\b|$)")
        href = v.get("href") or ""
        href = href if href.startswith("http") and not re.search(r"\.(png|jpe?g|gif|svg)(\?|$)", href) else url
        sid = f"mepa:{tipo}:{num}" if num else "mepa:" + __import__("hashlib").md5(v["t"].encode()).hexdigest()[:12]
        c = opp(src, sid, href, v["t"], cat, pub, scad, [], mostra=" ".join(x for x in (
                    f"Stazione appaltante: {staz}." if staz else "", f"Ente committente: {ente}." if ente else "") if x),
                ente=ente or staz, stazione=staz, importo=money(f(r"Valore\s+(\S+)")), tipo=tipo, numero=num)
        if c:
            out.append(c)
    return out


def jdate(x):
    """Data ISO da un valore JSON: ISO, 'gg/mm/aaaa' oppure millisecondi epoch."""
    if isinstance(x, (int, float)) and x > 1e11:
        return dt.datetime.fromtimestamp(x / 1000, dt.timezone.utc).date().isoformat()
    return d10(x) or (dates_in(str(x or "")) or [None])[0]


def trova_voci(o):
    """Le voci (dizionari con 'titoloBando') dentro la risposta JSON che il sito riceve dalla propria API interna."""
    if isinstance(o, list) and o and all(isinstance(x, dict) for x in o) and any("titoloBando" in x for x in o):
        return [x for x in o if "titoloBando" in x]
    found = []
    for v in (o.values() if isinstance(o, dict) else o if isinstance(o, list) else []):
        found += trova_voci(v)
    return found


def voce_json(v, src, url, tipo):
    """Candidato da una voce JSON dell'elenco (campi con i nomi usati dal sito). Titolo, sottotitolo e aree merceologiche
    sono i dati su cui si calcolano i criteri; ente e stazione appaltante servono solo per la visualizzazione."""
    stato = " ".join(str(x) for k, x in v.items() if k.lower().startswith("stato") and isinstance(x, str))
    if re.search(r"\b(sospes[oa]|revocat[oa]|scadut[oa]|desert[oa]|null[oa]|in esame|aggiudicat[oa])\b", stato, re.I):
        return None
    cat = " ".join(str(c.get("descrizione", "")) for c in (v.get("categorieMerceologiche") or []) if isinstance(c, dict))
    tag = " ".join(str(t) for t in (v.get("tag") or v.get("tags") or []) if isinstance(t, (str, int)))
    corpo = " ".join(str(x) for x in (v.get("sottotitoloBando"), v.get("descrizione"), cat, tag) if x)
    num = v.get("numeroRdo") or v.get("numeroBando") or v.get("numeroAvviso")
    pub, scad = jdate(v.get("dataPubblicazione")), jdate(v.get("dataScadenzaBando"))
    if scad and scad < TODAY:
        return None
    staz = v.get("stazioneAppaltante")
    ente = v.get("descrizioneEnte") or v.get("enteCommittente")
    val = v.get("valore")
    importo = float(val) if isinstance(val, (int, float)) else money(str(val)) if val else None
    strumento = str(v.get("strumento") or tipo)
    href = f"https://www.acquistinretepa.it/opencms/opencms/scheda_bando.html?idBando={v['idBando']}" if v.get("idBando") and "RDO" not in strumento.upper() else url
    sid = f"mepa:{strumento}:{num}" if num else "mepa:" + __import__("hashlib").md5(str(v["titoloBando"]).encode()).hexdigest()[:12]
    return opp(src, sid, href, str(v["titoloBando"]), corpo, pub, scad, [],
               mostra=" ".join(x for x in (f"Stazione appaltante: {staz}." if staz else "", f"Ente committente: {ente}." if ente else "") if x),
               ente=ente or staz, stazione=staz, importo=importo, tipo=strumento, numero=num, cig=v.get("cig") or None)


def leggi_elenco(page, lp, src, tipo, schede):
    """Apre una pagina elenco e legge le voci. Prima sceglie i dati JSON che il sito stesso riceve dalla sua API interna
    (titoli completi, nessun accesso richiesto); se non li trova, legge il testo della pagina."""
    risposte = []

    def cattura(r):
        try:
            if "json" in (r.headers.get("content-type") or ""):
                t = r.text()
                if "titoloBando" in t:
                    risposte.append((r.request.method, r.url, json.loads(t)))
        except Exception:
            pass

    page.on("response", cattura)
    page.goto(lp, wait_until="networkidle", timeout=60000)
    page.wait_for_function("() => !document.body.innerText.includes('{{item.')", timeout=25000)
    page.wait_for_timeout(2000)
    out, n_voci, letti, da_json = [], 0, 0, False
    for n in range(src.get("max_pagine", 5)):
        d = page.evaluate("""() => ({text: document.body.innerText,
            voci: [...document.querySelectorAll('h3')].map(h => ({t: h.innerText.trim(), href: (h.querySelector('a') || {}).href || ''}))
                  .filter(v => v.t && !/^(Filtri|Non conosci)/.test(v.t)),
            links: [...document.querySelectorAll('a[href]')].map(a => a.href)})""")
        for h in d["links"]:
            if "scheda_bando" in h and "idBando=" in h:
                schede.setdefault(h.split("#")[0], None)
        nuove, letti = risposte[letti:], len(risposte)
        voci_json = [x for _, _, body in nuove for x in trova_voci(body)]
        if voci_json:
            da_json = True
            if n == 0:
                print(f"  API interna del sito: {nuove[0][0]} {nuove[0][1]}\n  campi di una voce: {sorted(voci_json[0])[:30]}")
            n_voci += len(voci_json)
            out += [c for c in (voce_json(x, src, lp, tipo) for x in voci_json) if c]
        else:
            n_voci += len(d["voci"])
            out += parse_vetrina(d["voci"], d["text"], src, lp, tipo)
        if n == 0 and not voci_json and not d["voci"] and "Non sono presenti risultati" not in d["text"]:
            k = d["text"].find("Tipo Vista")
            print(f"  nessuna voce riconosciuta e nessun messaggio 'nessun risultato': elenco non caricato o struttura diversa.\n"
                  f"  Anteprima del testo letto: {' '.join(d['text'][max(k, 0):][:400].split())}")
        try:
            nxt = page.locator(f".pagination a:text-is('{n + 2}')")
            if not nxt.count():
                break
            nxt.first.click()
            page.wait_for_timeout(1500)
        except Exception:
            break
    page.remove_listener("response", cattura)
    print(f"  {lp.split('/')[-1]}: {n_voci} voci lette ({'dati JSON del sito' if da_json else 'testo della pagina'}), {len(out)} con corrispondenze")
    return list({c["id"]: c for c in out}.values())


def scrape_mepa(src, seen):
    """Acquisti in Rete PA: le pagine si compilano via JavaScript, quindi serve un browser vero (Playwright)."""
    from playwright.sync_api import sync_playwright
    schede = dict.fromkeys(src.get("schede", []))
    cand, falliti, elenchi_ko = {}, 0, 0
    with sync_playwright() as p:
        page = p.chromium.launch().new_page(user_agent=CFG.get("user_agent"))
        for lp in src.get("listing_pages", []):
            tipo = "RDO aperta" if "filter=RDO" in lp else "Bando MEPA"
            try:
                for c in leggi_elenco(page, lp, src, tipo, schede):
                    if c["id"] not in seen and not troppo_vecchia(None if c["senza_data"] else c["found"], c["scadenza"]):
                        c["_seen"] = c["id"]
                        cand.setdefault(c["id"], c)
            except Exception as e:
                elenchi_ko += 1
                print(f"  {lp}: {str(e)[:150]}")
        todo = [u for u in schede if u not in seen][: src.get("max_pages_per_run", 15)]
        for u in todo:
            try:
                page.goto(u, wait_until="networkidle", timeout=60000)
                page.wait_for_function("() => !document.body.innerText.includes('{{model.bando.titoloBando}}')", timeout=20000)
                title = page.evaluate("""() => { const h = [...document.querySelectorAll('h1,h2')];
                    const i = h.findIndex(e => e.tagName === 'H1' && /Acquisti in Rete PA/i.test(e.innerText));
                    const t = h.slice(i + 1).find(e => e.tagName === 'H2'); return t ? t.innerText.trim() : ''; }""")
                c = parse_scheda(u, title, page.evaluate("() => document.body.innerText"), src)
            except Exception as e:
                falliti += 1
                print(f"  {u}: {str(e)[:120]}")
                continue
            if c and not troppo_vecchia(c["found"] if not c["senza_data"] else None, c["scadenza"]):
                c["_seen"] = u
                cand.setdefault(u, c)
            else:
                seen.add(u)
    print(f"  schede bando note: {len(schede)}, lette ora {len(todo)} ({falliti} non caricate); candidati MEPA totali: {len(cand)}")
    if (todo and falliti == len(todo) and not cand) or (elenchi_ko == len(src.get("listing_pages", [])) and elenchi_ko and not cand):
        raise RuntimeError("le pagine non si sono caricate nel browser (sito che blocca i robot o struttura cambiata): nessun dato MEPA disponibile")
    return list(cand.values())


ADAPTERS = {"burc": scrape_burc, "site": scrape_site, "anac_ocds": scrape_anac, "mepa": scrape_mepa}


# ---------- punteggio ----------
def score(it):
    """Criteri soddisfatti = criteri distinti trovati: 3+ alta (verde), 2 media (arancione), 1 bassa (gialla)."""
    text = " ".join(str(it.get(k) or "") for k in ("title", "sintesi", "snippet", "perche", "testo")).lower()
    if not it.get("full"):
        it["termini"] = text_hits(text)[1]
    it["scadenza"] = iso(it.get("scadenza")) or (find_deadline(text) if CFG.get("scadenza_da_testo", True) else None)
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
    stato, cands = load(STATO_F, {}), []
    for sez in SEZIONI:
        use(sez)
        if not CFG.get("sources") or CFG.get("attiva", True) is False:
            continue
        seen, mine = set(load(SEEN_F, [])), []
        for src in CFG["sources"]:
            print(f"[{sez}] {src['name']}")
            try:
                new, st = ADAPTERS[src["type"]](src, seen), {"ok": True}
                st["msg"] = f"{len(new)} candidati"
            except Exception as e:              # una fonte rotta non ferma le altre
                new, st = [], {"ok": False, "msg": f"{type(e).__name__}: {e}"[:300]}
                print(f"  ERRORE: {e}")
            st["quando"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            stato.setdefault(sez, {})[src["name"]] = st
            for c in new:
                c.setdefault("regione", src.get("regione"))
                c.setdefault("tema", src.get("tema"))
                c.setdefault("fonte_tipo", src.get("fonte"))
                c.setdefault("termini", text_hits(c["testo"])[1])
            mine += new
        mine.sort(key=lambda c: (len(c["termini"]), c["found"]), reverse=True)
        cap = CFG.get("max_candidati", 40)
        for c in mine[:cap]:
            seen.add(c.pop("_seen"))
        for c in mine[cap:]:                    # oltre il limite: restano da leggere alla prossima esecuzione
            c.pop("_seen")
        for c in mine[:cap]:
            c["sez"], c["analisi"], c["id"] = sez, bool(CFG.get("analisi", True)), f"{sez}|{c['id']}"
            c["modo"] = "note" if CFG.get("analisi") == "note" else "completa"
        cands += mine[:cap]
        DATA.mkdir(exist_ok=True)
        SEEN_F.write_text(json.dumps(sorted(seen), indent=0), "utf-8")
        print(f"[{sez}] candidati: {len(mine[:cap])} (rimandati: {len(mine[cap:])})")
    CAND_F.write_text(json.dumps(cands, ensure_ascii=False, indent=1), "utf-8")
    STATO_F.write_text(json.dumps(stato, ensure_ascii=False, indent=1), "utf-8")
    n = sum(1 for c in cands if c["analisi"])
    print(f"Candidati che richiedono l'analisi di Claude: {n}")
    if os.environ.get("GITHUB_OUTPUT"):
        open(os.environ["GITHUB_OUTPUT"], "a").write(f"n={n}\n")


def dkey(it):
    """Chiave anti-duplicato tra fonti: CIG se c'è, altrimenti titolo + ente."""
    return "cig:" + it["cig"] if it.get("cig") else "t:" + re.sub(r"\W+", "", f"{it['title']}{it.get('ente') or ''}".lower())[:120]


def unisci():
    allc = load(CAND_F, [])
    try:
        analysis = load(AN_F, None)
    except ValueError:
        analysis = None
    by_id = {}
    for e in analysis if isinstance(analysis, list) else []:
        if isinstance(e, dict) and e.get("id"):
            by_id.setdefault(e["id"], []).append(e)
    print("Analisi di Claude:", "disponibile" if by_id else "non disponibile o non richiesta")
    for sez in SEZIONI:
        use(sez)
        if not CFG.get("sources") and not ITEMS_F.exists():
            continue
        items, new, scartati, senza = load(ITEMS_F, []), [], 0, 0
        for c0 in (c for c in allc if c["sez"] == sez):
            cid, c = c0["id"], {**c0, "id": c0["id"].split("|", 1)[1]}
            base = {k: v for k, v in c.items() if k not in ("multi", "sez", "analisi", "modo")}
            entries = by_id.get(cid) if c["analisi"] else None
            if entries and c.get("modo") == "note":    # dati strutturati: l'analisi aggiunge solo sintesi e motivo, mai filtri o modifiche
                e = entries[0]
                note = {k: e[k] for k in ("sintesi", "perche") if isinstance(e.get(k), str) and e[k].strip()}
                if isinstance(e.get("rilevanza"), int) and 1 <= e["rilevanza"] <= 5:
                    note["rilevanza"] = e["rilevanza"]
                new.append({**base, **note})
                continue
            if not entries:                     # nessuna analisi: resta l'estratto trovato dal filtro
                senza += 1
                new.append({**base, "testo": c["snippet"] if c.get("multi") else c["testo"]})
                continue
            for e in entries:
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
                    it["id"] = f"{c['id']}::{str(it['title'])[:80]}"
                    it["full"] = False
                    it.pop("termini", None)
                new.append(it)
        known = {i["id"] for i in items}
        by_key = {dkey(i): i for i in items} if CFG.get("dedup") else {}
        for it in new:
            it.setdefault("fonti", [{"nome": it["source"], "url": it["url"]}])
            if it["id"] in known:
                continue
            if CFG.get("dedup") and dkey(it) in by_key:        # stessa procedura da un'altra fonte: aggiungo solo il collegamento
                dup = by_key[dkey(it)]
                dup.setdefault("fonti", []).extend(f for f in it["fonti"] if f not in dup["fonti"])
                continue
            items.append(it)
            by_key[dkey(it)] = it
        for i in items:
            score(i)
        n0 = len(items)
        items = [i for i in items if keep(i)]
        items.sort(key=lambda i: (i["found"], i.get("criteri") or 0), reverse=True)
        ITEMS_F.write_text(json.dumps(items, ensure_ascii=False, indent=1), "utf-8")
        print(f"[{sez}] nuove: {len(new)} (scartate da Claude: {scartati}, senza analisi: {senza}). "
              f"Rimosse {n0 - len(items)} scadute o troppo vecchie. In archivio: {len(items)}")
    for f in (CAND_F, AN_F):
        f.unlink(missing_ok=True)


if __name__ == "__main__":
    fase = sys.argv[1] if len(sys.argv) > 1 else "tutto"
    if fase in ("raccogli", "tutto"):
        raccogli()
    if fase in ("unisci", "tutto"):
        unisci()
