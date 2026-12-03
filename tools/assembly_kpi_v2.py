"""Validated Assembly KPI rules for the September 2026 MES source contract."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path
from typing import Iterable

import pandas as pd

from tools.mes_input_dates import summary_period_dates


# Bump whenever a validated Assembly classification or responsibility rule
# changes.  It is part of the dashboard cache key in app.py.
ASSEMBLY_KPI_RULE_VERSION = "mes-operation-map-2026-12-03.1"


FUNCTIONAL_OPERATIONS = (
    "Antenna_Non_Signaling_2",
    "Audio-Testing",
    "Audio_Testing_4",
    "Auto-MMI-Testing1",
    "Auto-MMI-Testing2",
    "Auto-MMI-Testing3",
    "Camera",
    "Camera17",
    "Camera_4",
    "Camera_5",
    "Camera-auxiliary-tester",
    "CCT_sensor_Calibration",
    "Current",
    "Function-test-station1",
    "MMI_auxiliary_test_bit",
    "Order-Linking",
    "Photosensor_calibration_Dark",
    "Photosensor_test_Dark",
    "PreAging-Testing",
    "RSE_Station",
    "Ring_light_Test",
    "SARFunctionTest2",
    "SARFunctionTestStation",
    "SIMCard_Auto_Test",
    "Wired_Charging_Automatic",
)

APPEARANCE_OPERATIONS = (
    "Appearance-QC",
    "Assembly seal test Station",
    "Assembly-collection(5)",
    "Assembly_seal_test_Station_1",
    "Glue_dispensing",
    "PCB-Assembly",
    "finish product seal test Station",
)

SMT_DUTY_TYPES = ("SMT equipment", "SMT Mando", "SMT Process", "SMT Test")
EXCLUDED_OPERATIONS = ("Aging-Software-Testing",)
EVENT_KEY_COLUMNS = ("PCB", "TestTime", "TestOperation", "Fault Phenomenon")


def _source_name(source) -> str:
    return Path(getattr(source, "name", str(source))).name


def _read_excel(source, sheet_name: str) -> pd.DataFrame:
    if isinstance(source, Path):
        payload = source
    elif isinstance(source, (bytes, bytearray)):
        payload = BytesIO(source)
    else:
        if hasattr(source, "seek"):
            source.seek(0)
        payload = source
    try:
        return pd.read_excel(payload, sheet_name=sheet_name, dtype=object)
    except ValueError as exc:
        raise RuntimeError(f"{_source_name(source)}: aba obrigatória '{sheet_name}' não encontrada.") from exc
    except ImportError as exc:
        raise RuntimeError("A leitura de arquivos .xls requer a dependência xlrd.") from exc


def _text(series: pd.Series) -> pd.Series:
    return series.fillna("").astype(str).str.strip()


def _optional_text(frame: pd.DataFrame, *aliases: str) -> pd.Series:
    columns = {"".join(char for char in str(name).casefold() if char.isalnum()): name for name in frame.columns}
    for alias in aliases:
        matched = columns.get("".join(char for char in alias.casefold() if char.isalnum()))
        if matched is not None:
            return _text(frame[matched])
    return pd.Series("", index=frame.index, dtype="object")


def _norm(series: pd.Series) -> pd.Series:
    return _text(series).str.replace(r"\.0$", "", regex=True).str.casefold()


def _number(series: pd.Series) -> pd.Series:
    text = _text(series).str.replace("\u00a0", "", regex=False).str.replace(" ", "", regex=False)
    comma_decimal = text.str.contains(",", regex=False) & ~text.str.contains(".", regex=False)
    text.loc[comma_decimal] = text.loc[comma_decimal].str.replace(",", ".", regex=False)
    text.loc[~comma_decimal] = text.loc[~comma_decimal].str.replace(",", "", regex=False)
    return pd.to_numeric(text, errors="coerce")


def _datetime(series: pd.Series, *, normalize: bool = False) -> pd.Series:
    text = series.fillna("").astype(str).str.strip()
    year_first = text.str.match(r"^\d{4}[-/.]\d{1,2}[-/.]\d{1,2}", na=False)
    parsed = pd.Series(pd.NaT, index=series.index, dtype="datetime64[ns]")
    if year_first.any():
        try:
            parsed.loc[year_first] = pd.to_datetime(
                text.loc[year_first], errors="coerce", yearfirst=True, format="mixed"
            )
        except TypeError:
            parsed.loc[year_first] = pd.to_datetime(
                text.loc[year_first], errors="coerce", yearfirst=True
            )
    remaining = ~year_first
    if remaining.any():
        try:
            parsed.loc[remaining] = pd.to_datetime(
                text.loc[remaining], errors="coerce", dayfirst=True, format="mixed"
            )
        except TypeError:
            parsed.loc[remaining] = pd.to_datetime(
                text.loc[remaining], errors="coerce", dayfirst=True
            )
    return parsed.dt.normalize() if normalize else parsed


def read_daily_input(source, source_order: int = 0) -> pd.DataFrame:
    frame = _read_excel(source, "ModelData")
    required = {"model", "Input", "BeginDate", "EndDate"}
    missing = required - set(frame.columns)
    if missing:
        raise RuntimeError(f"{_source_name(source)}: colunas ausentes em ModelData: {', '.join(sorted(missing))}.")
    result = pd.DataFrame(index=frame.index)
    result["Model"] = _text(frame["model"])
    result["Input"] = _number(frame["Input"])
    result["Date"], result["EndDate"] = summary_period_dates(
        frame["BeginDate"], frame["EndDate"], _source_name(source)
    )
    result["SourceFile"] = _source_name(source)
    result["SourceOrder"] = int(source_order)
    invalid = result["Model"].eq("") | result["Input"].isna() | result["Input"].lt(0) | result["Date"].isna()
    result = result.loc[~invalid].copy()
    if result.empty:
        raise RuntimeError(f"{_source_name(source)}: nenhum input válido encontrado.")
    non_daily = result["EndDate"].notna() & result["EndDate"].ne(result["Date"])
    if non_daily.any():
        raise RuntimeError(
            f"{_source_name(source)}: o novo fluxo aceita somente inputs diários "
            "(BeginDate e EndDate devem representar o mesmo dia)."
        )
    result["Input"] = result["Input"].round().astype(int)
    return result[["Date", "Model", "Input", "SourceFile", "SourceOrder"]]


def combine_daily_inputs(sources: Iterable) -> pd.DataFrame:
    frames = [read_daily_input(source, order) for order, source in enumerate(sources)]
    if not frames:
        raise RuntimeError("Carregue pelo menos um input diário de Assembly.")
    raw = pd.concat(frames, ignore_index=True)
    # A newer upload replaces the same day/model without summing snapshots.
    active = raw.sort_values(["Date", "Model", "SourceOrder"]).drop_duplicates(["Date", "Model"], keep="last")
    return active.reset_index(drop=True)


def read_fpy_defects(source) -> pd.DataFrame:
    frame = _read_excel(source, "Detail")
    required = {"PCB", "BadMachEntryTime", "TestTime", "TestOperation", "Fault Phenomenon", "DutyType"}
    missing = required - set(frame.columns)
    if missing:
        raise RuntimeError(f"{_source_name(source)}: colunas ausentes em Detail: {', '.join(sorted(missing))}.")
    result = frame.copy()
    result["SourceFile"] = _source_name(source)
    result["DefectDate"] = _datetime(result["BadMachEntryTime"], normalize=True)
    result["TestTimeParsed"] = _datetime(result["TestTime"])
    result["PCBNormalized"] = _norm(result["PCB"])
    result["Operation"] = _text(result["TestOperation"])
    result["Phenomenon"] = _text(result["Fault Phenomenon"])
    result["FPYFaultReason"] = _optional_text(result, "Fault reason", "FaultReason")
    result["FPYRepairRemark"] = _optional_text(result, "RepaireRemark", "RepairRemark")
    result["BadMachLocation"] = _optional_text(result, "BadMachLocation", "Bad Mach Location")
    result["ItemCode"] = _optional_text(result, "ItemCode", "Item Code")
    result["Model"] = _text(result["model"]) if "model" in result else ""
    result["FPYDutyType"] = _text(result["DutyType"])
    result = result[result["DefectDate"].notna() & result["PCBNormalized"].ne("")].copy()
    result["EventKey"] = event_key(result)
    result = result.drop_duplicates("EventKey", keep="last").reset_index(drop=True)
    functional = {_normalize_literal(value) for value in FUNCTIONAL_OPERATIONS}
    appearance = {_normalize_literal(value) for value in APPEARANCE_OPERATIONS}
    operation_norm = _norm(result["Operation"])
    result["FailureType"] = "Fora do escopo"
    result.loc[operation_norm.isin(functional), "FailureType"] = "Funcional"
    result.loc[operation_norm.isin(appearance), "FailureType"] = "Aparência"
    return result


def combine_fpy_defects(sources: Iterable) -> pd.DataFrame:
    """Combine FPY uploads, replacing the covered dates of a newer MES snapshot.

    The MES ``Detail`` export is authoritative for every defect date it
    contains.  A later upload must therefore remove an older event on those
    same dates when that event no longer appears in the refreshed export.
    Dates that the new file does not cover remain untouched, which keeps
    partial one- or two-day uploads and historical files incremental.
    """
    source_list = [sources] if isinstance(sources, (str, Path, bytes, bytearray)) else list(sources)
    active_frames = []
    for source_order, source in enumerate(source_list):
        frame = read_fpy_defects(source).copy()
        frame["SourceOrder"] = source_order
        if active_frames:
            active = pd.concat(active_frames, ignore_index=True)
            covered_dates = frame["DefectDate"].dropna().unique()
            # A refreshed MES Detail file replaces only the dates represented
            # in that file.  This removes obsolete events without discarding
            # independent historical or partial uploads.
            active = active[~active["DefectDate"].isin(covered_dates)].copy()
            active_frames = [active] if not active.empty else []
        active_frames.append(frame)
    if not active_frames:
        raise RuntimeError("Carregue ao menos um arquivo FPY de defeitos de Assembly.")

    active = pd.concat(active_frames, ignore_index=True)
    return active.sort_values(["DefectDate", "SourceOrder", "EventKey"]).drop_duplicates(
        "EventKey", keep="last"
    ).reset_index(drop=True)


def read_repair(source) -> pd.DataFrame:
    frame = _read_excel(source, "QueryData")
    required = set(EVENT_KEY_COLUMNS) | {"DutyType", "RepairDate"}
    missing = required - set(frame.columns)
    if missing:
        raise RuntimeError(f"{_source_name(source)}: colunas ausentes em QueryData: {', '.join(sorted(missing))}.")
    result = frame.copy()
    result["EventKey"] = event_key(result)
    result["RepairDutyType"] = _text(result["DutyType"])
    result["RepairFaultReason"] = _optional_text(result, "Fault reason", "FaultReason")
    result["RepairRepairRemark"] = _optional_text(result, "RepaireRemark", "RepairRemark")
    result["RepairDateParsed"] = _datetime(result["RepairDate"])
    if "BadMachEntryTime" in result:
        result["RepairBadMachEntryTime"] = _datetime(result["BadMachEntryTime"])
    else:
        result["RepairBadMachEntryTime"] = pd.NaT
    result["_RowOrder"] = range(len(result))
    result = result.sort_values(
        ["EventKey", "RepairDateParsed", "RepairBadMachEntryTime", "_RowOrder"], na_position="first"
    ).drop_duplicates("EventKey", keep="last")
    return result[["EventKey", "RepairDutyType", "RepairDateParsed", "RepairFaultReason", "RepairRepairRemark"]]


def combine_repairs(sources: Iterable) -> pd.DataFrame:
    """Merge repair uploads incrementally, with the newest record winning for the same event."""
    if sources is None:
        return pd.DataFrame(columns=["EventKey", "RepairDutyType", "RepairDateParsed", "RepairFaultReason", "RepairRepairRemark"])
    source_list = [sources] if isinstance(sources, (str, Path, bytes, bytearray)) else list(sources)
    frames = []
    for source_order, source in enumerate(source_list):
        frame = read_repair(source).copy()
        frame["SourceOrder"] = source_order
        frames.append(frame)
    if not frames:
        return pd.DataFrame(columns=["EventKey", "RepairDutyType", "RepairDateParsed", "RepairFaultReason", "RepairRepairRemark"])
    combined = pd.concat(frames, ignore_index=True).sort_values("SourceOrder")
    return combined.drop_duplicates("EventKey", keep="last").drop(columns="SourceOrder").reset_index(drop=True)


def _normalize_literal(value: object) -> str:
    return str(value).strip().casefold()


def event_key(frame: pd.DataFrame) -> pd.Series:
    key = pd.Series("", index=frame.index, dtype="object")
    for column in EVENT_KEY_COLUMNS:
        key = key + "|" + _norm(frame[column])
    return key.str[1:]


def enrich_responsibility(defects: pd.DataFrame, repair: pd.DataFrame | None) -> pd.DataFrame:
    result = defects.copy()
    if repair is None or repair.empty:
        result["RepairMatched"] = False
        result["RepairDutyType"] = ""
        result["RepairDateParsed"] = pd.NaT
        result["RepairFaultReason"] = ""
        result["RepairRepairRemark"] = ""
    else:
        result = result.merge(repair, on="EventKey", how="left", validate="one_to_one")
        result["RepairMatched"] = result["EventKey"].isin(set(repair["EventKey"]))
    result["RepairDutyType"] = _text(result["RepairDutyType"])
    for field in ("FaultReason", "RepairRemark"):
        repair_column = "Repair" + field
        fpy_column = "FPY" + field
        repair_value = _text(result[repair_column])
        result[field] = repair_value.where(repair_value.ne(""), _text(result[fpy_column]))
    result["ResponsibilityPending"] = (
        result["RepairMatched"]
        & (result["RepairDutyType"].eq("") | result["RepairDateParsed"].isna())
    )
    complete = result["RepairMatched"] & ~result["ResponsibilityPending"]
    result["FinalDutyType"] = result["FPYDutyType"]
    result.loc[complete, "FinalDutyType"] = result.loc[complete, "RepairDutyType"]
    duty_norm = _norm(result["FinalDutyType"])
    result["IsFunctionMando"] = (
        result["FailureType"].eq("Funcional")
        & ~result["ResponsibilityPending"]
        & duty_norm.str.contains("mando", regex=False)
        & ~duty_norm.str.startswith("smt")
    )
    result["IsSMTDuty"] = (
        ~result["ResponsibilityPending"]
        & duty_norm.isin({_normalize_literal(value) for value in SMT_DUTY_TYPES})
    )
    return result


def prepare_sources(input_sources: Iterable, defect_source, repair_source) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Read and consolidate the active source files once, before period-level KPI calculations."""
    inputs = combine_daily_inputs(input_sources)
    defects = combine_fpy_defects(defect_source)
    repair = combine_repairs(repair_source)
    defects = enrich_responsibility(defects, repair)
    return inputs, defects


