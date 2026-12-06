import os
import re
from pathlib import Path

import pandas as pd
from xbbg import blp

DEFAULT_DATA_DIR = Path(__file__).resolve().parent / "bbg_data"


def pull_bloomberg(tickers, start_date, end_date=None, frequency="daily", field="PX_LAST",
                   bar_type="TRADE", data_dir=DEFAULT_DATA_DIR, use_cache=True, names=None,
                   backfill=True):
    """Pull daily or intraday (e.g. 30-minute) history for a list of Bloomberg tickers,
    using a local parquet file per ticker as a cache.

    For each ticker:
      * No parquet file yet  -> pull start_date..end_date from Bloomberg and save it.
      * Parquet file exists  -> pull only from the last saved date/bar onwards (the last
        point is re-pulled because it may have been saved mid-day/mid-bar), plus any
        history before the first saved date if start_date is earlier and backfill=True.
        New data is merged into the file.
    A ticker that errors in Bloomberg is reported and skipped; the others still update.

    Args:
        tickers: list of Bloomberg tickers, e.g. ["USDCNH Curncy", "USDKRW Curncy"].
        start_date: first date/time, anything pd.Timestamp accepts ("2021-12-01", datetime, ...).
        end_date: last date/time; defaults to today (daily) or now (intraday). A plain date
            with no time is inclusive: intraday bars run to the end of that day (UTC).
        frequency: "daily" for daily history (BDH), or "30min" for 30-minute bars (BDIB).
            Any "<N>min" works for other bar sizes, e.g. "5min", "60min".
        field: Bloomberg field for daily pulls (default PX_LAST). Ignored for intraday,
            which returns each bar's close.
        bar_type: intraday event type: "TRADE" (default), "BID" or "ASK". Ignored for daily.
        data_dir: folder holding the parquet files (created if missing). Files are named
            "<ticker>_daily.parquet" / "<ticker>_30min.parquet" (spaces -> "_"). A non-default
            field or bar_type is appended so it gets its own file, e.g. "<ticker>_daily_PX_OPEN".
        names: optional {ticker: label} used to name the parquet files instead of the ticker,
            e.g. {"USOSFR2 Curncy": "USD OR 2Y"} -> "USD_OR_2Y_daily.parquet". Tickers not
            in the mapping fall back to the ticker. Labels must be unique.
        use_cache: False ignores existing files and pulls the full range (files are then
            overwritten with the freshly pulled data merged over the old).
        backfill: if True (default), also pull dates before a file's first saved date when
            start_date is earlier. Set False for routine refreshes that should only add new
            dates; otherwise tickers whose history starts later than start_date (or intraday
            data older than Bloomberg keeps) are re-requested on every run.

    Returns:
        DataFrame for start_date..end_date with one float column per ticker, in the order
        requested. Daily: indexed by date. Intraday: indexed by bar start time in UTC.
        A ticker with no data comes back as an all-NaN column and a warning is printed.

    Note: Bloomberg only keeps about 140 business days (~6 months) of intraday bars, so
    intraday history older than that cannot be pulled (but stays in the parquet file once saved).
    """
    tickers = [tickers] if isinstance(tickers, str) else list(dict.fromkeys(tickers))
    freq = frequency.strip().lower()

    # --- Resolve the requested window -------------------------------------------------
    if freq == "daily":
        interval = None
        start = pd.Timestamp(start_date).normalize()
        end = pd.Timestamp(end_date if end_date is not None else pd.Timestamp.today()).normalize()
        label = field
        file_tag = "daily" if field.upper() == "PX_LAST" else f"daily_{field}"
    elif freq.endswith("min") and freq[:-3].isdigit():
        interval = int(freq[:-3])
        to_utc = lambda ts: ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
        start = to_utc(pd.Timestamp(start_date))
        if end_date is None:
            end = pd.Timestamp.now(tz="UTC")
        else:
            end = to_utc(pd.Timestamp(end_date))
            if end == end.normalize():  # plain date -> include the whole day
                end += pd.Timedelta(days=1) - pd.Timedelta(minutes=1)
        label = f"{interval}min {bar_type} bar"
        file_tag = f"{interval}min" if bar_type.upper() == "TRADE" else f"{interval}min_{bar_type}"
    else:
        raise ValueError(f"frequency must be 'daily' or '<N>min' (e.g. '30min'), got {frequency!r}")

    def fetch(group, s, e):
        """Pull `group` of tickers from Bloomberg for s..e -> {ticker: Series}."""
        out = {}
        if interval is None:
            raw = blp.bdh(group, field, start_date=s.strftime("%Y-%m-%d"),
                          end_date=e.strftime("%Y-%m-%d"), Per="D")
            # xbbg >= 1.x returns a long narwhals frame (ticker/date/field/value);
            # older versions return a wide pandas frame with (ticker, field) columns.
            if hasattr(raw, "to_pandas"):
                raw = raw.to_pandas()
            if len(raw) == 0:
                return out
            if {"date", "value"}.issubset(raw.columns):
                key = "security" if "security" in raw.columns else "ticker"
                wide = raw.pivot_table(index="date", columns=key, values="value", aggfunc="last")
            else:
                wide = raw.copy()
                if isinstance(wide.columns, pd.MultiIndex):
                    wide.columns = wide.columns.get_level_values(0)
            wide.index = pd.to_datetime(wide.index)
            for t in group:
                if t in wide.columns:
                    out[t] = wide[t]
        else:
            # BDIB takes one ticker per request.
            for t in group:
                raw = blp.bdib(t, start_datetime=s.strftime("%Y-%m-%d %H:%M"),
                               end_datetime=e.strftime("%Y-%m-%d %H:%M"),
                               interval=interval, typ=bar_type)
                if hasattr(raw, "to_pandas"):
                    raw = raw.to_pandas()
                if len(raw) == 0:
                    continue
                if "time" in raw.columns:  # xbbg >= 1.x: long frame with time/open/high/low/close
                    closes = pd.Series(raw["close"].to_numpy(), index=pd.to_datetime(raw["time"], utc=True))
                else:  # older xbbg: time-indexed frame with (ticker, field) columns
                    closes = (raw.xs("close", axis=1, level=-1).iloc[:, 0]
                              if isinstance(raw.columns, pd.MultiIndex) else raw["close"])
                    closes.index = pd.to_datetime(closes.index, utc=True)
                out[t] = closes
        for s_ in out.values():
            s_.index = s_.index.as_unit("ns")  # consistent dtype whether data comes from Bloomberg or parquet
        return {t: s_.astype(float).dropna() for t, s_ in out.items() if s_.notna().any()}

    # --- 1. Load existing parquet files and work out what still needs pulling -----------
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    names = dict(names or {})
    # Spaces and characters Windows doesn't allow in filenames become "_".
    file_label = {t: re.sub(r'[\s<>:"/\\|?*+]+', "_", str(names.get(t, t)).strip()) for t in tickers}
    clashes = pd.Series(file_label).loc[lambda s: s.duplicated(keep=False)]
    if not clashes.empty:
        raise ValueError(f"These tickers would share a parquet file name: {clashes.to_dict()}")
    path_for = lambda t: data_dir / f"{file_label[t]}_{file_tag}.parquet"

    stored = {}       # ticker -> Series currently on disk
    requests = {}     # (pull_start, pull_end) -> [tickers]; grouped so daily pulls share one request
    new_tickers = []
    for t in tickers:
        p = path_for(t)
        if p.exists():
            stored[t] = pd.read_parquet(p).iloc[:, 0]
            stored[t].index = stored[t].index.as_unit("ns")
        if use_cache and t in stored and not stored[t].empty:
            first, last = stored[t].index.min(), stored[t].index.max()
            if backfill and start < first:
                requests.setdefault((start, first), []).append(t)
            if end >= last:
                requests.setdefault((last, end), []).append(t)
        else:
            requests.setdefault((start, end), []).append(t)
            if t not in stored:
                new_tickers.append(t)
    if new_tickers:
        print(f"No {file_tag} file yet, pulling full history for: {new_tickers}")

    # --- 2. Pull the missing ranges, merge, and save each updated ticker ------------------
    for (s, e), group in requests.items():
        print(f"Pulling {label} {s} -> {e} for {len(group)} ticker(s)")
        try:
            pulled = fetch(group, s, e)
        except Exception:
            # Retry one at a time so a single bad ticker doesn't block the rest.
            pulled = {}
            for t in group:
                try:
                    pulled.update(fetch([t], s, e))
                except Exception as exc:
                    print(f"  Failed {t!r}: {exc!r}")

        for t, new in pulled.items():
            combined = new if t not in stored else pd.concat([stored[t], new])
            stored[t] = combined[~combined.index.duplicated(keep="last")].sort_index()
            # Write to a temp file first so a crash mid-write can't corrupt the existing file.
            p = path_for(t)
            tmp = p.with_suffix(".parquet.tmp")
            frame = stored[t].rename(t).to_frame()
            frame.index.name = "date" if interval is None else "time"
            frame.to_parquet(tmp)
            os.replace(tmp, p)

    # --- 3. Return the requested window ---------------------------------------------------
    data = pd.DataFrame({t: s_[(s_.index >= start) & (s_.index <= end)] for t, s_ in stored.items()})
    data = data.reindex(columns=tickers).astype(float).sort_index()
    data.index.name = "date" if interval is None else "time"

    missing = [t for t in tickers if data[t].isna().all()]
    if missing:
        print(f"Warning: no {label} data for {missing}")

    return data


