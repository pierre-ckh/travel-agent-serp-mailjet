## AI Travel Agent (YYC → HKG)

- Finds cheapest Calgary → Hong Kong flights between Dec 20–30, 2025 (fewest stops, avoid US).
- Finds cheapest long-stay hotel in Hong Kong for ~3 weeks.
- Optionally emails results via Mailjet.
- Supports scheduled GitHub Actions runs.

### Prerequisites
- Python 3.10+

### Setup
```bash
python -m venv .venv
. .venv/Scripts/activate  # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### Run (dry-run)
```bash
python main.py
```

### Run and send email
```bash
# Required env vars when sending email
$env:ALERT_SENDER_NAME = "AI Travel Agent"

python main.py --send-email
```

### Environment variables
- `TRAVEL_ADULTS` (default 1)

### GitHub Actions (scheduled)
Create `.github/workflows/travel-agent.yml`:

```yaml
name: Travel Agent

on:
  workflow_dispatch:
  schedule:
    - cron: "0 14 * * 1,4"  # 14:00 UTC on Mon/Thu

jobs:
  run:
    runs-on: ubuntu-latest
    permissions:
      contents: read
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: '3.11'
      - run: pip install -r requirements.txt
      - name: Run agent (send email)
        env:
          ALERT_SENDER_NAME: ${{ secrets.ALERT_SENDER_NAME }}
        run: python main.py --send-email
```
