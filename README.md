# Pulse Monitor

Reddit monitoring tool for tracking conversations about feature flags, experimentation platforms, and competitors. Built for Amplitude's Sr. PMM.

## What it does

Pulse Monitor scans configured subreddits for posts and comments matching your keywords (e.g., "feature flag", "LaunchDarkly", "A/B test"), deduplicates results using a local SQLite database, and sends an HTML email digest via SendGrid.

## Setup

1. **Clone the repo** and install dependencies:

   ```bash
   pip install -r requirements.txt
   ```

2. **Configure keywords and subreddits** by copying the example config:

   ```bash
   cp config_example.json config.json
   ```

   Edit `config.json` to customize keywords, subreddits, and optional email recipients.

3. **Set environment variables** for email delivery:

   ```bash
   export SENDGRID_API_KEY="your-sendgrid-api-key"
   export SENDGRID_FROM_EMAIL="alerts@yourdomain.com"
   export ALERT_RECIPIENTS="you@example.com,teammate@example.com"
   ```

## CLI usage

```bash
# Run the full monitor (fetch + match + email digest)
python monitor.py run

# Quick test — scans one subreddit, prints matches, no email
python monitor.py test

# Manage keywords
python monitor.py keywords list
python monitor.py keywords add "some keyword"
python monitor.py keywords remove "some keyword"

# Manage subreddits
python monitor.py subreddits list
python monitor.py subreddits add "somesub"
python monitor.py subreddits remove "somesub"
```

## GitHub Actions deployment

The included workflow (`.github/workflows/monitor.yml`) runs every 2 days at 9 AM UTC. It can also be triggered manually from the Actions tab.

**Required repository secrets:**

| Secret | Description |
|---|---|
| `SENDGRID_API_KEY` | Your SendGrid API key |
| `SENDGRID_FROM_EMAIL` | Verified sender email address |
| `ALERT_RECIPIENTS` | Comma-separated list of recipient emails |

The `seen.db` database is cached between runs so items are not reported more than once. Entries older than 30 days are automatically cleaned up.
