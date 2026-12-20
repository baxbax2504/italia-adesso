#!/usr/bin/env python3
"""
entsoe_italia.py - Raccoglie i dati del sistema elettrico italiano da ENTSO-E
e li salva in un file JSON da usare in una pagina web.

Dati raccolti (ultime 24 ore, per ognuna delle 7 zone di mercato italiane):
  - produzione per fonte (A75)  -> MW
  - carico totale (A65)         -> MW
  - prezzo del giorno prima (A44) -> EUR/MWh (anche quello di domani, se pubblicato)
  - scambi fisici con l'estero per l'Italia intera (A11) -> MW

Solo libreria standard di Python 3.8+ (niente pip install): va bene anche sul NAS.

USO
  export ENTSOE_TOKEN="il-tuo-token"        (oppure file token.txt accanto allo script)
  python3 entsoe_italia.py                  -> un giro, scrive dati/italia_energia.json
  python3 entsoe_italia.py --loop 15        -> ripete ogni 15 minuti
  python3 entsoe_italia.py --out /percorso/file.json --ore 48
"""

import argparse
import json
import os
import ssl
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

# Usa i certificati di sistema (Portachiavi su macOS, archivio di Windows) se e' installato
# il pacchetto 'truststore' (pip install truststore). Serve quando un antivirus o la rete
# ispezionano le connessioni HTTPS con un certificato proprio.
try:
    import truststore
    truststore.inject_into_ssl()
except ImportError:
    truststore = None

API_URL = "https://web-api.tp.entsoe.eu/api"

# Zone di mercato italiane (codici EIC)
ZONE = {
    "NORD": ("Nord",        "10Y1001A1001A73I"),
    "CNOR": ("Centro-Nord", "10Y1001A1001A70O"),
    "CSUD": ("Centro-Sud",  "10Y1001A1001A71M"),
    "SUD":  ("Sud",         "10Y1001A1001A788"),
    "CALA": ("Calabria",    "10Y1001C--00096J"),
    "SICI": ("Sicilia",     "10Y1001A1001A75E"),
    "SARD": ("Sardegna",    "10Y1001A1001A74G"),
}

ITALIA = "10YIT-GRTN-----B"

# Paesi confinanti per gli scambi
ESTERO = {
    "FR": ("Francia",     "10YFR-RTE------C"),
    "CH": ("Svizzera",    "10YCH-SWISSGRIDZ"),
    "AT": ("Austria",     "10YAT-APG------L"),
    "SI": ("Slovenia",    "10YSI-ELES-----O"),
    "GR": ("Grecia",      "10YGR-HTSO-----Y"),
    "ME": ("Montenegro",  "10YCS-CG-TSO---S"),
    "MT": ("Malta",       "10Y1001A1001A93C"),
}

# Codici fonte ENTSO-E -> categoria semplice
FONTI = {
    "B01": "biomasse",   "B02": "carbone",   "B03": "gas",       "B04": "gas",
    "B05": "carbone",    "B06": "petrolio",  "B07": "petrolio",  "B08": "carbone",
    "B09": "geotermico", "B10": "pompaggio", "B11": "idro",      "B12": "idro",
    "B13": "idro",       "B14": "nucleare",  "B15": "altre_rinnovabili",
    "B16": "solare",     "B17": "rifiuti",   "B18": "eolico",    "B19": "eolico",
    "B20": "altro",      "B25": "accumulo",
}
RINNOVABILI = {"biomasse", "geotermico", "idro", "solare", "eolico", "altre_rinnovabili"}

PAUSA_TRA_RICHIESTE = 0.3  # secondi; il limite ENTSO-E e' 400 richieste/minuto
PARALLELE = 8               # richieste contemporanee (ben sotto il limite di ENTSO-E)
TIMEOUT_RICHIESTA = 25      # secondi di attesa massima per una singola risposta
SCADENZA = None             # istante (time.monotonic) oltre il quale si salta il resto e si salva cio' che c'e'


# ---------------------------------------------------------------- utilita'

def log(msg):
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def leggi_token():
    tok = os.environ.get("ENTSOE_TOKEN", "").strip()
    if not tok:
        f = os.path.join(os.path.dirname(os.path.abspath(__file__)), "token.txt")
        if os.path.exists(f):
            with open(f, encoding="utf-8") as fh:
                tok = fh.read().strip()
    if not tok:
        sys.exit("Token mancante: imposta ENTSOE_TOKEN o crea token.txt accanto allo script.")
    return tok


