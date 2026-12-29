# Google Maps Results Scraper

Give it a list of searches like "plumbers in Austin TX" and it collects the Google Maps listings into a CSV: name, category, rating, review count, address, phone, website, hours, price level, plus code, coordinates, place ID and the Maps link.

## 1. Setup (one time)

You need Python 3.10 or newer (`python3 --version`). If it's missing, install it from python.org or with `brew install python`.

Open Terminal, go into this folder, and run:

```bash
cd /path/to/gmaps-scraper
chmod +x setup.sh run.sh gui.sh
./setup.sh
```

This creates a `.venv` folder, installs the packages in `requirements.txt` (Playwright and PyYAML), and downloads the Chromium browser Playwright uses.

## Desktop app (GUI) on your Mac

The scraper also has a desktop app with the same neutral frosted-glass look as the Form Submitter app.

**Open it:** double-click **Google Maps Scraper.app** in this folder (keep it inside the `gmaps-scraper` folder). You can also double-click **Open Google Maps Scraper.command**, or run `./gui.sh` in Terminal.

- The first launch runs `./setup.sh` automatically in a Terminal window if the app hasn't been set up yet. Wait for it to finish; the app then opens.
- `setup.sh` also installs `pywebview`, which gives the app a native macOS window. If that can't be installed, the app opens in a Chrome/Edge app window, or in your default browser.
- If macOS says the app "can't be opened because it is from an unidentified developer" or that it was downloaded from the internet, right-click **Google Maps Scraper.app** and choose **Open**, then **Open** again. If macOS still blocks it, run this in Terminal inside this folder:
  ```bash
  xattr -dr com.apple.quarantine .
  chmod +x setup.sh run.sh gui.sh "Open Google Maps Scraper.command" "Google Maps Scraper.app/Contents/MacOS/GmapsScraper"
  ```
  If the `.command` file won't open, run `chmod +x "Open Google Maps Scraper.command"`.

**What the app does**

- **Search queries:** edit the searches directly (one per line). The counter shows how many there are. **Save to file** writes them to `queries.txt`, **Reload file** loads it again, and **Choose…** (or dropping a .txt file on the window) loads another list. If `config.yaml` has searches under `queries:`, they are shown too; saving moves the whole list into the queries file so the list you see is exactly what runs.
- **Scrape settings:** max results per search, concurrency, delays between actions and between searches, show browser window (headed), "Open listing page for missing details" (off by default; full details are read from the search page automatically), remove duplicates, skip sponsored ads, output CSV path and file mode, language/region, proxies (list and/or proxy file), and advanced options (retries, captcha wait, timeout, stop on captcha, skip images). **Save settings** writes them to `config.yaml` and keeps its comments. **Start scraping** also saves the current settings and searches.
- **Start / Stop:** Start runs the normal scraper in the background. **Stop** ends it cleanly; every row already found stays in the CSV. **Resume** skips searches that finished in an earlier run.
- **Progress and results:** status pill, current search, rows scraped, searches done, elapsed time, progress bar, a status for each search, and a live results table (business name and address, category, rating and review count, phone, website). Use the filter box to narrow the table. Before a run, the table shows the latest CSV in the output folder.
- **Open buttons:** open the current/latest output CSV, the output folder, the project folder, or the scraper log. **Activity log** shows the scraper's messages.

The command line (`./run.sh`, launchd) keeps working exactly as before and uses the same `queries.txt` and `config.yaml`.

## Desktop app (GUI) on Windows

You need Python 3.10 or newer with "Add Python to PATH" checked during installation.

1. Double-click **setup.bat** once. It creates `.venv`, installs the packages and downloads the Chromium browser Playwright uses.
2. Double-click **Open Google Maps Scraper.bat** to open the app. If setup hasn't been run yet, it runs `setup.bat` first.

The app opens in a native window when `pywebview` is installed (setup tries to install it), otherwise in a Chrome/Edge app window or your default browser. The command line works too: `.venv\Scripts\python.exe gmaps_scraper.py`.

## US State & City generator

In the **Search queries** card, open **US State & City generator** to build a search list for a keyword across cities.

1. Type a **keyword**, e.g. `Plumber`. You can enter several keywords separated by commas, e.g. `Plumber, Drain cleaning`; each keyword is run through every city.
2. Click the states you want (hover a state to see how many cities it has), or click **Select all states** for all 50 states + DC. **Clear** unselects everything.
3. Set the **minimum population** (default 5,000) with the preset chips (5k+, 10k+, 25k+, 50k+, 100k+) or by typing a number of 5,000 or more.
4. Choose the **sort order**: **Largest cities first** (default, so the biggest metros run first) or **A–Z by city name**.
5. Check the live preview, e.g. `1 keyword × 7,114 cities across 51 states = 7,114 searches`, with example searches like `Plumber in Houston, TX`.
6. Click **Replace searches** or **Append to searches**. The list is written to the queries file (`queries.txt` by default).

