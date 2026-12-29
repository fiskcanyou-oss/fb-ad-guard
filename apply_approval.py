name: FB Ad Guard Apply Approval

on:
  workflow_dispatch:
    inputs:
      allow_write_override:
        description: "临时覆盖写库开关（留空读 Secrets/Variables，1 开，0 关）"
        required: false
        default: ""
        type: string

permissions:
  contents: write
  metadata: read

concurrency:
  group: fb-ad-guard-apply-approval
  cancel-in-progress: false

jobs:
  apply-approval:
    runs-on: ubuntu-latest
    env:
      ALLOW_WRITE: ${{ secrets.ALLOW_WRITE || vars.ALLOW_WRITE || '0' }}
      GRAPH_API_VERSION: ${{ vars.GRAPH_API_VERSION || 'v27.0' }}
      TG_BOT_TOKEN: ${{ secrets.TG_BOT_TOKEN }}
      TG_CHAT_ID: ${{ secrets.TG_CHAT_ID }}
      META_ACCESS_TOKEN: ${{ secrets.META_ACCESS_TOKEN }}
      META_TOKEN_BM1: ${{ secrets.META_TOKEN_BM1 }}
      META_TOKEN_BM2: ${{ secrets.META_TOKEN_BM2 }}
      META_ACCOUNT_TOKEN_MAP: ${{ secrets.META_ACCOUNT_TOKEN_MAP }}
      META_AD_ACCOUNTS: ${{ secrets.META_AD_ACCOUNTS }}
      FB_AD_ACCOUNT_ID: ${{ secrets.FB_AD_ACCOUNT_ID }}

    steps:
      - name: Checkout repository
        uses: actions/checkout@v4
        with:
          ref: main

      - name: Setup Python
        uses: actions/setup-python@v5
        with:
          python-version: "3.11"

      - name: Consume Telegram callbacks and apply approved actions
        env:
          ALLOW_WRITE: ${{ inputs.allow_write_override != '' && inputs.allow_write_override || env.ALLOW_WRITE }}
        run: |
          echo "Effective ALLOW_WRITE=${ALLOW_WRITE}"
          python apply_approval.py

      - name: Persist approval state files
        run: |
          git config user.name "github-actions[bot]"
          git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
          git add pending_approvals.json tg_update_offset.json || true
          if ! git diff --staged --quiet; then
            git commit -m "chore(guard): apply telegram approvals [skip ci]"
            git pull --rebase origin main
            git push origin main
          else
            echo "No approval state changes to commit."
          fi