def fmt_periodo(dt):
    return dt.astimezone(timezone.utc).strftime("%Y%m%d%H%M")


def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


def durata(res):
    """'PT15M' / 'PT60M' / 'PT1H' / 'P1D' -> timedelta"""
    m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?)?", res)
    if not m:
        raise ValueError(f"Risoluzione sconosciuta: {res}")
    g, h, mi = (int(x) if x else 0 for x in m.groups())
    return timedelta(days=g, hours=h, minutes=mi)


def senza_ns(root):
    """Toglie i namespace XML: i tag diventano semplici ('TimeSeries', 'Point'...)."""
    for el in root.iter():
        if isinstance(el.tag, str) and "}" in el.tag:
            el.tag = el.tag.split("}", 1)[1]
    return root


def parse_dt(s):
    # ENTSO-E usa '2026-12-13T10:00Z'
    return datetime.strptime(s, "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------- API

class NessunDato(Exception):
    pass


def chiama(token, params, tentativi=2):
    if SCADENZA and time.monotonic() > SCADENZA:
        raise RuntimeError("tempo massimo superato, richiesta saltata")
    q = dict(params, securityToken=token)
    url = API_URL + "?" + urllib.parse.urlencode(q)
    for n in range(1, tentativi + 1):
        try:
            t_inizio = time.monotonic()
            with urllib.request.urlopen(url, timeout=TIMEOUT_RICHIESTA) as r:
                testo = r.read()
            durata_s = time.monotonic() - t_inizio
            if durata_s > 8:
                log(f"  risposta lenta ({durata_s:.0f} s) per {params.get('documentType')}")
            break
        except urllib.error.HTTPError as e:
            testo = e.read()
            # 400 con "No matching data" = nessun dato, non e' un errore vero
            if b"No matching data" in testo or b"<code>999</code>" in testo:
                raise NessunDato()
            if e.code == 401:
                sys.exit("Token rifiutato (401): controlla ENTSOE_TOKEN.")
            if e.code == 429 or e.code >= 500:
                log(f"  ENTSO-E ha risposto {e.code}, riprovo")
                time.sleep(3 * n)
                continue
            raise RuntimeError(f"HTTP {e.code}: {testo[:300]!r}")
        except urllib.error.URLError as e:
            if isinstance(e.reason, ssl.SSLCertVerificationError):
                sys.exit("Certificato HTTPS non riconosciuto da Python: " + str(e.reason) + "\n"
                         "Probabile antivirus o filtro di rete che ispeziona HTTPS. Soluzione: "
                         "'pip3 install truststore' e rilancia lo script.")
            log(f"  problema di rete ({e.reason}), tentativo {n}/{tentativi}")
            if n == tentativi:
                raise RuntimeError(f"Rete: {e}")
            time.sleep(3 * n)
        except TimeoutError as e:
            log(f"  nessuna risposta in {TIMEOUT_RICHIESTA} s, tentativo {n}/{tentativi}")
            if n == tentativi:
                raise RuntimeError("Timeout: ENTSO-E non risponde")
            time.sleep(3 * n)
    else:
        raise RuntimeError("Troppi tentativi falliti")
    time.sleep(PAUSA_TRA_RICHIESTE)

    root = senza_ns(ET.fromstring(testo))
    if root.tag == "Acknowledgement_MarketDocument":
        motivo = root.findtext(".//Reason/text") or "nessun dato"
        raise NessunDato(motivo)
    return root


def serie(root, campo_valore):
    """
    Estrae tutte le TimeSeries come lista di dict:
      {"psr": 'B16' o None, "consumo": bool, "punti": {datetime: valore}}
    Gestisce le serie 'compresse' (curveType A03) in cui i punti uguali al
    precedente vengono omessi.
    """
    out = []
    for ts in root.iter("TimeSeries"):
        psr = ts.findtext("MktPSRType/psrType")
        # In A75 una serie con outBiddingZone e' consumo (es. pompaggio in carica)
        consumo = ts.find("outBiddingZone_Domain.mRID") is not None and \
                  ts.find("inBiddingZone_Domain.mRID") is None
        compressa = ts.findtext("curveType") == "A03"
        punti = {}
        for per in ts.iter("Period"):
            inizio = parse_dt(per.findtext("timeInterval/start"))
            fine = parse_dt(per.findtext("timeInterval/end"))
            passo = durata(per.findtext("resolution"))
            grezzi = {}
            for p in per.iter("Point"):
                pos = int(p.findtext("position"))
                grezzi[pos] = float(p.findtext(campo_valore))
            n_tot = int((fine - inizio) / passo)
            ultimo = None
            for pos in range(1, n_tot + 1):
                if pos in grezzi:
                    ultimo = grezzi[pos]
                elif not compressa or ultimo is None:
                    continue
                punti[inizio + passo * (pos - 1)] = ultimo
        out.append({"psr": psr, "consumo": consumo, "punti": punti})
    return out


# ---------------------------------------------------------------- raccolta

def produzione(token, eic, t0, t1):
    root = chiama(token, {"documentType": "A75", "processType": "A16",
                          "in_Domain": eic,
                          "periodStart": fmt_periodo(t0), "periodEnd": fmt_periodo(t1)})
    tabella = {}  # datetime -> {fonte: MW}
    for s in serie(root, "quantity"):
        cat = FONTI.get(s["psr"], "altro")
        segno = -1 if s["consumo"] else 1
        for t, v in s["punti"].items():
            riga = tabella.setdefault(t, {})
            riga[cat] = riga.get(cat, 0.0) + segno * v
    return tabella


def carico(token, eic, t0, t1):
    root = chiama(token, {"documentType": "A65", "processType": "A16",
                          "outBiddingZone_Domain": eic,
                          "periodStart": fmt_periodo(t0), "periodEnd": fmt_periodo(t1)})
    punti = {}
    for s in serie(root, "quantity"):
        punti.update(s["punti"])
    return pulisci_coda(punti)


def pulisci_coda(punti, soglia=0.75):
    """
    ENTSO-E pubblica gli ultimi quarti d'ora del carico in modo provvisorio e parziale
    (es. 116 MW per il Nord invece di 18.000). Toglie dalla coda i valori che crollano
    rispetto ai precedenti, cosi' 'adesso' e lo storico orario restano credibili.
    """
    if len(punti) < 6:
        return punti
    ordinati = sorted(punti)
    while len(ordinati) > 5:
        prec = sorted(punti[t] for t in ordinati[-5:-1])
        mediana = (prec[1] + prec[2]) / 2
        if mediana > 0 and punti[ordinati[-1]] < soglia * mediana:
            ordinati.pop()
        else:
            break
    return {t: punti[t] for t in ordinati}


def prezzi(token, eic, t0, t1):
    root = chiama(token, {"documentType": "A44",
                          "in_Domain": eic, "out_Domain": eic,
                          "contract_MarketAgreement.type": "A01",
                          "periodStart": fmt_periodo(t0), "periodEnd": fmt_periodo(t1)})
    punti = {}
    for s in serie(root, "price.amount"):
        punti.update(s["punti"])
    return punti


def flusso(token, verso, da, t0, t1):
    root = chiama(token, {"documentType": "A11",
                          "in_Domain": verso, "out_Domain": da,
                          "periodStart": fmt_periodo(t0), "periodEnd": fmt_periodo(t1)})
    punti = {}
    for s in serie(root, "quantity"):
        punti.update(s["punti"])
    return punti


def ultimo_completo(tabella):
    """Ultimo istante in cui hanno risposto quasi tutte le fonti (evita dati parziali)."""
    if not tabella:
        return None
    massimo = max(len(r) for r in tabella.values())
    for t in sorted(tabella, reverse=True):
        if len(tabella[t]) >= 0.8 * massimo:
            return t
    return max(tabella)


def ultimo(punti, entro=None):
    chiavi = [t for t in punti if entro is None or t <= entro]
    if not chiavi:
        return None, None
    t = max(chiavi)
    return t, punti[t]


def a_orario(punti):
    """Riduce una serie a medie orarie (per i grafici: meno dati, stessa forma)."""
    gruppi = {}
    for t, v in punti.items():
        h = t.replace(minute=0)
        gruppi.setdefault(h, []).append(v)
    return [[iso(h), round(sum(v) / len(v), 1)] for h, v in sorted(gruppi.items())]


def raccogli(token, ore):
    adesso = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    t0 = (adesso - timedelta(hours=ore)).replace(minute=0)
    t1 = adesso
    # prezzi: da inizio di oggi fino a fine domani
    p0 = adesso.replace(hour=0, minute=0) - timedelta(hours=1)
    p1 = p0 + timedelta(days=2, hours=1)

    risultato = {"aggiornato": iso(adesso), "fonte": "ENTSO-E Transparency Platform",
                 "zone": {}, "italia": {}, "estero": {}, "errori": []}

    # Tutte le richieste partono insieme (in parallelo): da server lontani, come quelli di
    # GitHub, ENTSO-E risponde lentamente e una alla volta non si finirebbe in tempo.
    lavori = {}
    for _, eic in ZONE.values():
        lavori[("prod", eic)] = (produzione, (token, eic, t0, t1))
        lavori[("car", eic)] = (carico, (token, eic, t0, t1))
        lavori[("prz", eic)] = (prezzi, (token, eic, p0, p1))
    lavori[("car", ITALIA)] = (carico, (token, ITALIA, t0, t1))
    for _, eic in ESTERO.values():
        lavori[("fl", ITALIA, eic)] = (flusso, (token, ITALIA, eic, t0, t1))
        lavori[("fl", eic, ITALIA)] = (flusso, (token, eic, ITALIA, t0, t1))
        lavori[("prod", eic)] = (produzione, (token, eic, t0, t1))
    with ThreadPoolExecutor(max_workers=PARALLELE) as pool:
        futuri = {k: pool.submit(f, *args) for k, (f, args) in lavori.items()}
    log(f"{len(futuri)} richieste completate")

    def R(chiave):
        """Risultato di una richiesta: il valore, oppure rilancia NessunDato/errore."""
        return futuri[chiave].result()

    tot_fonti, tot_carico = {}, 0.0
    storico_mix = {}  # ora ISO -> {fonte: MW} sommato su tutta l'Italia
    for sigla, (nome, eic) in ZONE.items():
        z = {"nome": nome}
        try:
            tab = R(("prod", eic))
            t = ultimo_completo(tab)
            if t:
                mix = {k: round(v, 1) for k, v in sorted(tab[t].items())}
                prod = sum(v for v in mix.values() if v > 0)
                rinn = sum(v for k, v in mix.items() if k in RINNOVABILI and v > 0)
                z.update(istante=iso(t), mix_MW=mix, produzione_MW=round(prod, 1),
                         rinnovabili_pct=round(100 * rinn / prod, 1) if prod else None)
                for k, v in mix.items():
                    tot_fonti[k] = tot_fonti.get(k, 0.0) + v
                z["storico_produzione"] = a_orario(
                    {tt: sum(x for x in r.values() if x > 0) for tt, r in tab.items()})
                # storico nazionale per fonte: medie orarie della zona, sommate tra zone
                cats = {c for r in tab.values() for c in r}
                for c in cats:
                    for h, v in a_orario({tt: r[c] for tt, r in tab.items() if c in r}):
                        riga = storico_mix.setdefault(h, {})
                        riga[c] = round(riga.get(c, 0.0) + v, 1)
        except NessunDato:
            pass
        except Exception as e:
            risultato["errori"].append(f"{sigla} produzione: {e}")

        try:
            pts = R(("car", eic))
            t, v = ultimo(pts)
            if t:
                z["carico_MW"] = round(v, 1)
                tot_carico += v
                z["storico_carico"] = a_orario(pts)
        except NessunDato:
            pass
        except Exception as e:
            risultato["errori"].append(f"{sigla} carico: {e}")

        try:
            pts = R(("prz", eic))
            t, v = ultimo(pts, entro=adesso)
            if t:
                z["prezzo_EUR_MWh"] = round(v, 2)
            z["prezzi"] = a_orario(pts)
        except NessunDato:
            pass
        except Exception as e:
            risultato["errori"].append(f"{sigla} prezzi: {e}")

        risultato["zone"][sigla] = z

    prod_it = sum(v for v in tot_fonti.values() if v > 0)
    rinn_it = sum(v for k, v in tot_fonti.items() if k in RINNOVABILI and v > 0)
    risultato["italia"] = {
        "mix_MW": {k: round(v, 1) for k, v in sorted(tot_fonti.items(), key=lambda x: -x[1])},
        "produzione_MW": round(prod_it, 1),
        "carico_MW": round(tot_carico, 1),
        "rinnovabili_pct": round(100 * rinn_it / prod_it, 1) if prod_it else None,
        "storico_mix": [[h, storico_mix[h]] for h in sorted(storico_mix)],
    }

    # Consumo nazionale: lo chiediamo per l'Italia intera, perche' non tutte le zone
    # pubblicano il proprio carico (la somma delle zone puo' risultare incompleta).
    try:
        pts = R(("car", ITALIA))
        t, v = ultimo(pts)
        if t:
            risultato["italia"]["carico_MW"] = round(v, 1)
            risultato["italia"]["carico_somma_zone_MW"] = round(tot_carico, 1)
            risultato["italia"]["storico_carico"] = a_orario(pts)
    except NessunDato:
        pass
    except Exception as e:
        risultato["errori"].append(f"IT carico: {e}")

    netto_tot = 0.0
    for sigla, (nome, eic) in ESTERO.items():
        e = {"nome": nome}
        try:
            imp = R(("fl", ITALIA, eic))
        except NessunDato:
            imp = {}
        except Exception as ex:
            risultato["errori"].append(f"{sigla} import: {ex}"); imp = {}
        try:
            exp = R(("fl", eic, ITALIA))
        except NessunDato:
            exp = {}
        except Exception as ex:
            risultato["errori"].append(f"{sigla} export: {ex}"); exp = {}
        ti, vi = ultimo(imp)
        te, ve = ultimo(exp)
        if ti or te:
            vi, ve = vi or 0.0, ve or 0.0
            e.update(import_MW=round(vi, 1), export_MW=round(ve, 1),
                     netto_MW=round(vi - ve, 1),  # positivo = l'Italia importa
                     istante=iso(max(t for t in (ti, te) if t)))
            netto_tot += vi - ve
        # mix di produzione del paese: serve a stimare da quali fonti arriva cio' che importiamo
        try:
            tab = R(("prod", eic))
            tt = ultimo_completo(tab)
            if tt:
                mix = {c: round(v, 1) for c, v in sorted(tab[tt].items())}
                prod = sum(v for v in mix.values() if v > 0)
                e.update(mix_MW=mix, mix_istante=iso(tt), produzione_MW=round(prod, 1),
                         rinnovabili_pct=round(100 * sum(v for c, v in mix.items()
                                               if c in RINNOVABILI and v > 0) / prod, 1) if prod else None)
        except NessunDato:
            pass
        except Exception as ex:
            risultato["errori"].append(f"{sigla} mix: {ex}")
        risultato["estero"][sigla] = e
    risultato["italia"]["import_netto_MW"] = round(netto_tot, 1)
    log("Scambi con l'estero: ok")
    return risultato


def salva(dati, percorso):
    os.makedirs(os.path.dirname(os.path.abspath(percorso)), exist_ok=True)
    tmp = percorso + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(dati, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, percorso)  # scrittura atomica: la pagina non legge mai un file a meta'


def main():
    ap = argparse.ArgumentParser(description="Dati elettrici Italia da ENTSO-E -> JSON")
    ap.add_argument("--out", default=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                  "dati", "italia_energia.json"))
    ap.add_argument("--ore", type=int, default=24, help="ore di storico (default 24)")
    ap.add_argument("--max-minuti", type=float, default=0, metavar="MIN",
                    help="tempo massimo per un giro: poi salva quello che ha (0 = nessun limite)")
    ap.add_argument("--loop", type=int, default=0, metavar="MIN",
                    help="ripeti ogni MIN minuti (0 = un solo giro)")
    a = ap.parse_args()
    token = leggi_token()

    global SCADENZA
    if not a.max_minuti and os.environ.get("GITHUB_ACTIONS"):
        a.max_minuti = 7  # su GitHub il lavoro ha 10 minuti: meglio salvare dati parziali che niente
    while True:
        SCADENZA = time.monotonic() + a.max_minuti * 60 if a.max_minuti else None
        try:
            log("Inizio raccolta dati da ENTSO-E")
            dati = raccogli(token, a.ore)
            salva(dati, a.out)
            it = dati["italia"]
            log(f"Salvato {a.out} - produzione {it['produzione_MW']:.0f} MW, "
                f"carico {it['carico_MW']:.0f} MW, rinnovabili {it['rinnovabili_pct']}%, "
                f"import netto {it['import_netto_MW']:.0f} MW, errori: {len(dati['errori'])}")
        except Exception as e:
            log(f"Giro fallito: {e}")
        if not a.loop:
            break
        time.sleep(a.loop * 60)


if __name__ == "__main__":
    main()
