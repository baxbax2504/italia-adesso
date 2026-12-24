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
  python3 entsoe_italia.py --archivio archivio --recupera-da 2021-12-20   -> riempie l'archivio
  python3 entsoe_italia.py --archivio archivio --ripara                   -> completa i giorni con buchi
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
from datetime import date, datetime, timedelta, timezone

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
PARALLELE = 6               # richieste contemporanee (ben sotto il limite di ENTSO-E)
ETA_MASSIMA_RIUSO = timedelta(hours=3)     # oltre, un dato vecchio non viene piu' riproposto
MIX_ESTERO_OGNI = timedelta(minutes=50)    # il mix dei paesi vicini cambia piano: basta una volta l'ora
SCARTO_ISTANTE = 5.0                       # % massima tra produzione+import e consumo per dirsi "coerente"
SENZA_MIX = {"MT"}                         # Malta non pubblica la produzione per fonte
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
    codice = None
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
                codice = e.code
                log(f"  ENTSO-E ha risposto {e.code} ({params.get('documentType')})")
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
        raise RuntimeError(f"ENTSO-E ha risposto {codice}")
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


def leggi_iso(testo):
    try:
        return parse_dt(testo)
    except (TypeError, ValueError):
        return None


def esegui(lavori):
    """
    Esegue le richieste in parallelo; quelle fallite vengono ritentate con calma (2 alla volta)
    se resta tempo. Ritorna {chiave: valore, None se ENTSO-E non ha dati, oppure eccezione}.
    """
    def giro(chiavi, quante):
        with ThreadPoolExecutor(max_workers=quante) as pool:
            futuri = {k: pool.submit(lavori[k][0], *lavori[k][1]) for k in chiavi}
        for k, f in futuri.items():
            try:
                ris[k] = f.result()
            except NessunDato:
                ris[k] = None
            except Exception as ex:
                ris[k] = ex
    ris = {}
    giro(list(lavori), PARALLELE)
    falliti = [k for k, v in ris.items() if isinstance(v, Exception)]
    if falliti and len(falliti) < len(lavori) and not (SCADENZA and time.monotonic() > SCADENZA - 60):
        log(f"{len(falliti)} richieste fallite su {len(lavori)}: le ritento")
        time.sleep(5)
        giro(falliti, 2)
    restano = sum(isinstance(v, Exception) for v in ris.values())
    log(f"{len(lavori) - restano} richieste riuscite su {len(lavori)}")
    return ris


def quota_rinnovabili(mix):
    prod = sum(v for v in mix.values() if v > 0)
    return round(100 * sum(v for c, v in mix.items() if c in RINNOVABILI and v > 0) / prod, 1) if prod else None


def recente(istante, adesso):
    t = leggi_iso(istante)
    return t is not None and adesso - t <= ETA_MASSIMA_RIUSO


def valore_a(punti, t, entro=timedelta(hours=3)):
    """Ultimo valore pubblicato fino all'istante t: (istante, valore), oppure (None, None)."""
    q, v = ultimo(punti or {}, entro=t)
    return (q, v) if q and t - q <= entro else (None, None)


def scegli_istante(tabelle, fissa, carico_it, saldo):
    """
    Sceglie il quarto d'ora da mostrare. Gli ultimi pubblicati sono spesso parziali: si prende il piu'
    recente in cui produzione + saldo estero e' vicina al consumo, cosi' tutti i numeri della pagina
    si riferiscono allo stesso momento e tornano tra loro. Ritorna (istante, scarto %).
    tabelle: produzione delle zone arrivate ora; fissa: MW delle zone riusate dal giro precedente;
    saldo: funzione istante -> MW importati al netto (None se manca un paese).
    """
    if not tabelle:
        return None, None
    fine = min(ultimo_completo(t) for t in tabelle)
    comuni = set(tabelle[0]).intersection(*tabelle[1:])
    candidati = sorted((t for t in comuni if fine - timedelta(hours=2) <= t <= fine), reverse=True)
    if not candidati:
        return None, None
    migliore = (None, None)
    for t in candidati:
        c, n = valore_a(carico_it, t, timedelta(hours=1))[1], saldo(t)
        if not c or n is None:
            continue
        p = fissa + sum(v for tab in tabelle for v in tab[t].values())
        scarto = round(100 * (p + n - c) / c, 1)
        if abs(scarto) <= SCARTO_ISTANTE:
            return t, scarto
        if migliore[0] is None or abs(scarto) < abs(migliore[1]):
            migliore = (t, scarto)
    return migliore if migliore[0] else (candidati[0], None)


