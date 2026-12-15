# Bandi feed

Scraper giornaliero di bandi e avvisi (per ora: formazione) con pagina-feed.

1. Crea un repository su GitHub e carica questi file.
2. Settings → Pages → Deploy from branch → `main` / root.
3. Actions → "scrape" → Run workflow (poi parte da solo ogni giorno).
4. Apri la pagina Pages: `index.html` legge `data/items.json`.

Parole chiave e fonti si modificano in `config.yaml`.
In locale: `pip install -r requirements.txt && python scraper/run.py`.

Il BURC è pubblicato come PDF dell'intero bollettino: lo scraper scarica gli
ultimi numeri non ancora letti e tiene le pagine che contengono le parole chiave.
Rispetta robots.txt e termini d'uso dei siti; la pausa tra le richieste è in `config.yaml`.

## Analisi con Claude e aggiornamento da pagina

1. Settings → Secrets and variables → Actions → New secret: `ANTHROPIC_API_KEY`.
2. Il workflow parte due volte al giorno (05:00 e 17:00 UTC). Del BURC analizza solo l'ultimo bollettino, una volta sola.
3. Pulsante "Aggiorna ora": crea un token fine-grained (Settings → Developer settings → Personal access tokens)
   limitato a questo repository con permesso Actions: Read and write. La pagina lo chiede la prima volta e lo
   conserva nel browser (localStorage): usa un browser tuo e revoca il token se lo perdi.
