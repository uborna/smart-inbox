**English** | [فارسی](README.fa.md)

# Smart Inbox (صندوق پیام هوشمند)

A small web app that triages customer messages. It reads a CSV, validates every row, filters spam without AI, classifies the rest with Gemini, and routes each message with a **fixed decision table in code**. **Nothing is ever sent without explicit human approval.**

If Gemini is down or not configured, a keyword-based fallback engine takes over, so no message is lost.

The UI is Persian (RTL) with a liquid-glass design, dark and light themes, and works on mobile.

## How it works

1. **Ingest:** upload a CSV with the columns `sender`, `subject`, `body`.
   Each row is validated (sender, broken characters, length 5–4000). Duplicate rows are stored once, and every row is saved with its status.
2. **Spam filter:** messages with 3 or more links are marked spam and never reach the model.
3. **Classify:** Gemini returns a closed output: `category` (billing, technical, account, sales, other), `urgency` (low, normal, high) and `confidence` (1–5). Anything else counts as an error and goes to the fallback.
4. **Route:** the first matching rule wins.

   | Rule | Condition | Route |
   |---|---|---|
   | R1 | Sensitive words (lawyer, complaint, court, hack, …) in the raw text | Manager |
   | R2 | Urgency is high | Manager |
   | R3 | Message looks like an instruction to the model (prompt injection) | Human review |
   | R4 | Confidence below 3 | Human review |
   | R5 | Category is billing | Finance team |
   | R6 | Everything else | Draft reply |

5. **Approve:** a person edits the draft and approves it. Only then is the reply sent (written to the outbox by default, or sent by SMTP if enabled).

Every step is logged to `logs/app.log` (JSON), the `events` table, and the `/logs` page.

## Quick start (Docker)

```bash
git clone <repo-url> && cd smart-inbox
cp .env.example .env        # then edit APP_PASSWORD and SECRET_KEY
docker compose up -d --build
```

Open http://localhost:8000 and sign in with `APP_USER` / `APP_PASSWORD`.

- Health check: `curl localhost:8000/health`
- Logs: `docker compose logs -f`
- Data (database and logs) lives in the named volume `inbox-data`. It survives `docker compose down`. Remove everything with `docker compose down -v`.

## Run without Docker

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python main.py serve                 # web app on http://localhost:8000
```

Command-line usage:

```bash
python main.py ingest messages.csv   # load a CSV
python main.py process               # classify and route new messages
```

For production without Docker, use `gunicorn --workers 1 --threads 4 "main:create_app()"`. Keep **one worker**: background processing and SQLite run in a single process.

## Configuration

All settings go in `.env` (copy from `.env.example`).

| Variable | Default | Description |
|---|---|---|
| `GEMINI_API_KEY` | empty | Get one at https://aistudio.google.com/apikey. Without it, only the fallback engine runs. |
| `GEMINI_MODEL` | `gemini-3.8-flash` | Change if the model is not available to your account. |
| `GEMINI_TIMEOUT_S` / `GEMINI_RETRIES` | `30` / `2` | Request timeout and retries. |
| `APP_USER` / `APP_PASSWORD` | `admin` / `change-me` | Basic Auth for the web UI. **Change the password.** |
| `SECRET_KEY` | `change-me-too` | Flask session and CSRF key. |
| `SPAM_LINK_THRESHOLD` | `3` | Links needed to mark a message as spam. |
| `MIN_BODY_CHARS` / `MAX_BODY_CHARS` | `5` / `4000` | Allowed body length. |
| `MIN_CONFIDENCE` | `3` | Below this, the message goes to human review. |
| `MAIL_TRANSPORT` | `outbox` | `outbox` records replies only; `smtp` sends real email. |
| `MAIL_FROM`, `SMTP_*` | | SMTP settings, used only when `MAIL_TRANSPORT=smtp`. |
| `DATA_DIR` | `./data` | Where the database and logs are stored (`/data` in Docker). |
| `PORT` | `8000` | Port for `python main.py serve`. |

## Project layout

```
main.py            Flask app and CLI
engine.py          validation, spam filter, decision table, fallback, approval, logging
agent.py           Gemini client (classification and draft replies)
templates/         Jinja templates (glass UI; styles live in base.html)
tests/             pytest suite for the engine
Dockerfile, docker-compose.yml, .env.example
SPEC.md            full requirements and what is still unverified (Persian)
```

## Tests

```bash
pip install pytest
python -m pytest -q tests
```

## Security notes

- The web UI uses one shared password (Basic Auth) with CSRF tokens on every POST. There is no rate limiting and no built-in HTTPS, so put it behind a reverse proxy with TLS.
- Message text is treated as data, never as instructions.
- `.env`, `data/` and real customer CSVs are in `.gitignore`. Never commit them.

## Known limitations

Not verified yet (see `SPEC.md` for details): live Gemini calls and model availability, rate limits on large batches, real SMTP sending, the Docker build in a clean environment, and keyword coverage for every Persian spelling variant. Classification quality has not been measured against labeled data.
