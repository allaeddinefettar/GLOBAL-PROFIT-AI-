name: GLOBAL PROFIT AI TITAN

on:
  workflow_dispatch:
  schedule:
    - cron: "*/15 * * * *"

permissions:
  contents: write

concurrency:
  group: titan-bot
  cancel-in-progress: false

jobs:
  run-bot:
    runs-on: ubuntu-latest
    timeout-minutes: 10

    steps:
      - name: Checkout project
        uses: actions/checkout@v4

      - name: Setup Python
        uses: actions/setup-python@v5
        with:
          python-version: "3.11"

      - name: Install dependencies
        run: |
          pip install -r requirements.txt

      - name: Run TITAN
        run: |
          python bot.py

      - name: Save paper trading state
        if: always()
        run: |
          git config user.name "github-actions[bot]"
          git config user.email "41898282+github-actions[bot]@users.noreply.github.com"

          if [ -f titan_kraken_state.json ]; then
            git add -f titan_kraken_state.json
          fi

          if [ -f titan_kraken_trades.jsonl ]; then
            git add -f titan_kraken_trades.jsonl
          fi

          if ! git diff --cached --quiet; then
            git commit -m "Update TITAN Kraken paper state"
            git pull --rebase origin main || true
            git push
          else
            echo "No paper trading files to update"
          fi