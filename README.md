# Italia, adesso · La rete elettrica in diretta

Pagina web che mostra in tempo quasi reale produzione, consumi, scambi con l'estero e prezzi
dell'elettricità in Italia, per zona di mercato.

- `entsoe_italia.py` scarica i dati dalla ENTSO-E Transparency Platform e scrive `dati/italia_energia.json`
- `index.html` è la pagina (legge il JSON, si aggiorna da sola ogni 5 minuti)
- `.github/workflows/aggiorna.yml` esegue lo script ogni 15 minuti e pubblica su GitHub Pages

Il token ENTSO-E è salvato nei *Secrets* del repository con il nome `ENTSOE_TOKEN`.

Fonte dei dati: ENTSO-E Transparency Platform.

## Archivio giornaliero

- Ogni giorno, dopo l'01:00 (ora italiana), lo script salva il giorno precedente in `archivio/AAAA/AAAA-MM-GG.json`
  e aggiorna `archivio/indice.json` con i totali di tutti i giorni.
- Per riempire l'archivio all'indietro (una volta sola, dal computer di casa):

      python3 entsoe_italia.py --archivio archivio --recupera-da 2021-12-20
