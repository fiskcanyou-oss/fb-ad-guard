name: FB Ad Guard Apply Approval

on:
  workflow_dispatch:
    inputs:
      allow_write:
        description: "是否允许真实写库（0 或 1）"
        required: false
        default: "0"
        type: string

permissions:
  contents: write

concurrency:
  group: fb-ad-guard-main-queue
  cancel-in-progress: false

jobs:
  apply-approval:
    runs-on: ubuntu-latest
    steps:
      - name: Checkout repository
        uses: actions/checkout@v4

      - name: Setup Python
        uses: actions/setup-python@v5
        with:
          python-version: "3.11"

      - name: Consume Telegram callbacks and apply approved actions
        env:
          TG_BOT_TOKEN: ${{ secrets.TG_BOT_TOKEN }}
          TG_CHAT_ID: ${{ secrets.TG_CHAT_ID }}
          META_ACCESS_TOKEN: ${{ secrets.META_ACCESS_TOKEN }}
          META_TOKEN_BM1: ${{ secrets.META_TOKEN_BM1 }}
          META_TOKEN_BM2: ${{ secrets.META_TOKEN_BM2 }}
          META_ACCOUNT_TOKEN_MAP: ${{ secrets.META_ACCOUNT_TOKEN_MAP }}
          WHITELIST_CAMPAIGNS: ${{ vars.WHITELIST_CAMPAIGNS }}
          GRAPH_API_VERSION: "v27.0"
          ALLOW_WRITE: ${{ github.event.inputs.allow_write || '0' }}
        run: python apply_approval.py

      - name: Persist approval state files
        run: |
          git config user.name "github-actions[bot]"
          git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
          git add -A
          if ! git diff --staged --quiet; then
            git commit -m "chore(guard): apply telegram approvals [skip ci]"
            git pull --rebase --autostash origin HEAD
            git push
          fi
