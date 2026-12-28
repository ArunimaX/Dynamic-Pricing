# UC4 Phase 4-V — One-Time Unseen Evaluation Runbook

Offline runbook for `scripts/evaluate_unseen_once.py`. All 9 frozen Phase 4-V0 files remain untouched and are verified via the pinned independent guard (`verify_uc4_freeze.py`) before model imports and again before scoring.

## Commands (PowerShell)

1. **Train-only preparation (no holdout access):**
   ```powershell
   python -m scripts.evaluate_unseen_once prepare `
     --guard-script "<guard>\verify_uc4_freeze.py" `
     --train-parquet "<train.parquet>" `
     --out-dir "<sealed_dir>" `
     --split 90 --cal-split 83
   ```
2. **Schema & key validation only (no metrics computed):**
   ```powershell
   python -m scripts.evaluate_unseen_once validate-schema `
     --guard-script "<guard>\verify_uc4_freeze.py" `
     --eval-parquet "<eval.parquet>" `
     --out "<schema_report.json>"
   ```
3. **Authorized one-time score (score-only, atomic claim lock):**
   ```powershell
   python -m scripts.evaluate_unseen_once score `
     --guard-script "<guard>\verify_uc4_freeze.py" `
     --pred-dir "<sealed_dir>" `
     --expected-manifest-sha256 "<manifest_sha256>" `
     --eval-parquet "<eval.parquet>" `
     --claim-file "<claim_dir>\frn-eval.claim.json" `
     --authorization-phrase "Authorize Phase 4-V one-time scoring" `
     --out "<result.json>"
   ```
4. **Render markdown report from saved JSON:**
   ```powershell
   python -m scripts.evaluate_unseen_once render `
     --result-json "<result.json>" `
     --out "<report.md>"
   ```

## Governance Rules
- `prepare` never accepts a holdout path.
- `score` never trains or predicts and fails closed if the atomic claim file already exists.
- No operational PostgreSQL writes, outbox events, or production model activation.
- Never tune, refit, or change thresholds after observing evaluation results.