def raccogli(token, ore, prima=None):
    """
    Un giro completo. 'prima' e' il JSON del giro precedente: se una richiesta fallisce si riusa
    l'ultimo valore valido di quella zona (o paese), segnandolo in "riusati". I totali nazionali
    si pubblicano solo se ci sono tutte e 7 le zone: meglio "non disponibile" che un numero falso.
    """
    prima = prima or {}
    p_zone, p_estero, p_italia = (prima.get(k) or {} for k in ("zone", "estero", "italia"))
    adesso = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    t0 = (adesso - timedelta(hours=ore)).replace(minute=0)
    t1 = adesso
    oggi = oggi_roma()[0]
    p0, p1 = mezzanotte_utc(oggi), mezzanotte_utc(oggi + timedelta(days=2))
    ultima_ora_domani = iso(p1 - timedelta(hours=1))

    risultato = {"aggiornato": iso(adesso), "fonte": "ENTSO-E Transparency Platform",
                 "zone": {}, "italia": {}, "estero": {}, "errori": [], "riusati": []}

    def prezzi_gia_noti(sigla):
        """I prezzi del giorno prima non cambiano: se ho gia' quelli di domani non li richiedo."""
        serie_p = (p_zone.get(sigla) or {}).get("prezzi_15") or []
        return bool(serie_p) and serie_p[0][0] == iso(p0) and serie_p[-1][0] >= ultima_ora_domani

    def mix_ancora_buono(sigla):
        t = leggi_iso((p_estero.get(sigla) or {}).get("mix_scaricato"))
        return t is not None and adesso - t < MIX_ESTERO_OGNI

    lavori = {}
    for sigla, (_, eic) in ZONE.items():
        lavori[("prod", eic)] = (produzione, (token, eic, t0, t1))
        lavori[("car", eic)] = (carico, (token, eic, t0, t1))
        if not prezzi_gia_noti(sigla):
            lavori[("prz", eic)] = (prezzi, (token, eic, p0, p1))
    lavori[("car", ITALIA)] = (carico, (token, ITALIA, t0, t1))
    for sigla, (_, eic) in ESTERO.items():
        lavori[("fl", ITALIA, eic)] = (flusso, (token, ITALIA, eic, t0, t1))
        lavori[("fl", eic, ITALIA)] = (flusso, (token, eic, ITALIA, t0, t1))
        if sigla not in SENZA_MIX and not mix_ancora_buono(sigla):
            lavori[("prod", eic)] = (produzione, (token, eic, t0, t1))
    ris = esegui(lavori)

    def errore(chiave, nome):
        v = ris.get(chiave)
        if isinstance(v, Exception):
            risultato["errori"].append(f"{nome}: {v}")
            return True
        return False

    def riusa(dest, vecchio, campi, istante, nome):
        """Copia dal giro precedente i campi indicati, se il dato non e' troppo vecchio."""
        if vecchio and recente(vecchio.get(istante), adesso):
            for c in campi:
                if c in vecchio:
                    dest[c] = vecchio[c]
            risultato["riusati"].append({"dato": nome, "istante": vecchio[istante]})

    # ------------------------------------------------ istante comune a tutta la pagina
    tabelle, fissa = [], 0.0
    for sigla, (_, eic) in ZONE.items():
        tab, vz = _val(ris, ("prod", eic)), p_zone.get(sigla) or {}
        if tab:
            tabelle.append(tab)
        elif recente(vz.get("istante"), adesso):
            fissa += sum(vz["mix_MW"].values())

    def saldo(t):
        tot = 0.0
        for sigla, (_, eic) in ESTERO.items():
            a, b = ris.get(("fl", ITALIA, eic)), ris.get(("fl", eic, ITALIA))
            if isinstance(a, Exception) or isinstance(b, Exception) or not (a or b):
                n = (p_estero.get(sigla) or {}).get("netto_MW")
                if n is None:
                    return None
                tot += n
            else:
                tot += (valore_a(a, t)[1] or 0.0) - (valore_a(b, t)[1] or 0.0)
        return tot

    istante, scarto = scegli_istante(tabelle, fissa, _val(ris, ("car", ITALIA)), saldo)
    limite = istante or adesso

    # ------------------------------------------------ zone italiane
    for sigla, (nome, eic) in ZONE.items():
        z, vz = {"nome": nome}, p_zone.get(sigla) or {}
        errore(("prod", eic), f"{sigla} produzione")
        tab = _val(ris, ("prod", eic))
        t = (istante if istante in tab else ultimo_completo(tab)) if tab else None
        if t:
            mix = {k: round(v, 1) for k, v in sorted(tab[t].items())}
            z.update(istante=iso(t), mix_MW=mix,
                     produzione_MW=round(sum(v for v in mix.values() if v > 0), 1),
                     rinnovabili_pct=quota_rinnovabili(mix))
            per_ora = {}
            for c in {c for r in tab.values() for c in r}:
                for h, v in a_orario({tt: r[c] for tt, r in tab.items() if c in r and tt <= t}):
                    per_ora.setdefault(h, {})[c] = v
            z["storico_mix"] = [[h, per_ora[h]] for h in sorted(per_ora)]
        else:
            riusa(z, vz, ("istante", "mix_MW", "produzione_MW", "rinnovabili_pct", "storico_mix"),
                  "istante", f"{nome}, produzione")

        errore(("car", eic), f"{sigla} carico")
        pts = _val(ris, ("car", eic))
        t, v = valore_a(pts, limite)
        if t:
            z.update(carico_MW=round(v, 1), carico_istante=iso(t),
                     storico_carico=a_orario({q: x for q, x in pts.items() if q <= limite}))
        else:
            riusa(z, vz, ("carico_MW", "carico_istante", "storico_carico"), "carico_istante", f"{nome}, consumo")

        errore(("prz", eic), f"{sigla} prezzi")
        pts = _val(ris, ("prz", eic))
        serie_p = [[iso(t), round(v, 2)] for t, v in sorted(pts.items())] if pts else \
                  [p for p in vz.get("prezzi_15") or [] if p[0] >= iso(p0)]
        if serie_p:
            valide = {parse_dt(t): v for t, v in serie_p}
            t, v = ultimo(valide, entro=adesso)
            if t and adesso - t < timedelta(hours=1):
                z["prezzo_EUR_MWh"] = v
            z["prezzi_15"] = serie_p
            z["prezzi"] = a_orario(valide)
        risultato["zone"][sigla] = z

    # ------------------------------------------------ Italia intera
    zone = risultato["zone"]
    it = risultato["italia"]
    mancanti = [z["nome"] for z in zone.values() if not z.get("mix_MW")]
    it["completo"], it["zone_mancanti"] = not mancanti, mancanti
    if not mancanti:
        tot = {}
        for z in zone.values():
            for c, v in z["mix_MW"].items():
                tot[c] = tot.get(c, 0.0) + v
        it.update(mix_MW={c: round(v, 1) for c, v in sorted(tot.items(), key=lambda x: -x[1])},
                  produzione_MW=round(sum(v for v in tot.values() if v > 0), 1),
                  rinnovabili_pct=quota_rinnovabili(tot),
                  istante=min(z["istante"] for z in zone.values()))
    # storico nazionale: solo le ore in cui ci sono tutte le zone
    storici = [dict(map(tuple, z.get("storico_mix") or [])) for z in zone.values()]
    comuni = set(storici[0]).intersection(*storici[1:])
    it["storico_mix"] = []
    for h in sorted(comuni):
        riga = {}
        for st in storici:
            for c, v in st[h].items():
                riga[c] = round(riga.get(c, 0.0) + v, 1)
        it["storico_mix"].append([h, riga])

    errore(("car", ITALIA), "Italia consumo")
    pts = _val(ris, ("car", ITALIA))
    t, v = valore_a(pts, limite)
    if t:
        it.update(carico_MW=round(v, 1), carico_istante=iso(t),
                  storico_carico=a_orario({q: x for q, x in pts.items() if q <= limite}))
    else:
        riusa(it, p_italia, ("carico_MW", "carico_istante", "storico_carico"), "carico_istante", "Italia, consumo")

    # ------------------------------------------------ scambi con l'estero
    for sigla, (nome, eic) in ESTERO.items():
        e, ve = {"nome": nome}, p_estero.get(sigla) or {}
        k_imp, k_exp = ("fl", ITALIA, eic), ("fl", eic, ITALIA)
        fallito = [errore(k_imp, f"{sigla} import"), errore(k_exp, f"{sigla} export")]
        imp, exp = _val(ris, k_imp) or {}, _val(ris, k_exp) or {}
        if not any(fallito) and (imp or exp):
            # stesso istante per le due direzioni, altrimenti il saldo non ha senso
            t = min(limite, *(max(x) for x in (imp, exp) if x))
            vi, vx = valore_a(imp, t)[1] or 0.0, valore_a(exp, t)[1] or 0.0
            e.update(import_MW=round(vi, 1), export_MW=round(vx, 1), netto_MW=round(vi - vx, 1), istante=iso(t))
        else:
            riusa(e, ve, ("import_MW", "export_MW", "netto_MW", "istante"), "istante", f"{nome}, scambi")

        # mix di produzione del paese: serve a stimare da quali fonti arriva cio' che importiamo
        campi_mix = ("mix_MW", "mix_istante", "mix_scaricato", "produzione_MW", "rinnovabili_pct")
        if ("prod", eic) in ris:
            errore(("prod", eic), f"{sigla} mix")
            tab = _val(ris, ("prod", eic))
            t = ultimo_completo(tab) if tab else None
            if t:
                mix = {c: round(v, 1) for c, v in sorted(tab[t].items())}
                e.update(mix_MW=mix, mix_istante=iso(t), mix_scaricato=iso(adesso),
                         produzione_MW=round(sum(v for v in mix.values() if v > 0), 1),
                         rinnovabili_pct=quota_rinnovabili(mix))
            else:
                riusa(e, ve, campi_mix, "mix_istante", f"{nome}, fonti")
        elif sigla not in SENZA_MIX:
            e.update({c: ve[c] for c in campi_mix if c in ve})  # preso meno di un'ora fa
        risultato["estero"][sigla] = e
    noti = [e["netto_MW"] for e in risultato["estero"].values() if "netto_MW" in e]
    if scarto is not None:
        it["scarto_pct"] = scarto  # produzione + import rispetto al consumo: controllo di coerenza
    it["estero_completo"] = len(noti) == len(ESTERO)
    it["import_netto_MW"] = round(sum(noti), 1) if it["estero_completo"] else None
    return risultato