The city list is bundled in `data/us_cities_5k.json`, so it works offline. It comes from the U.S. Census Bureau: ACS 2020-2024 5-year population estimates joined to the 2024 Census Gazetteer. It includes incorporated places and census designated places in the 50 states + DC, plus New England towns (CT, MA, ME, NH, RI, VT). There are 7,114 cities with more than 5,000 people. Names are cleaned so searches read naturally (`Plumber in Austin, TX`).

**Big runs:** with 100 or more searches, the app recommends turning on **Resume**. If a long run is stopped, start it again with Resume on and it skips the searches that already finished. The Progress panel only lists the running, recently finished and next searches (for example "Showing 13 of 7,114 searches"), so thousands of searches don't slow the window down; the counters cover every search.

## 2. Choose what to scrape

**queries.txt**: one search per line. Lines starting with `#` are ignored.

```
roofers in Dallas TX
hvac companies in Denver CO
```

**config.yaml**: the settings. The searches in its `queries:` list are combined with `queries.txt` (duplicates are removed).

| Setting | What it does |
|---|---|
| `max_results` | How many listings to collect per search (default 20). Google usually stops showing results around 120. |
| `fields` | Which columns go in the CSV and in what order. Delete any you don't need. |
| `output` | Where the CSV goes. `{timestamp}` becomes the run time, so each run gets its own file. |
| `output_mode` | `new` = a fresh file each run, `append` = add to the same file. |
| `dedupe` | `true` = skip places already in the CSV. |
| `details` | `false` (default, fast) = full details (website, phone, full address, weekly hours, plus code) are read automatically from the search page's own background data, with no listing pages opened. `true` = also open a listing page, but only for places still missing details (slower fallback). Places already in the CSV are skipped before any listing page is opened. |
| `block_map_tiles` | `true` = also skip map tiles and tracking pings, which the result list doesn't need (fewer requests). |
| `detail_concurrency` | Listing pages opened at the same time when `details: true` (default 3). |
| `skip_sponsored` | `true` = leave out ads marked "Sponsored". |
| `delay_min` / `delay_max` | Random pause in seconds between actions. |
| `query_delay_min` / `query_delay_max` | Random pause in seconds between searches. Longer delays are gentler. |
| `concurrency` | Searches at the same time. Keep it at 1. |
| `hl` / `gl` | Language and region, e.g. `en` / `us`, or `es` / `pe`. |
| `proxies` | Optional proxy list, e.g. `http://user:pass@host:port`. They rotate per search/retry. Or set `proxy_file: proxies.txt` with one proxy per line. |
| `retries`, `captcha_backoff`, `stop_on_captcha` | What happens after an error or a Google captcha/block page. |
| `headless` | `true` = no browser window. |

Most settings can also be overridden on the command line, e.g. `./run.sh -q "roofers in Dallas TX" -n 40 --no-details`. See `./run.sh --help`.

## 3. Run it

In the foreground (you see progress):

```bash
./run.sh
```

In the background (keeps running after you close the Terminal window):

```bash
nohup ./run.sh > /dev/null 2>&1 &
tail -f logs/scraper.log      # watch progress; Ctrl+C stops watching, not the scraper
```

To stop a background run: `pkill -f gmaps_scraper.py`. Anything already written stays in the CSV.

If a run is interrupted, `./run.sh --resume` continues with the searches that weren't finished.

### Scheduled runs with launchd (macOS)

1. In this folder run `pwd` to get the full path.
2. Open `com.drvn.gmaps-scraper.plist` and replace every `__PROJECT_DIR__` with that path.
3. Install and start it:

```bash
cp com.drvn.gmaps-scraper.plist ~/Library/LaunchAgents/
launchctl load ~/Library/LaunchAgents/com.drvn.gmaps-scraper.plist
```

By default it runs every day at 2:00 AM (Mac time). Change `Hour`/`Minute` in the plist to change that. To run it once right away: `launchctl start com.drvn.gmaps-scraper`. To turn the schedule off: `launchctl unload ~/Library/LaunchAgents/com.drvn.gmaps-scraper.plist`.

The Mac must be on and awake at the scheduled time.

## 4. Where results go

- CSVs: `output/gmaps_YYYYmmdd_HHMMSS.csv` (open in Excel or Numbers).
- Logs: `logs/scraper.log` plus one `logs/run_*.log` per run started with `run.sh`. launchd output goes to `logs/launchd.out.log` / `logs/launchd.err.log`.
- At the end of a run the scraper prints `OUTPUT_CSV=...` with the file it wrote.

## Known limitations

- Scraping Google Maps is against Google's Terms of Service. Heavy or fast runs can get your IP shown a captcha or temporarily blocked. Keep delays reasonable and don't run many searches at once.
- Google usually returns at most about 120 results per search, and fewer for narrow searches. For more leads, split by neighborhood or suburb (e.g. "plumbers in Round Rock TX").
- Some listings have no phone, website, hours or rating, so those cells will be empty. `price_level` is often blank because most businesses don't show one.
- Website links often include Google tracking parameters (`?utm_source=...`). They still work.
- Google changes the Maps page layout from time to time, which can break fields until the script is updated.
- Not every business is on Maps, and results depend on the location Google associates with your IP (or proxy).
