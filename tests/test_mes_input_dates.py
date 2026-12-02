from io import BytesIO

import pandas as pd
import pytest

from tools.mes_input_dates import summary_period_dates
from tools.assembly_kpi_v2 import read_daily_input
from tools.smt_quality_dashboard import read_summary_input_bytes


def workbook(date):
    buffer = BytesIO()
    row = {"model": "M1", "Input": 2522, "BadMachine": 8,
           "BeginDate": date, "EndDate": date}
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        pd.DataFrame([row]).to_excel(writer, sheet_name="ModelData", index=False)
        pd.DataFrame([{**row, "DisplayMode": "L1"}]).to_excel(writer, sheet_name="OrgDisplay", index=False)
    return buffer.getvalue()


@pytest.mark.parametrize("raw", ["12/1/2026", "01/12/2026", "2026-12-01", pd.Timestamp("2026-12-01")])
@pytest.mark.parametrize("name", ["20261201 - SMT - FPY Input.xlsx", "063dfdbbb596_20261201 - SMT - FPY Input.xlsx"])
def test_december_input_is_identical_across_regions_and_stored_names(raw, name):
    data = workbook(raw)
    model, org, audit = read_summary_input_bytes(data, name)
    source = BytesIO(data)
    source.name = name
    assembly = read_daily_input(source)
    expected = pd.Timestamp("2026-12-01")
    assert model.BeginDate.tolist() == org.BeginDate.tolist() == assembly.Date.tolist() == [expected]
    assert audit["PeriodStart"] == audit["PeriodEnd"] == "2026-12-01"
    assert audit["Input"] == 2522 and audit["BadMachine"] == 8


@pytest.mark.parametrize("filename,raw,expected", [
    ("20260112 - Input.xls", "12/1/2026", "2026-01-12"),
    ("20261103 - Input.xls", "11/3/2026", "2026-11-03"),
    ("20261130 - Input.xls", "11/30/2026", "2026-11-30"),
    ("20261231 - Input.xls", "31/12/2026", "2026-12-31"),
])
def test_filename_disambiguates_without_hardcoding_december(filename, raw, expected):
    dates, _ = summary_period_dates(pd.Series([raw]), pd.Series([raw]), filename)
    assert dates.iloc[0] == pd.Timestamp(expected)


@pytest.mark.parametrize("raw,expected", [
    ("2026-10-13", "2026-10-13"), (pd.Timestamp("2026-10-13"), "2026-10-13"),
    ("13/10/2026", "2026-10-13"), ("10/13/2026", "2026-10-13"),
    ("03/10/2026", "2026-10-03"),
])
def test_historical_export_filename_does_not_override_reporting_cells(raw, expected):
    name = "input_e290b6f9a3d1_Assembly - FPY Input - 20261014.xlsx"
    data = workbook(raw)
    model, _, audit = read_summary_input_bytes(data, name)
    source = BytesIO(data)
    source.name = name
    assembly = read_daily_input(source)
    assert model.BeginDate.tolist() == assembly.Date.tolist() == [pd.Timestamp(expected)]
    assert model.Input.sum() == assembly.Input.sum() == 2522


def test_invalid_cell_dates_still_fail_validation():
    with pytest.raises(RuntimeError, match="invalid rows"):
        read_summary_input_bytes(workbook("invalid"), "20261201 - Input.xlsx")


def test_invalid_date_in_filename_does_not_block_valid_excel_cells():
    begin, end = summary_period_dates(pd.Series(["2026-10-13"]), pd.Series(["2026-10-13"]), "20261301 - Input.xls")
    assert begin.iloc[0] == end.iloc[0] == pd.Timestamp("2026-10-13")


def test_legacy_regional_and_iso_dates_keep_their_meaning_and_index():
    values = pd.Series(["03/11/2026", "30/11/2026", "2026-11-03"], index=[4, 8, 12])
    start, end = summary_period_dates(values, values, "input.xlsx")
    assert start.index.tolist() == [4, 8, 12]
    assert start.tolist() == end.tolist() == list(pd.to_datetime(["2026-11-03", "2026-11-30", "2026-11-03"]))


def test_unambiguous_month_first_context_resolves_the_whole_summary():
    start, _ = summary_period_dates(pd.Series(["11/3/2026", "11/30/2026"]), pd.Series(["11/3/2026", "11/30/2026"]), "input.xlsx")
    assert start.tolist() == list(pd.to_datetime(["2026-11-03", "2026-11-30"]))


def test_mixed_regional_formats_fail_explicitly():
    with pytest.raises(ValueError, match="mixed regional"):
        summary_period_dates(pd.Series(["11/30/2026"]), pd.Series(["30/11/2026"]), "input.xlsx")
