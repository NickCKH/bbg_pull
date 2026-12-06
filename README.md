# bbg_pull

Pull daily or intraday history for a list of Bloomberg tickers into a local parquet cache. Each run
fetches only what is missing.

* **Daily** history (BDH, any field, default `PX_LAST`) or **intraday bars** (BDIB, e.g. `30min`, close of
  each `TRADE`, `BID` or `ASK` bar).
* **One parquet file per ticker and frequency.**
  * The first run pulls the full range.
  * Later runs pull from the last saved point onwards. That point is re-pulled because it may have been
    saved mid-day or mid-bar.
  * With `backfill=True`, a run also pulls any history earlier than the file's first saved date.
* **Daily tickers that share a date range are pulled in one request.** If a request fails, it is retried
  ticker by ticker, so one bad ticker doesn't block the rest.
* **Files are written atomically** (temp file, then rename), so a crash can't corrupt the cache.
* **Works with old and new xbbg:** both the wide pandas output of older versions and the long output of
  xbbg ≥ 1.x.

## Requirements

* A Bloomberg terminal (or B-PIPE) on the same machine, with `blpapi`. Install it from Bloomberg's package index:
  ```
  pip install --index-url=https://blpapi.bloomberg.com/repository/releases/python/simple/ blpapi
  ```
* Python 3.10+ and `pip install -r requirements.txt` (pandas, pyarrow, xbbg)

No market data is included in this repo, and none should be committed: Bloomberg's terms don't allow
redistributing it. `.gitignore` keeps the cache folder and CSV files out.

## Usage

```python
from bbg_pull import pull_bloomberg

# Daily closes, cached in ./bbg_data/
df = pull_bloomberg(["USDKRW Curncy", "USOSFR10 Curncy"], start_date="2022-01-01")

# 30-minute bars (Bloomberg keeps only ~6 months of intraday history)
bars = pull_bloomberg(["USDKRW Curncy"], start_date="2026-06-01", frequency="30min")

# Friendlier file names, another field
df = pull_bloomberg(["USOSFR2 Curncy"], "2022-01-01", names={"USOSFR2 Curncy": "USD OR 2Y"},
                    field="PX_OPEN")
```

The result is one float column per ticker, in the order requested. Daily data is indexed by date;
intraday data by bar start time in UTC. A ticker with no data comes back as an all-NaN column with a
warning.

### Refreshing a ticker list

`refresh_from_csv()` brings every ticker in a CSV up to date, both daily and 30min. Tickers new to the
list get their full history: 5 years daily and 6 months of 30min bars by default. Tickers already
saved only get the new dates appended. Run the script directly to do this with `tickers.csv` next to
it:

```
python bbg_pull.py
```

The CSV needs a `Ticker` column. An optional `Shortname` column names the parquet files:

```
Ticker,Shortname
USDKRW Curncy,USDKRW
USOSFR10 Curncy,USD OR 10Y
```

Files are written to `bbg_data/` as `<Shortname or ticker>_daily.parquet` and `..._30min.parquet`.
Spaces and characters Windows doesn't allow in file names become `_`.

## Licence

MIT, see `LICENSE`.
