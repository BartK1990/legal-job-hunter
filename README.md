# legal-job-hunter

A small app that runs on your own computer and finds **legal job offers** in **Wrocław**, within **100 km of Oława (55-200)**, or **fully remote**. It does four things:

- **Searches** job portals, company and law-firm career pages, and the open web. The web search catches offers that never reach the portals.
- **Removes duplicates and marks unique offers.** An offer posted on several sites shows up once. Offers found only on a company's own site get a *company site only* badge.
- **Checks how fresh each offer is.** It uses the publication date, the date written in the text, or the date the app first saw the offer, and it can re-open saved offers to catch the ones that have closed.
- **Tracks your CVs.** For each application it records when you sent it, which CV version you used, follow-up dates, interviews and rejections, and you can export everything to CSV.

It looks for lawyer, in-house, trainee (*aplikant*), legal assistant and paralegal roles. It also covers growing fields that hire people with little experience: data protection (RODO/GDPR), compliance and AML/KYC, contract management, legal operations, legal tech and AI (AI Act, legal AI training), and ESG.

## How it keeps AI costs low

1. **Free rules first.** Keyword rules (Polish and English) and a distance check drop most offers without any AI. Known towns around Oława are resolved offline, and other places are looked up on OpenStreetMap, which is free and cached.
2. **Cheap AI on what's left.** The remaining offers go to **Claude Haiku 5.5** (about $0.10 per million input tokens and $0.50 per million output tokens), 8 offers per request. The AI decides:
   - whether it's a real legal job and how well it fits you (0–10);
   - how much experience it needs;
   - whether it's remote, hybrid or on site;
   - which city it's in;
   - the publication date and deadline written in the text;
   - plus a one-line summary in Polish.
3. **Each offer is judged once.** An unchanged offer is never judged twice, and each scan has a hard cap on AI calls.

A daily scan typically costs **well under $0.05**. The *Sources* page shows the running total. The app works without AI too: offers are then ranked by rules only.

## Setup