# ================================================================ ARCHIVIO
# Un file per ogni giorno (ora italiana): archivio/AAAA/AAAA-MM-GG.json, piu' archivio/indice.json
# con i totali di tutti i giorni. Il giorno di ieri viene salvato in automatico; con
# --recupera-da si riempie l'archivio all'indietro, un mese alla volta.

def offset_roma(t_utc):
    """Ore di differenza tra Roma e UTC (1 in inverno, 2 in estate). Regola UE, senza librerie."""
    y = t_utc.year
    def ultima_domenica(mese):
        d = datetime(y, mese + 1, 1, tzinfo=timezone.utc) - timedelta(days=1)
        return d - timedelta(days=(d.weekday() + 1) % 7)
    inizio = ultima_domenica(3).replace(hour=1)
    fine = ultima_domenica(10).replace(hour=1)
    return 2 if inizio <= t_utc < fine else 1


def mezzanotte_utc(g):
    """Istante UTC della mezzanotte italiana del giorno g (date)."""
    base = datetime(g.year, g.month, g.day, tzinfo=timezone.utc)
    return base - timedelta(hours=offset_roma(base - timedelta(hours=1)))


def oggi_roma():
    adesso = datetime.now(timezone.utc)
    return (adesso + timedelta(hours=offset_roma(adesso))).date(), adesso


