# loksangharsh-news-automation

Automates fetching a single news item every two hours and publishes it to Sanity.

## Project layout


- `src/` – main package with `auto_news.py` and `api.py`.
- `auto_news.py` – top-level runner that imports `src` package and starts the scheduler.
- `run_api.py` – launches the FastAPI control API (development).
- `requirements.txt` – Python dependencies.
- `.env` – (not checked in) environment variables.

## Quick start (Windows cmd)

Create and activate a virtual environment:

```cmd
python -m venv venv
venv\Scripts\activate
```

Install dependencies:

```cmd
pip install -r requirements.txt
```

Populate a `.env` file with these variables (example):

```
NEWSDATA_API_KEY=your_newsdata_key
OPENAI_API_KEY=your_openai_api_key
SANITY_PROJECT_ID=your_sanity_project
SANITY_DATASET=your_dataset
SANITY_TOKEN=your_sanity_token
SANITY_AUTHOR_REF=author_doc_id
SANITY_CATEGORY_REF=category_doc_id
```

## Optional / Security

To protect the control API, set an admin API key in your environment:

```
ADMIN_API_KEY=some-secret-token
```

Then include `X-API-Key: some-secret-token` header or `Authorization: Bearer some-secret-token` when calling protected endpoints.

## CLI `--once`

You can run a single iteration for testing without starting the scheduler:

```cmd
python auto_news.py --once
```

## Running

Run the scheduler (default behaviour, posts every 2 hours):

```cmd
python auto_news.py
```

Run the control API (start in separate terminal):

```cmd
python run_api.py
```

Then open `http://localhost:8000/docs` for automatic API docs. Useful endpoints:

- `POST /run_once` — queues a single check/post action.
- `POST /start` — start scheduler in background (experimental).
- `GET /status` — check scheduler status.

## Notes

- For testing, use `POST /run_once` to avoid waiting 2 hours.
- Stopping the background scheduler via API is not implemented; restart the process to stop it.
- The Sanity and OpenAI APIs require valid credentials in `.env`.

## GitHub Actions (Scheduled runs)

This repository includes a GitHub Actions workflow that runs a single publish cycle every 2 hours using a cron schedule. The workflow file is `.github/workflows/schedule.yml` and runs `python auto_news.py --once`.

Required repository secrets (set these in GitHub Settings → Secrets):

- `NEWSDATA_API_KEY`
- `OPENAI_API_KEY`
- `SANITY_PROJECT_ID`
- `SANITY_DATASET`
- `SANITY_TOKEN`
- `SANITY_AUTHOR_REF` (optional but recommended)
- `SANITY_CATEGORY_REF` (optional)
- 

You can also trigger the workflow manually from the Actions tab using "Run workflow".

Note: The workflow uses Python 3.10. Ensure compatibility with your environment and pin package versions in `requirements.txt` if needed.

# loksangharsh-news-automation

loksangharsh news automation
