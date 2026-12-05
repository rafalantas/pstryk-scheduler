# Pstryk Scheduler

A lightweight weekend electricity-price scheduler for a Raspberry Pi. It fetches hourly Pstryk prices, chooses the absolute minimum `metrics.pricing.full_price`, and sends **only `On=true`** to one Homebridge Config UI X accessory.

**No SQL, SQLite, or database.** Runtime state is stored in one atomically-written JSON file at `/data/state.json`.

## Behaviour

- Friday at 14:30 (Europe/Warsaw): fetch Saturday's hourly prices.
- Saturday at 14:30 (Europe/Warsaw): fetch Sunday's hourly prices.
- Select the lowest `full_price` across all returned hours. `is_cheap` and `is_expensive` are ignored. Ties choose the earliest hour.
- Account for 23-hour and 25-hour local days at DST transitions.
- At the selected hour, log in to Homebridge UIX to obtain a fresh token, then send `PUT /api/accessories/{uniqueId}` with `{"characteristicType":"On","value":true}`.
- Never send OFF. The plug's own auto-off/inching setting handles switching off.
- Pending plans and retry metadata survive container restarts. Failed commands are retried.
- No secrets are stored in the repository or state file.

## Portainer deployment

1. Create a new Stack from this repository:
   `https://github.com/rafalantas/pstryk-scheduler`
2. Add the environment variables below in Portainer's Stack environment section.
3. Deploy. The container uses host networking so `127.0.0.1:8581` reaches Homebridge on the Raspberry Pi itself.
4. Keep `DRY_RUN=true` for the first start. Inspect logs and confirm that the price plan is selected correctly. Set `DRY_RUN=false` only when you are ready to enable real switching, then redeploy the stack.

### Required environment variables

| Variable | Description |
|---|---|
| `PSTRYK_API_KEY` | Pstryk API key |
| `HOMEBRIDGE_USERNAME` | Homebridge Config UI X username |
| `HOMEBRIDGE_PASSWORD` | Homebridge Config UI X password |
| `HOMEBRIDGE_ACCESSORY_ID` | Accessory `uniqueId` to control |

### Optional environment variables

| Variable | Default | Description |
|---|---|---|
| `TZ` | `Europe/Warsaw` | Container timezone |
| `HOMEBRIDGE_URL` | `http://127.0.0.1:8581` | Homebridge UIX base URL |
| `STATE_PATH` | `/data/state.json` | Persistent JSON state path |
| `LOG_LEVEL` | `INFO` | Python log level |
| `DRY_RUN` | `true` | Log planned action but do not switch the plug |
| `POLL_SECONDS` | `20` | Scheduler polling interval |
| `FETCH_HOUR` | `14` | Price fetch hour in Warsaw time |
| `FETCH_MINUTE` | `30` | Price fetch minute in Warsaw time |
| `RETRY_SECONDS` | `60` | Delay after failed Homebridge command |

### Persistent storage

Compose creates the named volume `pstryk_scheduler_data` mounted at `/data`. The state file is `/data/state.json`. Back up this volume if you want to retain the plan and execution history.

### Logs and safety

In Portainer, open **Containers → pstryk-scheduler → Logs**. Look for:
- `Pstryk prices`: number of hourly frames and selected price/hour.
- `Saved plan`: the stored target.
- `DRY RUN`: the action that would be sent, without controlling the plug.
- `Homebridge confirmed ON command`: successful API response.

The scheduler does not alter Homebridge configuration, does not call Tuya Cloud, and does not issue an OFF command. It uses the Homebridge UIX API only.

## Local development and tests

```bash
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
```

Tests do not call Pstryk or Homebridge and cannot switch a real accessory.