def percorso_giorno(cartella, g):
    return os.path.join(cartella, f"{g.year:04d}", f"{g.isoformat()}.json")


def _orarie(punti, s, e):
    """Medie orarie tra s ed e: {ora_utc: valore}."""
    gruppi = {}
    for t, v in punti.items():
        if s <= t < e:
            gruppi.setdefault(t.replace(minute=0), []).append(v)
    return {h: sum(v) / len(v) for h, v in gruppi.items()}


def scarica_periodo(token, a, b):
    """Tutte le richieste per il periodo [a, b), in parallelo. Ritorna {chiave: valore o eccezione}."""
    lavori = {}
    for _, eic in ZONE.values():
        lavori[("prod", eic)] = (produzione, (token, eic, a, b))
        lavori[("car", eic)] = (carico, (token, eic, a, b))
        lavori[("prz", eic)] = (prezzi, (token, eic, a, b))
    lavori[("car", ITALIA)] = (carico, (token, ITALIA, a, b))
    for _, eic in ESTERO.values():
        lavori[("fl", ITALIA, eic)] = (flusso, (token, ITALIA, eic, a, b))
        lavori[("fl", eic, ITALIA)] = (flusso, (token, eic, ITALIA, a, b))
        if eic != ESTERO["MT"][1]:
            lavori[("prod", eic)] = (produzione, (token, eic, a, b))
    return esegui(lavori)


def _val(ris, k):
    v = ris.get(k)
    return None if v is None or isinstance(v, Exception) else v