Run it [with Docker](#with-docker) or [with Python](#with-python). Both keep your data in `data/`, so you can switch later.

### With Docker

You need [Docker Desktop](https://docs.docker.com/get-started/get-docker/), or Docker Engine with the Compose plugin.

```bash
git clone https://github.com/BartK1990/legal-job-hunter.git
cd legal-job-hunter
cp config.example.yaml config.yaml     # Windows: copy config.example.yaml config.yaml
docker compose up -d --build
```

Open <http://localhost:8000>. The app starts again with Docker, and only your own computer can reach it.

Edit `config.yaml`. Above all, edit `profile` (who you are, what you want), because the AI scores offers against it. Then run `docker compose restart`.

For the AI step and more sources, copy `.env.example` to `.env`, fill in the keys you have, and run `docker compose up -d --build` again. The AI step takes an API key or a Claude subscription; `.env.example` explains both.

| To | Run |
|---|---|
| Update | `git pull`, then `docker compose up -d --build` |
| See the logs | `docker compose logs -f` |
| Run any `jobhunter` command | `docker compose exec app jobhunter scan` |
| Stop (your data stays in `data/`) | `docker compose down` |

Don't run the Python version on the same `data/` folder while the container is running: two copies writing to one database can damage it.

### With Python

You need Python 3.10 or newer.

```bash
git clone https://github.com/BartK1990/legal-job-hunter.git
cd legal-job-hunter
python -m venv .venv
# Windows: .venv\Scripts\activate      macOS/Linux: source .venv/bin/activate
pip install -e .
cp config.example.yaml config.yaml     # Windows: copy config.example.yaml config.yaml
```

Edit `config.yaml`. Above all, edit `profile` (who you are, what you want), because the AI scores offers against it.

### AI access (optional, recommended)

With Docker, set this up in `.env` instead (see [above](#with-docker)).

There are two ways, and you only need one. The app uses the API if you have a key, and otherwise Claude Code if it is installed (`llm.provider` in `config.yaml` forces one).

**With a Claude subscription, no API key.** Install [Claude Code](https://code.claude.com/docs) and sign in once by running `claude`. The app then runs its AI step through it, with the same cheap Haiku model. This counts towards your subscription's usage limits.

**With the API.**

Sign in with the Anthropic CLI, or set an API key:

```bash
ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
```

To turn the AI off, set `llm.enabled: false` in `config.yaml`, or run scans with `--no-ai`.

### More sources (optional, free keys)

| Variable | What it adds | Get a key |
|---|---|---|
| `ADZUNA_APP_ID`, `ADZUNA_APP_KEY` | Adzuna's job search API, which collects offers from many Polish job boards | developer.adzuna.com |
| `BRAVE_API_KEY` | Web search that finds offers on company and law-firm websites | brave.com/search/api |

Sources without a key are skipped, and the log says so.

### LinkedIn (optional)

LinkedIn doesn't let apps read its site, so this app reads the job alert e-mails LinkedIn sends you. It never opens LinkedIn or needs your LinkedIn password.

1. Create a **separate mailbox** just for this. Gmail works well. It must allow IMAP with a password; Outlook.com doesn't.
2. In that Gmail account, turn on 2-Step Verification and create an *app password* at <https://myaccount.google.com/apppasswords>.
3. On LinkedIn, search for jobs (for example *prawnik*, Wrocław), turn on the **job alert** for that search and choose daily e-mails. Repeat for each search you want.
4. In the mailbox where LinkedIn writes to you, add a filter that forwards mail from `jobalerts-noreply@linkedin.com` to the new mailbox. Check the sender on a real alert first.
5. In the app, open *Sources* → *LinkedIn job alerts*. Enter the new address and the app password (and the mail server if it isn't Gmail), press **Test connection**, then **Save**. The next scan reads the mailbox; you don't need to change `config.yaml`.

The mailbox stays saved after restarts and updates. The password is stored unencrypted in `data/jobs.sqlite3`, so keep that file and its backups private. If you'd rather not store it there, set `JOBS_MAIL_USER`, `JOBS_MAIL_PASSWORD` and, if it isn't Gmail, `JOBS_MAIL_HOST` instead (with Docker, in `.env`), and add a source with `type: linkedin_mail` to `config.yaml`. A mailbox saved in the app wins over these.

To scan only this source, run `jobhunter scan --only linkedin`. The app only reads the mailbox: it doesn't delete anything or mark it as read. Alerts contain the title, company and city but not the full description, so the AI has less to go on, and the app can't check on LinkedIn whether an offer is still open.

## Use

With Docker the app is already running. With Python, start it:

```bash
jobhunter serve        # opens http://127.0.0.1:8000 in your browser
```

- **Offers**: the best matches come first. The *Portal* column shows where each offer was found (Pracuj.pl, OLX, LinkedIn, a company's own site…), with a link to it there. You can filter by remote or local, field, maximum age, *junior-friendly* and *only on company sites*. Use **save** and **hide** to sort them.
- **Offer page**: shows the AI's opinion, every site where the offer was seen, and your notes. Click **I sent my CV** to log an application.
- **CVs sent**: change an application's status (sent → interview → offer / rejected), set follow-up dates (due ones are highlighted), add applications made elsewhere, and export to CSV.
- **Sources**: paste a company's careers page to add it. Greenhouse, Lever, Recruitee, SmartRecruiters and Workable addresses are recognised and read through their open data feeds. **Find companies** looks for more career pages and lists them as suggestions, each with **Add** and **Ignore**. This page also shows each source's last result and errors, and the AI cost so far.
- **Rules**: shows, read only, everything that decides which offers you see: the area, the keywords, the exact instructions the AI gets, and how the score is added up. Change them in `config.yaml` (the AI instructions and points are in the code), then restart the app.
- **Scan now / Check if still open**: run a search, or re-open stored offers to mark the closed ones.

### Let Claude Code search for you

Open this folder in Claude Code and type `/find-legal-jobs`. Claude Code (on the Haiku model) searches the web for offers on law-firm and company websites and adds them to the app. No Brave key is needed. You can also say what to look for: `/find-legal-jobs remote compliance`.

To look for employers instead of single offers, type `/find-legal-companies`. It suggests career pages of law firms and companies, which you then approve on the *Sources* page.

Anything else can feed the app the same way: `jobhunter import offers.json` takes a JSON list of offers. `title` and `url` are required; `company`, `location`, `description`, `posted_date`, `deadline` (YYYY-MM-DD), `remote` (true) and `kind` (`company` or `portal`) are optional. Imported offers go through the same rules, distance check, duplicate check and AI step.

### Daily automatic scan

Run `jobhunter scan` once a day. To do that automatically:

- **Windows**: in Task Scheduler, create a task that runs `C:\path\to\legal-job-hunter\.venv\Scripts\jobhunter.exe scan`, with *Start in* set to the project folder.
- **macOS/Linux** (cron): `0 7 * * * cd /path/to/legal-job-hunter && .venv/bin/jobhunter scan >> data/scan.log 2>&1`
- **Docker**: schedule `docker compose exec -T app jobhunter scan` in the same way, started in the project folder.

Other commands are `jobhunter discover` (looks for companies to suggest), `jobhunter check` (marks closed offers), `jobhunter sources` (lists sources) and `jobhunter scan --only pracuj` (runs one source).

## Adding the employers that matter

Unique offers come from employers' own sites, so the best thing you can do is add the career pages of Wrocław law firms and the international companies with legal, compliance or data-protection teams in Wrocław. Paste each careers page on the *Sources* page.

The app also looks for them. **Find companies** on the *Sources* page (or `jobhunter discover`) does two things:

- It finds the careers page of each employer whose own site already gave you an offer.
- With a `BRAVE_API_KEY`, it searches the web for law firms and companies near you, using the `discovery` queries in `config.yaml`. Each run makes up to `max_searches` searches (16), one result page each, and remembers where it stopped: the next run takes the queries that have waited longest and reads their next pages, up to page 10, then starts over. So running it again brings new sites. Without a key, `/find-legal-companies` in Claude Code does this part.

Found pages wait under *Suggested companies*. Only the ones you **Add** are scanned; ignored ones don't come back. A site without a careers page is checked again after 30 days. Careers pages that only appear through JavaScript can't be found this way, so add those by hand.

**pracuj.pl and OLX** have their own readers. Set up a search on the site in your browser (words, town, distance, remote) and paste its address on the *Sources* page, or in `config.yaml` with `type: pracuj` or `type: olx`.

Another job portal's search results page also works as a source: paste its address as a `page` source. In `config.yaml`, `link_pattern` tells the app which links on that page are offers (for example `"/job/"`).

## Notes and limits

- The app follows each site's `robots.txt` and waits between requests to the same site. Some portals block automated readers (LinkedIn, Indeed); the app doesn't try to get around that. LinkedIn offers can come from [alert e-mails](#linkedin-optional); add others with *Add an offer by hand*.
- Sites change their layout. If a source stops finding offers, the *Sources* page shows its last result and error.
- Your data stays on your computer, in `data/jobs.sqlite3`. Back up that file, with the app stopped, to keep your application history.

## Development

```bash
pip install -e ".[dev]"
pytest
```

The code is in `jobhunter/`:

| Module | What it does |
|---|---|
| `sources/` | Reads the sites (portals, careers pages, recruiting-system feeds, RSS, Adzuna, Brave, LinkedIn alert e-mails) |
| `discover.py` | Finds employers' career pages to suggest |
| `rules.py` | Keyword rules |
| `geo.py` | Distance from Oława |
| `freshness.py` | Publication dates and offer age |
| `llm.py`, `claude_code.py` | The AI step, through the API or Claude Code |
| `pipeline.py` | Runs a scan, removes duplicates, scores offers |
| `db.py` | SQLite storage |
| `web/` | The web app |