def calculate_from_prepared(inputs: pd.DataFrame, defects: pd.DataFrame, start_date, end_date) -> dict:
    """Calculate one period from the already consolidated source data."""
    start = pd.Timestamp(start_date).normalize()
    end = pd.Timestamp(end_date).normalize()
    selected_input = inputs[inputs["Date"].between(start, end)].copy()
    selected_defects = defects[defects["DefectDate"].between(start, end)].copy()
    if selected_input.empty:
        raise RuntimeError("Nenhum input diário foi encontrado no período selecionado.")
    input_daily = selected_input.groupby("Date", as_index=False)["Input"].sum()
    source_defect_dates = pd.to_datetime(defects["DefectDate"], errors="coerce").dropna()

    def pcb_count(frame: pd.DataFrame) -> int:
        return int(frame["PCBNormalized"].nunique()) if not frame.empty else 0

    rows = []
    for row in input_daily.itertuples(index=False):
        day_defects = selected_defects[selected_defects["DefectDate"].eq(row.Date)]
        functional = day_defects[day_defects["FailureType"].eq("Funcional")]
        appearance = day_defects[day_defects["FailureType"].eq("Aparência")]
        classified = day_defects[day_defects["FailureType"].isin(["Funcional", "Aparência"])]
        mando = day_defects[day_defects["IsFunctionMando"]]
        smt_duty = day_defects[day_defects["IsSMTDuty"]]
        pending = day_defects[day_defects["ResponsibilityPending"] & day_defects["FailureType"].eq("Funcional")]
        functional_count = pcb_count(functional)
        appearance_count = pcb_count(appearance)
        classified_count = pcb_count(classified)
        mando_count = pcb_count(mando)
        smt_count = pcb_count(smt_duty)
        produced = int(row.Input)
        input_valid = bool(produced and classified_count <= produced)
        input_status = "Valid" if input_valid else "Blocked: classified NG PCB exceeds input"
        smt_duty_valid = bool(produced and smt_count <= produced)
        smt_duty_status = "Valid" if smt_duty_valid else "Blocked: SMT-duty NG PCB exceeds input"
        rows.append(
            {
                "Date": row.Date,
                "Input": produced,
                "FunctionalNGPCBs": functional_count,
                "AppearanceNGPCBs": appearance_count,
                "ClassifiedNGPCBs": classified_count,
                "FunctionMandoPCBs": mando_count,
                "SMTDutyPCBs": smt_count,
                "PendingResponsibilityPCBs": pcb_count(pending),
                "FunctionPassRate": (produced - functional_count) / produced if input_valid else None,
                "FunctionPassStatus": input_status,
                "AppearancePassRate": (produced - appearance_count) / produced if input_valid else None,
                "AppearancePassStatus": input_status,
                "FunctionMandoPPM": mando_count / produced * 1_000_000 if input_valid else None,
                "FunctionMandoStatus": input_status,
                "SMTDutyPPM": smt_count / produced * 1_000_000 if smt_duty_valid else None,
                "SMTDutyStatus": smt_duty_status,
            }
        )
    daily = pd.DataFrame(rows)
    produced = int(input_daily["Input"].sum())
    functional = selected_defects[selected_defects["FailureType"].eq("Funcional")]
    appearance = selected_defects[selected_defects["FailureType"].eq("Aparência")]
    classified = selected_defects[selected_defects["FailureType"].isin(["Funcional", "Aparência"])]
    mando = selected_defects[selected_defects["IsFunctionMando"]]
    smt_duty = selected_defects[selected_defects["IsSMTDuty"]]
    pending = selected_defects[
        selected_defects["ResponsibilityPending"] & selected_defects["FailureType"].eq("Funcional")
    ]
    counts = {
        "functional": pcb_count(functional),
        "appearance": pcb_count(appearance),
        "classified": pcb_count(classified),
        "mando": pcb_count(mando),
        "smt_duty": pcb_count(smt_duty),
        "pending": pcb_count(pending),
    }
    # Daily input must reconcile with the same day's classified defects.  The
    # selected-period result, however, follows the established MES rule of
    # unique PCBs over the full period, so a late daily input must not erase a
    # valid weekly or monthly aggregate.
    aggregate_valid = bool(produced)
    aggregate_status = "Valid" if aggregate_valid else "Unavailable: no input in selected period"
    return {
        "produced": produced,
        "function_pass_rate": (produced - counts["functional"]) / produced if aggregate_valid else None,
        "function_pass_status": aggregate_status,
        "appearance_pass_rate": (produced - counts["appearance"]) / produced if aggregate_valid else None,
        "appearance_pass_status": aggregate_status,
        "function_mando_ppm": counts["mando"] / produced * 1_000_000 if aggregate_valid else None,
        "function_mando_status": aggregate_status,
        "smt_duty_ppm": counts["smt_duty"] / produced * 1_000_000 if aggregate_valid else None,
        "smt_duty_status": aggregate_status,
        "functional_pcbs": counts["functional"],
        "appearance_pcbs": counts["appearance"],
        "function_mando_pcbs": counts["mando"],
        "smt_duty_pcbs": counts["smt_duty"],
        "pending_responsibility_pcbs": counts["pending"],
        "daily": daily,
        "defects": selected_defects,
        "inputs": selected_input,
        "unclassified": selected_defects[selected_defects["FailureType"].eq("Fora do escopo")].copy(),
        "source_defect_start": source_defect_dates.min().date() if not source_defect_dates.empty else None,
        "source_defect_end": source_defect_dates.max().date() if not source_defect_dates.empty else None,
    }


def calculate(
    input_sources: Iterable,
    defect_source,
    repair_source,
    start_date,
    end_date,
) -> dict:
    inputs, defects = prepare_sources(input_sources, defect_source, repair_source)
    return calculate_from_prepared(inputs, defects, start_date, end_date)