def costruisci_giorno(ris, g):
    """Dal risultato di scarica_periodo ricava il file di un giorno (ora italiana)."""
    s, e = mezzanotte_utc(g), mezzanotte_utc(g + timedelta(days=1))
    ore = []
    h = s
    while h < e:
        ore.append(h)
        h += timedelta(hours=1)
    def serie_oraria(punti, cifre=0):
        if not punti:
            return None
        o = _orarie(punti, s, e)
        if not o:
            return None
        return [round(o[h], cifre) if h in o else None for h in ore] if cifre else \
               [int(round(o[h])) if h in o else None for h in ore]

    out = {"v": 1, "giorno": g.isoformat(), "ore": [iso(h) for h in ore],
           "italia": {"mix": {}}, "zone": {}, "estero": {}}
    mix_it = {}  # fonte -> {ora: MW}
    zona_carico = {}
    for sigla, (_, eic) in ZONE.items():
        z = {}
        tab = _val(ris, ("prod", eic))
        if tab:
            cats = {c for r in tab.values() for c in r}
            tot = {}
            for c in cats:
                o = _orarie({t: r[c] for t, r in tab.items() if c in r}, s, e)
                for hh, v in o.items():
                    mix_it.setdefault(c, {})
                    mix_it[c][hh] = mix_it[c].get(hh, 0.0) + v
                    if v > 0:
                        tot[hh] = tot.get(hh, 0.0) + v
            z["prod"] = [int(round(tot[hh])) if hh in tot else None for hh in ore]
        car = _val(ris, ("car", eic))
        z["carico"] = serie_oraria(car)
        zona_carico[sigla] = _orarie(car, s, e) if car else {}
        z["prezzo"] = serie_oraria(_val(ris, ("prz", eic)), 2)
        out["zone"][sigla] = z
    for c, o in mix_it.items():
        out["italia"]["mix"][c] = [int(round(o[hh])) if hh in o else None for hh in ore]
    car_it = _val(ris, ("car", ITALIA))
    out["italia"]["carico"] = serie_oraria(car_it)

    # scambi e mix dei paesi vicini
    import_fonti = {}
    netto_tot = 0.0
    for sigla, (_, eic) in ESTERO.items():
        imp = _orarie(_val(ris, ("fl", ITALIA, eic)) or {}, s, e)
        exp = _orarie(_val(ris, ("fl", eic, ITALIA)) or {}, s, e)
        netto = {hh: imp.get(hh, 0.0) - exp.get(hh, 0.0) for hh in set(imp) | set(exp)}
        x = {"netto": [int(round(netto[hh])) if hh in netto else None for hh in ore]} if netto else {}
        tab = _val(ris, ("prod", eic))
        if tab:
            mwh = {}
            for c in {c for r in tab.values() for c in r}:
                o = _orarie({t: r[c] for t, r in tab.items() if c in r}, s, e)
                v = sum(v for v in o.values() if v > 0)
                if v > 0:
                    mwh[c] = int(round(v))
            if mwh:
                x["mix_MWh"] = mwh
                quota = {c: v / sum(mwh.values()) for c, v in mwh.items()}
                imp_pos = sum(v for v in netto.values() if v > 0)
                for c, q in quota.items():
                    import_fonti[c] = import_fonti.get(c, 0.0) + imp_pos * q
        netto_tot += sum(netto.values())
        out["estero"][sigla] = x

    # totali del giorno
    fonti = {c: sum(v for v in o.values() if v > 0) for c, o in mix_it.items()}
    prod = sum(fonti.values())
    if car_it:
        cons = sum(_orarie(car_it, s, e).values())
    else:
        cons = sum(sum(o.values()) for o in zona_carico.values())
    # prezzo nazionale orario: media delle zone pesata sul consumo
    pr_ora = []
    for hh in ore:
        num = den = 0.0
        for sigla, (_, eic) in ZONE.items():
            pz = _orarie(_val(ris, ("prz", eic)) or {}, s, e).get(hh)
            w = zona_carico.get(sigla, {}).get(hh, 1.0)
            if pz is not None:
                num += pz * w; den += w
        if den:
            pr_ora.append(num / den)
    rinn = sum(v for c, v in fonti.items() if c in RINNOVABILI)
    out["totali"] = {
        "produzione_MWh": int(round(prod)), "consumo_MWh": int(round(cons)),
        "import_netto_MWh": int(round(netto_tot)),
        "fonti_MWh": {c: int(round(v)) for c, v in sorted(fonti.items(), key=lambda x: -x[1]) if v >= 1},
        "import_fonti_MWh": {c: int(round(v)) for c, v in sorted(import_fonti.items(), key=lambda x: -x[1]) if v >= 1},
        "rinnovabili_pct": round(100 * rinn / prod, 1) if prod else None,
        "prezzo_medio": round(sum(pr_ora) / len(pr_ora), 2) if pr_ora else None,
        "prezzo_min": round(min(pr_ora), 2) if pr_ora else None,
        "prezzo_max": round(max(pr_ora), 2) if pr_ora else None,
        "ore_con_dati": sum(1 for hh in ore if any(hh in o for o in mix_it.values())),
    }
    return out