def refresh_from_csv(csv_path=DEFAULT_DATA_DIR.parent / "tickers.csv", data_dir=DEFAULT_DATA_DIR,
                     daily_years=5, intraday_months=6):
    """Daily refresh: bring every ticker in the CSV up to date, daily and 30min.

    * Tickers new to the CSV (no parquet file yet) get their full history:
      `daily_years` of daily data and `intraday_months` of 30min bars (Bloomberg keeps ~6).
    * Tickers already saved only get the dates since their last saved point appended.

    The CSV needs a "Ticker" column; "Shortname" (optional) names the parquet files.
    Returns a summary DataFrame (rows, first and last date per ticker and frequency).
    """
    ticker_list = pd.read_csv(csv_path, dtype=str)
    ticker_list["Ticker"] = ticker_list["Ticker"].str.strip()
    ticker_list = ticker_list[ticker_list["Ticker"].fillna("") != ""].drop_duplicates("Ticker")
    tickers = ticker_list["Ticker"].tolist()
    if "Shortname" in ticker_list:
        shortnames = ticker_list["Shortname"].fillna("").str.strip()
        short_names = {t: s or t for t, s in zip(tickers, shortnames)}  # blank -> use ticker
    else:
        short_names = {}
    today = pd.Timestamp.today().normalize()

    print(f"=== Daily: {len(tickers)} tickers ===")
    daily = pull_bloomberg(tickers, start_date=today - pd.DateOffset(years=daily_years), end_date=today,
                           names=short_names, data_dir=data_dir, backfill=False)
    print(f"=== 30min: {len(tickers)} tickers ===")
    bars = pull_bloomberg(tickers, start_date=today - pd.DateOffset(months=intraday_months), end_date=today,
                          frequency="30min", names=short_names, data_dir=data_dir, backfill=False)

    fmt = lambda ts: "-" if ts is None else ts.strftime("%Y-%m-%d %H:%M")
    return pd.DataFrame({
        "Shortname": [short_names.get(t, t) for t in tickers],
        "daily_rows": daily.count().values,
        "daily_last": [fmt(daily[t].last_valid_index()) for t in tickers],
        "30min_rows": bars.count().values,
        "30min_last": [fmt(bars[t].last_valid_index()) for t in tickers],
    }, index=tickers)


if __name__ == "__main__":
    summary = refresh_from_csv()
    with pd.option_context("display.width", 200, "display.max_rows", 500):
        print(summary)
