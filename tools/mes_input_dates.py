"""Resolve daily MES summary dates without changing defect timestamp rules."""
from pathlib import Path
import re

import pandas as pd


MES_INPUT_DATE_RULE_VERSION = "daily-source-date-2026-12-02.1"


def summary_period_dates(begin: pd.Series, end: pd.Series, filename: str):
    """Use a YYYYMMDD source date to disambiguate MES M/D/Y versus D/M/Y.

    MES exports can use either regional format. ISO/native Excel dates remain
    explicit. Without a filename date, unambiguous values establish the format;
    otherwise retain the portal's historical D/M/Y interpretation.
    """
    values = pd.concat([begin.reset_index(drop=True), end.reset_index(drop=True)], ignore_index=True)
    text = values.fillna("").astype(str).str.strip()
    year_first = text.str.match(r"^\d{4}[-/.]\d{1,2}[-/.]\d{1,2}", na=False)
    explicit = pd.to_datetime(text.where(year_first), format="mixed", errors="coerce", yearfirst=True)
    regional = text.where(~year_first)
    dmy = pd.to_datetime(regional, format="mixed", errors="coerce", dayfirst=True)
    mdy = pd.to_datetime(regional, format="mixed", errors="coerce", dayfirst=False)
    parts = regional.str.extract(r"^(\d{1,2})[-/.](\d{1,2})[-/.]\d{4}(?:\s|$)")
    first = pd.to_numeric(parts[0], errors="coerce")
    second = pd.to_numeric(parts[1], errors="coerce")
    # pandas falls back between formats on impossible dates. Check components
    # as well so that only the genuinely valid interpretation can be selected.
    dmy = dmy.mask(second.gt(12))
    mdy = mdy.mask(first.gt(12))
    match = re.search(r"(?<![A-Za-z0-9])((?:19|20)\d{6})(?!\d)", Path(filename).name)
    source_date = pd.to_datetime(match[1], format="%Y%m%d", errors="coerce") if match else pd.NaT
    if match and pd.isna(source_date):
        raise ValueError(f"{filename}: invalid YYYYMMDD date in the daily input filename.")
    if pd.notna(source_date):
        parsed = explicit.copy()
        parsed.loc[~year_first] = dmy.where(dmy.dt.normalize().eq(source_date), mdy)
        mismatch = parsed.isna() | parsed.dt.normalize().ne(source_date)
        if mismatch.any():
            raise ValueError(
                f"{filename}: BeginDate/EndDate do not match the daily source date "
                f"{source_date:%Y-%m-%d}. Check the MES query dates and filename. No input was imported."
            )
    else:
        dmy_only = first.gt(12).any()
        mdy_only = second.gt(12).any()
        if dmy_only and mdy_only:
            raise ValueError(f"{filename}: mixed regional date formats in BeginDate/EndDate. Use ISO dates or a YYYYMMDD daily filename.")
        parsed = explicit.where(year_first, mdy if mdy_only else dmy)
    size = len(begin)
    starts, ends = parsed.iloc[:size].copy(), parsed.iloc[size:].copy()
    starts.index, ends.index = begin.index, end.index
    return starts.dt.normalize(), ends.dt.normalize()