def lacune(d):
    """Pezzi mancanti in un giorno d'archivio (zone o paesi per cui una richiesta era fallita)."""
    out = []
    for sigla, z in d["zone"].items():
        for campo in ("prod", "carico", "prezzo"):
            v = z.get(campo)
            if not v or any(x is None for x in v):
                out.append(f"{sigla} {campo}")
    for sigla, e in d["estero"].items():
        if not e.get("netto"):
            out.append(f"{sigla} scambi")
        if sigla not in SENZA_MIX and not e.get("mix_MWh"):
            out.append(f"{sigla} mix")
    return out


def bilancio(d):
    """
    Controllo di qualita': produzione + saldo estero deve essere circa uguale al consumo.
    Ritorna (scarto % del giorno, ore con scarto oltre SCARTO_ORA). Scarti grandi = dato errato alla fonte.
    """
    car = d["italia"].get("carico") or []
    p_tot = c_tot = 0.0
    storte = 0
    for h, c in enumerate(car):
        if not c:
            continue
        p = sum(v[h] or 0 for v in d["italia"]["mix"].values())
        p += sum((e["netto"][h] or 0) for e in d["estero"].values() if e.get("netto"))
        p_tot += p
        c_tot += c
        if abs(p - c) > SCARTO_ORA * c:
            storte += 1
    return (round(100 * (p_tot - c_tot) / c_tot, 1) if c_tot else None), storte


SCARTO_ORA = 0.12      # scarto orario oltre il quale l'ora e' sospetta (di norma sta entro il 5%)
SCARTO_GIORNO = 6.0    # idem sul giorno intero, in %
GRUPPI_RECORD = {      # come nella pagina
    "gas": ["gas"], "solare": ["solare"], "eolico": ["eolico"], "idro": ["idro"],
    "fossili": ["carbone", "petrolio"], "biogeo": ["biomasse", "geotermico", "altre_rinnovabili"],
}


def calcola_record(giorni):
    """Primati dell'archivio, esclusi i giorni con dati sospetti e quelli subito accanto."""
    sospetti = set()
    for d, scarto, storte in giorni:
        if scarto is None or abs(scarto) > SCARTO_GIORNO or storte >= 2:
            g = date.fromisoformat(d["giorno"])
            sospetti.update((g + timedelta(days=k)).isoformat() for k in (-1, 0, 1))
    rec = {"fonti": {}, "altri": {}}

    def prova(dove, chiave, valore, quando, minimo=False, **extra):
        if valore is None:
            return
        r = dove.get(chiave)
        if r is None or (valore < r["valore"] if minimo else valore > r["valore"]):
            dove[chiave] = dict(valore=valore, quando=quando, **extra)

    n = 0
    for d, _, _ in giorni:
        g = d["giorno"]
        if g in sospetti:
            continue
        n += 1
        ore, t, mix = d["ore"], d["totali"], d["italia"]["mix"]
        for k, fonti in GRUPPI_RECORD.items():
            r = rec["fonti"].setdefault(k, {})
            for h, o in enumerate(ore):
                prova(r, "ora", sum(max(0, mix[c][h] or 0) for c in fonti if c in mix), o)
            prova(r, "giorno", sum(t["fonti_MWh"].get(c, 0) for c in fonti), g)
        a = rec["altri"]
        for o, c in zip(ore, d["italia"].get("carico") or []):
            prova(a, "consumo_max", c, o)
            prova(a, "consumo_min", c, o, minimo=True)
        prova(a, "rinnovabili_max", t.get("rinnovabili_pct"), g)
        prova(a, "rinnovabili_min", t.get("rinnovabili_pct"), g, minimo=True)
        prova(a, "prezzo_giorno_max", t.get("prezzo_medio"), g)
        prova(a, "prezzo_giorno_min", t.get("prezzo_medio"), g, minimo=True)
        prova(a, "import_giorno_max", t.get("import_netto_MWh"), g)
        prova(a, "nucleare_giorno_max", (t.get("import_fonti_MWh") or {}).get("nucleare"), g)
    rec["giorni_usati"] = n
    rec["giorni_esclusi"] = sorted(sospetti & {d["giorno"] for d, _, _ in giorni})
    return rec


def scrivi_json(dati, percorso):
    os.makedirs(os.path.dirname(os.path.abspath(percorso)), exist_ok=True)
    tmp = percorso + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(dati, fh, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, percorso)


VERSIONE_INDICE = 2


