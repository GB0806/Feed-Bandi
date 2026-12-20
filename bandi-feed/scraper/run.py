# Va salvato come .github/workflows/scrape.yml nella RADICE del repository (il progetto sta in bandi/)
name: scrape
on:
  schedule: [{cron: "0 5,17 * * *"}]     # due volte al giorno (05:00 e 17:00 UTC)
  workflow_dispatch:                     # avvio manuale e pulsante della pagina
    inputs:
      analisi_claude:
        description: Esegui anche l'analisi con Claude (abbonamento)
        type: boolean
        default: false
permissions:
  contents: write
  id-token: write                        # richiesto dall'azione di Claude Code
  issues: write
  pull-requests: write
concurrency: scrape
defaults:
  run:
    working-directory: bandi
jobs:
  run:
    runs-on: ubuntu-latest
    timeout-minutes: 40
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
          cache: pip
          cache-dependency-path: bandi/requirements.txt
      - run: pip install -r requirements.txt
      - name: Browser per il MEPA (pagine caricate via JavaScript)
        run: python -m playwright install --with-deps chromium
      - id: raccogli
        run: python scraper/run.py raccogli
      - name: Analisi con Claude (facoltativa, spenta di default)
        # si attiva con la variabile del repository ANALISI_CLAUDE = true, oppure spuntando la casella in un avvio manuale
        if: steps.raccogli.outputs.n != '0' && (inputs.analisi_claude == true || vars.ANALISI_CLAUDE == 'true')
        continue-on-error: true          # se fallisce, si tengono comunque gli estratti
        uses: anthropics/claude-code-action@v1
        with:
          claude_code_oauth_token: ${{ secrets.CLAUDE_CODE_OAUTH_TOKEN }}
          prompt: "Esegui le istruzioni contenute nel file bandi/analisi.md"
          claude_args: '--allowedTools "Read,Write" --max-turns 10 --model sonnet'
      - run: python scraper/run.py unisci
      - run: |
          git config user.name "bandi-bot"
          git config user.email "bot@users.noreply.github.com"
          git add data
          git diff --staged --quiet || (git commit -m "Aggiorna dati" && git pull --rebase && git push)