def leggi_json(percorso):
    try:
        with open(percorso, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def aggiorna_indice(cartella):
    """Ricostruisce indice.json (totali di ogni giorno) e record.json leggendo tutto l'archivio."""
    righe, giorni = [], []
    for anno in sorted(os.listdir(cartella)) if os.path.isdir(cartella) else []:
        cart = os.path.join(cartella, anno)
        if not (anno.isdigit() and os.path.isdir(cart)):
            continue
        for f in sorted(os.listdir(cart)):
            d = leggi_json(os.path.join(cart, f)) if f.endswith(".json") else None
            if not d or "totali" not in d:
                continue
            t = d["totali"]
            scarto, storte = bilancio(d)
            giorni.append((d, scarto, storte))
            righe.append([f[:-5], round(t.get("produzione_MWh", 0) / 1000, 1),
                          round(t.get("consumo_MWh", 0) / 1000, 1), t.get("rinnovabili_pct"),
                          t.get("prezzo_medio"), round(t.get("import_netto_MWh", 0) / 1000, 1),
                          {c: round(v / 1000, 1) for c, v in t.get("fonti_MWh", {}).items()},
                          round(t.get("import_fonti_MWh", {}).get("nucleare", 0) / 1000, 1)])
    rec = calcola_record(giorni)
    sospetti = [d["giorno"] for d, sc, st in giorni if sc is None or abs(sc) > SCARTO_GIORNO or st >= 2]
    scrivi_json({"versione": VERSIONE_INDICE,
                 "campi": ["giorno", "produzione_GWh", "consumo_GWh", "rinnovabili_pct",
                           "prezzo_medio", "import_netto_GWh", "fonti_GWh", "nucleare_importato_GWh"],
                 "sospetti": sospetti, "giorni": righe}, os.path.join(cartella, "indice.json"))
    scrivi_json(rec, os.path.join(cartella, "record.json"))
    return len(righe)


def controlla_indice(cartella):
    """Crea indice e record se mancano o sono di una versione precedente dello script."""
    ind = leggi_json(os.path.join(cartella, "indice.json"))
    if os.path.isdir(cartella) and (not ind or ind.get("versione") != VERSIONE_INDICE
                                    or not os.path.exists(os.path.join(cartella, "record.json"))):
        log(f"Indice e record ricostruiti: {aggiorna_indice(cartella)} giorni")


MAX_TENTATIVI = 5  # quante volte riprovare in automatico un giorno rimasto con dei buchi


def da_scaricare(cartella, g, ripara):
    d = leggi_json(percorso_giorno(cartella, g))
    if d is None:
        return True
    if ripara:
        return bool(lacune(d))
    return bool(d.get("incompleto")) and d.get("tentativi", 1) < MAX_TENTATIVI


def archivia(token, cartella, da, a, ripara=False):
    """
    Salva i giorni da 'da' ad 'a' compresi, a blocchi di un mese. Salta quelli gia' completi.
    Un giorno esistente viene sostituito solo se la nuova versione ha meno buchi.
    """
    g, nuovi = da, 0
    while g <= a:
        fine = min(a, (g.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1))
        elenco = [g + timedelta(days=i) for i in range((fine - g).days + 1)]
        elenco = [x for x in elenco if da_scaricare(cartella, x, ripara)]
        if elenco:
            t0 = time.monotonic()
            ris = scarica_periodo(token, mezzanotte_utc(elenco[0]), mezzanotte_utc(elenco[-1] + timedelta(days=1)))
            falliti = [k for k, v in ris.items() if isinstance(v, Exception)]
            for gg in elenco:
                dati, dove = costruisci_giorno(ris, gg), percorso_giorno(cartella, gg)
                vecchio = leggi_json(dove)
                if falliti:
                    dati["incompleto"] = True
                    dati["tentativi"] = (vecchio or {}).get("tentativi", 0) + 1
                # senza la produzione di tutte le zone i totali sarebbero falsi: riprovera' al prossimo giro
                zone_ok = all(z.get("prod") and sum(x is not None for x in z["prod"]) >= 20
                              for z in dati["zone"].values())
                if not zone_ok or (dati["totali"]["consumo_MWh"] == 0):
                    continue
                if vecchio is None or len(lacune(dati)) < len(lacune(vecchio)):
                    scrivi_json(dati, dove)
                    nuovi += 1
                elif vecchio.get("incompleto"):
                    vecchio["tentativi"] = vecchio.get("tentativi", 1) + 1
                    if not falliti:
                        vecchio.pop("incompleto")  # ENTSO-E ha risposto: quei dati non esistono
                    scrivi_json(vecchio, dove)
            log(f"Archivio {elenco[0]} -> {elenco[-1]}: {len(elenco)} giorni in {time.monotonic() - t0:.0f} s"
                + (f", {len(falliti)} richieste fallite" if falliti else ""))
        g = fine + timedelta(days=1)
    if nuovi:
        log(f"Archivio: {nuovi} giorni salvati, {aggiorna_indice(cartella)} in totale")
    return nuovi


def salva(dati, percorso):
    os.makedirs(os.path.dirname(os.path.abspath(percorso)), exist_ok=True)
    tmp = percorso + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(dati, fh, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, percorso)  # scrittura atomica: la pagina non legge mai un file a meta'


def main():
    ap = argparse.ArgumentParser(description="Dati elettrici Italia da ENTSO-E -> JSON")
    ap.add_argument("--out", default=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                  "dati", "italia_energia.json"))
    ap.add_argument("--ore", type=int, default=24, help="ore di storico (default 24)")
    ap.add_argument("--archivio", metavar="CARTELLA",
                    help="cartella dell'archivio giornaliero: salva in automatico i giorni passati mancanti")
    ap.add_argument("--recupera-da", metavar="AAAA-MM-GG",
                    help="riempie l'archivio da questa data fino a ieri, poi esce (richiede --archivio)")
    ap.add_argument("--ripara", action="store_true",
                    help="riscarica i giorni dell'archivio rimasti con dei buchi, poi esce (richiede --archivio)")
    ap.add_argument("--giorni-indietro", type=int, default=7,
                    help="nel funzionamento normale, quanti giorni recenti controllare nell'archivio (default 7)")
    ap.add_argument("--max-minuti", type=float, default=0, metavar="MIN",
                    help="tempo massimo per un giro: poi salva quello che ha (0 = nessun limite)")
    ap.add_argument("--loop", type=int, default=0, metavar="MIN",
                    help="ripeti ogni MIN minuti (0 = un solo giro)")
    a = ap.parse_args()
    token = leggi_token()

    global SCADENZA, PARALLELE
    if a.recupera_da or a.ripara:
        if not a.archivio:
            sys.exit("--recupera-da e --ripara richiedono anche --archivio CARTELLA")
        PARALLELE = 3  # richieste grandi (un mese ciascuna): meglio non esagerare
        ieri = oggi_roma()[0] - timedelta(days=1)
        inizio = a.recupera_da
        if not inizio:
            ind = leggi_json(os.path.join(a.archivio, "indice.json")) or {}
            if not ind.get("giorni"):
                sys.exit("Archivio vuoto: usa prima --recupera-da AAAA-MM-GG")
            inizio = ind["giorni"][0][0]
        archivia(token, a.archivio, date.fromisoformat(inizio), ieri, ripara=a.ripara)
        controlla_indice(a.archivio)
        return
    if not a.max_minuti and os.environ.get("GITHUB_ACTIONS"):
        a.max_minuti = 7  # su GitHub il lavoro ha 15 minuti: meglio dati parziali che niente
    while True:
        SCADENZA = time.monotonic() + a.max_minuti * 60 if a.max_minuti else None
        try:
            if a.archivio:
                controlla_indice(a.archivio)
            log("Inizio raccolta dati da ENTSO-E")
            dati = raccogli(token, a.ore, leggi_json(a.out))
            it = dati["italia"]
            if not it.get("completo") and not it.get("carico_MW"):
                raise RuntimeError(f"nessun dato utile ({len(dati['errori'])} richieste fallite), "
                                   f"lascio il file precedente. Primo errore: {dati['errori'][:1]}")
            salva(dati, a.out)
            n = lambda v, u: "n.d." if v is None else f"{v:.0f} {u}"
            log(f"Salvato {a.out} - produzione {n(it.get('produzione_MW'), 'MW')}, "
                f"carico {n(it.get('carico_MW'), 'MW')}, rinnovabili {n(it.get('rinnovabili_pct'), '%')}, "
                f"import netto {n(it.get('import_netto_MW'), 'MW')}, errori: {len(dati['errori'])}, "
                f"riusati: {len(dati['riusati'])}")
            if a.archivio:
                oggi, adesso = oggi_roma()
                # dopo l'01:00 italiana il giorno prima e' completo; se ENTSO-E sta faticando, aspetto
                if (adesso + timedelta(hours=offset_roma(adesso))).hour >= 1:
                    if len(dati["errori"]) <= 3:
                        archivia(token, a.archivio, oggi - timedelta(days=a.giorni_indietro), oggi - timedelta(days=1))
                    else:
                        log("Archivio rimandato: troppe richieste fallite in questo giro")
        except Exception as e:
            log(f"Giro fallito: {e}")
        if not a.loop:
            break
        time.sleep(a.loop * 60)


if __name__ == "__main__":
    main()
