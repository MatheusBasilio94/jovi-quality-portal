"""Personal weekly planning, outcome reviews and immutable Supabase history.

The authenticated portal account owns its plans. Revisions are created with
upsert=False at sequential paths: competing writers cannot overwrite a revision.
No MES sources, shared KPI database or other users' plans are changed here.
"""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
import csv
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from html import escape
from io import StringIO
import json
import os
from pathlib import Path
import re
from threading import RLock
from uuid import uuid4, uuid5, NAMESPACE_URL
from zoneinfo import ZoneInfo

KINDS = ("Activity", "Project", "Other", "Improvement")
AREAS = ("SMT", "Assembly", "Cross-functional")
CALENDAR_LANES = {
    "smt": ("SMT", "Activity", "SMT"),
    "assembly": ("Assembly", "Activity", "Assembly"),
    "projects": ("Projects", "Project", "Cross-functional"),
    "others": ("Others", "Other", "Cross-functional"),
    "cross": ("Cross-functional", "Activity", "Cross-functional"),
}
STATUSES = ("Pending", "In progress", "Partial", "Completed")
ORIGINS = ("Planned", "Extra")
PROJECT_STATES = ("On track", "At risk", "Delayed", "Completed")
VALIDATION_STATES = ("To validate", "Under observation", "Validated", "Not effective")
ICONS = {"Completed": "✓", "Partial": "◐", "In progress": "◷", "Pending": "○"}
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_LOCK = RLock()
_REV = re.compile(r"revision-(\d{10})\.json$")


def today():
    return datetime.now(ZoneInfo("America/Manaus")).date()


def as_date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except (TypeError, ValueError) as exc:
        raise ValueError("Enter a valid date.") from exc


def monday(value):
    day = as_date(value)
    return day - timedelta(days=day.weekday())


def short_date(value):
    if not value:
        return "—"
    day = as_date(value)
    return f"{day.day:02d}-{MONTHS[day.month - 1]}"


def week_label(value):
    start = monday(value)
    iso = start.isocalendar()
    return f"WK{iso.week:02d} ({short_date(start)} ~ {short_date(start + timedelta(days=6))}) · {iso.year}"


def authenticated_owner(session):
    owner = str(session.get("authenticated_user") or "").strip().casefold()
    if session.get("authenticated") is not True or not owner:
        raise PermissionError("Sign in to use your personal Time Management workspace.")
    return owner


def blank_plan(start):
    return {"schema": 1, "week_start": monday(start).isoformat(), "revision": 0,
            "state": "Open", "items": [], "review": {}, "closed_at": ""}


def active_items(plan):
    return [item for item in plan.get("items", []) if not item.get("archived")]


def item_lane(item):
    if item["kind"] == "Project":
        return "projects"
    if item["kind"] in ("Other", "Improvement"):
        return "others"
    return {"SMT": "smt", "Assembly": "assembly", "Cross-functional": "cross"}[item["area"]]


def kind_label(kind):
    return {"Other": "Other activity", "Improvement": "Other activity (process improvement)"}.get(kind, kind)


def metrics(plan):
    rows = [item for item in active_items(plan) if item["kind"] in ("Activity", "Other")]
    planned = [r for r in rows if r["origin"] == "Planned"]
    done = sum(r["status"] == "Completed" for r in planned)
    return {"planned": len(planned), "completed": done, "open": len(planned) - done,
            "extra": sum(r["origin"] == "Extra" for r in rows),
            "completion": done / len(planned) if planned else None,
            "all_open": sum(r["status"] != "Completed" for r in active_items(plan))}


def clean_item(payload, start, existing=None):
    start = monday(start)
    old = existing or {}
    item = deepcopy(old)
    text_fields = ("title", "expected_delivery", "result", "evidence", "next_step",
                   "project_stage", "milestone", "weekly_progress", "indicator",
                   "baseline", "after_impact", "validation_evidence")
    for name in text_fields:
        item[name] = str(payload.get(name, old.get(name, "")) or "").strip()[:5000]
    item["title"] = item["title"][:160]
    if not item["title"]:
        raise ValueError("Enter an activity title.")
    for field, choices, default in (("kind", KINDS, "Activity"), ("area", AREAS, "SMT"),
                                    ("status", STATUSES, "Pending"), ("origin", ORIGINS, "Planned"),
                                    ("project_state", PROJECT_STATES, "On track"),
                                    ("validation_state", VALIDATION_STATES, "To validate")):
        item[field] = payload.get(field, old.get(field, default))
        if item[field] not in choices:
            raise ValueError(f"Select a valid {field.replace('_', ' ')}.")
    scheduled = as_date(payload.get("scheduled_date", old.get("scheduled_date", start)))
    if not start <= scheduled <= start + timedelta(days=6):
        raise ValueError("The planned day must be inside the selected Monday–Sunday week.")
    due = as_date(payload.get("due_date", old.get("due_date", scheduled)))
    item["scheduled_date"], item["due_date"] = scheduled.isoformat(), due.isoformat()
    # The original commitment remains immutable after creation and carryover.
    item["original_due_date"] = old.get("original_due_date") or due.isoformat()
    for name in ("next_due_date", "implementation_date", "validation_date"):
        value = payload.get(name, old.get(name))
        item[name] = as_date(value).isoformat() if value else ""
    progress = payload.get("progress", old.get("progress", 0))
    if isinstance(progress, bool) or not isinstance(progress, (int, float)) or not 0 <= progress <= 100:
        raise ValueError("Project progress must be between 0 and 100%.")
    item["progress"] = int(progress)
    item["id"] = old.get("id") or uuid4().hex
    item["root_id"] = old.get("root_id") or item["id"]
    item["archived"] = bool(old.get("archived", False))
    return item


class PlanStore:
    """One personal namespace, append-only weekly revisions, no local cloud fallback."""

    def __init__(self, session, local_root=None, cloud=None):
        self.owner = authenticated_owner(session)
        self.person = sha256(self.owner.encode()).hexdigest()
        if cloud is None:
            from tools.supabase_store import supabase_is_configured
            cloud = supabase_is_configured()
        self.cloud = bool(cloud)
        self.root = Path(local_root or Path(__file__).resolve().parents[1] / "data_store")

    def folder(self, start):
        iso = monday(start).isocalendar()
        return f"time-management/{self.person}/{iso.year}-W{iso.week:02d}"

    def _names(self, start):
        folder = self.folder(start)
        if not self.cloud:
            target = self.root / folder
            return sorted(p.name for p in target.glob("revision-*.json") if _REV.fullmatch(p.name))
        from tools.supabase_store import _storage, _remote_object_path
        storage, _ = _storage()
        names, offset = [], 0
        while True:
            batch = storage.list(_remote_object_path(folder), {"limit": 1000, "offset": offset})
            names.extend(str(r.get("name", "")) for r in batch if isinstance(r, dict) and _REV.fullmatch(str(r.get("name", ""))))
            if len(batch) < 1000:
                break
            offset += 1000
        return sorted(names)

    def _read(self, start, name):
        path = f"{self.folder(start)}/{name}"
        if self.cloud:
            from tools.supabase_store import _storage, _download_with_retry
            storage, _ = _storage()
            raw = _download_with_retry(storage, path)
        else:
            raw = (self.root / path).read_bytes()
        record = json.loads(raw)
        if (not isinstance(record, dict) or record.get("owner") != self.owner
                or record.get("week_start") != monday(start).isoformat()
                or not isinstance(record.get("items"), list)):
            raise ValueError("This weekly plan could not be verified. Reload it before editing.")
        return record

    def load(self, start):
        names = self._names(start)
        return self._read(start, names[-1]) if names else blank_plan(start)

    def history(self, start, limit=8):
        return [self._read(start, name) for name in reversed(self._names(start)[-limit:])]

    def _commit(self, start, plan, expected, action):
        current = self.load(start)
        if current["revision"] != expected:
            raise ValueError("This week changed in another session. Click Reload week before saving again.")
        saved = deepcopy(plan)
        saved.update(owner=self.owner, revision=expected + 1,
                     updated_at=datetime.now(timezone.utc).isoformat(), action=action)
        path = f"{self.folder(start)}/revision-{saved['revision']:010d}.json"
        raw = json.dumps(saved, ensure_ascii=False, allow_nan=False).encode()
        try:
            if self.cloud:
                from tools.supabase_store import upload_bytes
                upload_bytes(path, raw, upsert=False)
            else:
                target = self.root / path
                target.parent.mkdir(parents=True, exist_ok=True)
                # Install a complete file atomically without replacing an existing revision.
                temporary = target.with_name(target.name + "." + uuid4().hex + ".tmp")
                try:
                    temporary.write_bytes(raw)
                    os.link(temporary, target)
                finally:
                    temporary.unlink(missing_ok=True)
        except Exception as exc:
            raise RuntimeError("The plan was not confirmed as saved. Reload the week and check it before retrying.") from exc
        return saved

    def mutate(self, start, expected, change, action, allow_closed=False):
        with _LOCK:
            plan = self.load(start)
            if plan["revision"] != expected:
                raise ValueError("This week changed in another session. Click Reload week before saving again.")
            if plan["state"] == "Closed" and not allow_closed:
                raise ValueError("This week is closed. Reopen it before changing its records.")
            change(plan)
            return self._commit(start, plan, expected, action)

    def save_item(self, start, payload, expected, item_id=None):
        def change(plan):
            old = next((r for r in plan["items"] if r["id"] == item_id), None)
            if item_id and old is None:
                raise ValueError("The activity no longer exists in this week.")
            item = clean_item(payload, start, old)
            if old:
                plan["items"][plan["items"].index(old)] = item
            else:
                plan["items"].append(item)
        return self.mutate(start, expected, change, "Activity saved")

    def archive(self, start, item_id, expected, archived=True):
        def change(plan):
            item = next((r for r in plan["items"] if r["id"] == item_id), None)
            if item is None:
                raise ValueError("The activity no longer exists in this week.")
            item["archived"] = bool(archived)
        return self.mutate(start, expected, change, "Activity archived" if archived else "Activity restored")

    def review(self, start, fields, expected, close=False):
        def change(plan):
            plan["review"] = {key: str(fields.get(key) or "").strip()[:10000]
                              for key in ("summary", "wins", "risks", "priorities")}
            if close:
                plan.update(state="Closed", closed_at=datetime.now(timezone.utc).isoformat(), closing_metrics=metrics(plan))
        return self.mutate(start, expected, change, "Week closed" if close else "Review saved")

    def reopen(self, start, expected):
        def change(plan):
            plan["state"] = "Open"
        return self.mutate(start, expected, change, "Week reopened", allow_closed=True)

    def carry_forward(self, start, target, item_ids, updates=None, source_revision=None):
        """Write the target once; the source closure and original deadlines are untouched."""
        with _LOCK:
            start, target = monday(start), monday(target)
            if target <= start:
                raise ValueError("Choose a later week for carryover.")
            source = self.load(start)
            if source_revision is not None and source["revision"] != source_revision:
                raise ValueError("The source week changed. Reload it before carrying activities forward.")
            selected = [r for r in active_items(source) if r["id"] in set(item_ids) and r["status"] != "Completed"]
            if len(selected) != len(set(item_ids)):
                raise ValueError("Select existing open activities to carry forward.")
            destination = self.load(target)
            if destination["state"] == "Closed":
                raise ValueError("The destination week is closed. Reopen it before carrying items forward.")
            known = {r.get("root_id", r["id"]) for r in destination["items"]}
            added = 0
            for old in selected:
                root_id = old.get("root_id", old["id"])
                if root_id in known:
                    continue
                changes = (updates or {}).get(old["id"], {})
                due = as_date(changes.get("next_due_date") or old.get("next_due_date") or target + timedelta(days=as_date(old["scheduled_date"]).weekday()))
                if monday(due) != target:
                    raise ValueError("Every new due date must be inside the selected destination week.")
                item = deepcopy(old)
                item.update(id=uuid5(NAMESPACE_URL, f"{self.owner}:{target}:{root_id}").hex,
                            root_id=root_id, source_week=start.isoformat(), source_id=old["id"],
                            previous_result=old.get("result", ""), previous_evidence=old.get("evidence", ""),
                            previous_status=old["status"], status="Pending", origin="Planned", archived=False,
                            scheduled_date=due.isoformat(), due_date=due.isoformat(), next_due_date="",
                            next_step=str(changes.get("next_step", old.get("next_step", "")))[:5000],
                            result="", evidence="")
                destination["items"].append(item)
                known.add(root_id)
                added += 1
            if added:
                self._commit(target, destination, destination["revision"], f"{added} activities carried forward")
            return added


def report_csv(plan):
    columns = ["kind", "area", "title", "origin", "expected_delivery", "scheduled_date", "original_due_date", "due_date", "status", "result", "evidence", "next_step", "next_due_date", "project_stage", "milestone", "project_state", "progress", "weekly_progress", "indicator", "baseline", "implementation_date", "validation_state", "after_impact", "validation_evidence", "validation_date", "source_week", "root_id"]
    buffer = StringIO()
    writer = csv.DictWriter(buffer, fieldnames=columns, extrasaction="ignore")
    writer.writeheader()
    for item in active_items(plan):
        # Keep CSV exports inert when opened in a spreadsheet application.
        writer.writerow({key: "'" + str(value) if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")) else value for key, value in item.items()})
    return buffer.getvalue().encode("utf-8-sig")


def report_html(plan):
    stat = metrics(plan)
    rate = f"{stat['completion']:.0%}" if stat["completion"] is not None else "—"
    rows = []
    for r in sorted(active_items(plan), key=lambda r: (r["scheduled_date"], r["area"], r["title"])):
        cells = [r["area"], kind_label(r["kind"]), r["title"], r["origin"], r.get("expected_delivery", ""), short_date(r["original_due_date"]), short_date(r["due_date"]), r["status"], r.get("result", ""), r.get("evidence", ""), r.get("next_step", ""), short_date(r.get("next_due_date"))]
        rows.append("<tr>" + "".join(f"<td>{escape(str(c))}</td>" for c in cells) + "</tr>")
    review = "".join(f"<h3>{label}</h3><p>{escape(plan.get('review', {}).get(key, '')).replace(chr(10), '<br>') or '—'}</p>" for key, label in (("summary", "Weekly outcome"), ("wins", "Achievements"), ("risks", "Risks and blockers"), ("priorities", "Next week priorities")))
    sections = []
    for kind in ("Project", "Improvement"):
        for r in [r for r in active_items(plan) if r["kind"] == kind]:
            fields = [("Stage", "project_stage"), ("Weekly milestone", "milestone"), ("Situation", "project_state"), ("Progress (%)", "progress"), ("Weekly progress", "weekly_progress")] if kind == "Project" else [("Indicator", "indicator"), ("Before", "baseline"), ("Implementation", "implementation_date"), ("Validation", "validation_state"), ("After / impact", "after_impact"), ("Validation evidence", "validation_evidence"), ("Validation date", "validation_date")]
            sections.append(f"<h3>{kind}: {escape(r['title'])}</h3><dl>" + "".join(f"<dt>{label}</dt><dd>{escape(str(r.get(key) or '—'))}</dd>" for label, key in fields) + "</dl>")
    return f"""<!doctype html><html lang="en"><meta charset="utf-8"><title>Weekly activity report</title>
<style>body{{font:14px Arial,sans-serif;color:#17314f;margin:36px}}h1{{color:#1757a6}}.summary{{padding:18px;background:#edf4fd}}table{{width:100%;border-collapse:collapse;font-size:11px}}th,td{{padding:9px;border:1px solid #d5dfed;text-align:left;vertical-align:top;overflow-wrap:anywhere}}th{{background:#edf4fd}}p{{line-height:1.6}}dt{{font-weight:bold}}dd{{margin:4px 0 14px}}@media print{{body{{margin:10px}}tr{{break-inside:avoid}}}}</style>
<h1>Jovi Quality Center · Weekly activity report</h1><p>{escape(week_label(plan['week_start']))} · {escape(plan['state'])}</p>
<p class="summary">{stat['planned']} planned · {stat['completed']} completed from plan · {stat['open']} open from plan · {stat['extra']} extra · {rate} plan completion</p>
<h2>Planned vs. actual</h2><table><thead><tr>{''.join('<th>'+h+'</th>' for h in ['Area','Type','Activity','Origin','Expected delivery','Original due','Current due','Status','Result','Evidence','Next step','New due'])}</tr></thead><tbody>{''.join(rows)}</tbody></table>
{''.join(sections)}<h2>Weekly review</h2>{review}<p>Closed: {escape(plan.get('closed_at') or 'Not closed')}</p></html>""".encode()


def weekly_list_html(plan):
    headers = ("Planned day", "Category", "Activity / milestone", "Status", "Due date",
               "Expected delivery", "Outcome / progress", "Next step", "New due date")
    rows = []
    for item in sorted(active_items(plan), key=lambda r: (r["scheduled_date"], item_lane(r), r["title"].casefold())):
        lane = item_lane(item)
        values = (
            short_date(item["scheduled_date"]), CALENDAR_LANES[lane][0], item["title"],
            item["status"], short_date(item["due_date"]),
            item.get("expected_delivery") or item.get("milestone"),
            item.get("result") or item.get("weekly_progress") or item.get("after_impact"),
            item.get("next_step"), short_date(item.get("next_due_date")),
        )
        cells = []
        for index, value in enumerate(values):
            attributes = ""
            if index == 1:
                attributes = f' class="tm-category tm-palette-{lane}"'
            elif index == 3 and value in STATUSES:
                status = value.lower().replace(" ", "-")
                attributes = f' class="tm-status-{status}"'
            cells.append(f"<td{attributes}>{escape(str(value or '—'))}</td>")
        rows.append("<tr>" + "".join(cells) + "</tr>")
    heading = "".join(f'<th scope="col">{label}</th>' for label in headers)
    return f'<table class="tm-week-table"><thead><tr>{heading}</tr></thead><tbody>{"".join(rows)}</tbody></table>'


COPY_WEEK_SCRIPT = r"""<script>
(() => {
    if (document.documentElement.dataset.tmWeekImageBound) return;
    document.documentElement.dataset.tmWeekImageBound = "true";
    let downloadUrl;

    const wrapText = (text, context, width) => {
        const lines = [];
        for (const paragraph of text.trim().split(/\r?\n/)) {
            let line = "";
            for (const word of paragraph.trim().split(/\s+/)) {
                const candidate = line ? line + " " + word : word;
                if (context.measureText(candidate).width <= width) {
                    line = candidate;
                    continue;
                }
                if (line) lines.push(line);
                line = "";
                // A long identifier or URL can exceed an entire column.
                for (const char of word) {
                    if (line && context.measureText(line + char).width > width) {
                        lines.push(line);
                        line = "";
                    }
                    line += char;
                }
            }
            lines.push(line);
        }
        return lines;
    };

    const tablePng = async (table) => {
        const widths = [112, 140, 218, 126, 104, 274, 228, 210, 126];
        const padding = 10;
        const lineHeight = 20;
        const canvas = document.createElement("canvas");
        const context = canvas.getContext("2d");
        if (!context) throw new Error("Canvas unavailable");

        const rows = Array.from(table.rows, row => {
            const cells = Array.from(row.cells, (cell, index) => {
                const style = getComputedStyle(cell);
                const font = (Number(style.fontWeight) >= 600 ? "700" : "400") + " 14px Arial, sans-serif";
                context.font = font;
                return {
                    width: widths[index], font, color: style.color, background: style.backgroundColor,
                    centered: style.textAlign === "center", middle: style.verticalAlign === "middle",
                    lines: style.whiteSpace === "nowrap"
                        ? [cell.textContent.trim().replace(/\s+/g, " ")]
                        : wrapText(cell.textContent, context, widths[index] - 2 * padding),
                };
            });
            return {cells, height: 2 * padding + lineHeight * Math.max(...cells.map(cell => cell.lines.length))};
        });
        const width = 1 + widths.reduce((total, value) => total + value, 0);
        const height = 1 + rows.reduce((total, row) => total + row.height, 0);
        const scale = Math.min(2, 16000 / height, Math.sqrt(24000000 / (width * height)));
        canvas.width = Math.ceil(width * scale);
        canvas.height = Math.ceil(height * scale);
        context.scale(scale, scale);
        context.fillStyle = "#fff";
        context.fillRect(0, 0, width, height);
        context.textBaseline = "middle";
        context.strokeStyle = "#d5e1f0";
        let y = 0.5;
        for (const row of rows) {
            let x = 0.5;
            for (const cell of row.cells) {
                context.fillStyle = cell.background;
                context.fillRect(x, y, cell.width, row.height);
                context.strokeRect(x, y, cell.width, row.height);
                context.fillStyle = cell.color;
                context.font = cell.font;
                context.textAlign = cell.centered ? "center" : "left";
                const textX = x + (cell.centered ? cell.width / 2 : padding);
                const textTop = y + (cell.middle ? (row.height - lineHeight * cell.lines.length) / 2 : padding);
                cell.lines.forEach((line, index) => {
                    context.fillText(line, textX, textTop + lineHeight * (index + 0.5));
                });
                x += cell.width;
            }
            y += row.height;
        }
        return new Promise((resolve, reject) => canvas.toBlob(
            blob => blob ? resolve(blob) : reject(new Error("PNG generation failed")), "image/png"
        ));
    };

    document.addEventListener("click", async event => {
        const button = event.target.closest?.(".tm-copy-table");
        if (!button || button.disabled) return;
        const list = button.closest(".tm-week-list");
        const feedback = list.querySelector("[role=status]");
        if (downloadUrl) {
            URL.revokeObjectURL(downloadUrl);
            downloadUrl = undefined;
        }
        button.disabled = true;
        feedback.textContent = "Preparing image…";
        const image = tablePng(list.querySelector("table"));
        try {
            await navigator.clipboard.write([new ClipboardItem({"image/png": image})]);
            feedback.textContent = "Weekly table copied as an image.";
        } catch {
            try {
                const download = document.createElement("a");
                downloadUrl = URL.createObjectURL(await image);
                download.href = downloadUrl;
                download.download = "weekly-activity-table.png";
                download.textContent = "Download PNG";
                feedback.replaceChildren("Clipboard unavailable. ", download);
            } catch {
                feedback.textContent = "Couldn't generate the weekly table image. Try again.";
            }
        } finally {
            button.disabled = false;
        }
    });
})();
</script>"""


def _weekly_list(plan):
    import streamlit as st
    if not active_items(plan):
        st.info("No activities planned for this week.")
        return
    st.html(
        '<div class="tm-week-list"><div class="tm-list-toolbar">'
        '<strong>All items for the selected week</strong>'
        '<button type="button" class="tm-copy-table">Copy weekly table as image</button>'
        '<span role="status"></span></div><div class="tm-table-scroll">'
        + weekly_list_html(plan) + '</div></div>',
    )
    # The script is fixed; saved activity text is escaped and rendered separately.
    st.html(COPY_WEEK_SCRIPT, unsafe_allow_javascript=True)


CSS = """<style>
.tm-intro{color:#52657e;margin:0 0 20px}.tm-state{font-size:14px;color:#47658b;background:#eaf2ff;border-radius:12px;padding:8px 12px;display:inline-block}
.tm-kpis{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:12px;margin:12px 0 22px}.tm-kpi{border:1px solid #dae4f1;background:#f8fbff;border-radius:12px;padding:14px 18px;min-height:88px;box-sizing:border-box}.tm-kpi strong{display:block;color:#163d72;font-size:25px;line-height:1.4}.tm-kpi span{font-size:14px;color:#536780}
.tm-head{font-size:14px;font-weight:650;text-align:center;color:#284667;padding:9px 0}.tm-head small{display:block;font-size:13px;font-weight:400}.tm-lane{font-size:16px;font-weight:700;padding:20px 0 0 4px;color:#203f69}.tm-sub{color:#61748c;font-size:14px}.tm-card{border:1px solid #d9e4f2;border-radius:12px;padding:18px 20px;margin:12px 0;background:white}.tm-card h3{font-size:19px;margin:0 0 8px}.tm-card p{margin:5px 0;line-height:1.5}.tm-badge{font-size:13px;background:#eaf2ff;padding:5px 9px;border-radius:7px;color:#23599c}.tm-project-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:16px;margin-top:14px}.tm-project-grid div{border-left:2px solid #dce7f6;padding-left:12px;overflow-wrap:anywhere}.tm-project-grid small{display:block;color:#5c718d;font-size:14px;margin-bottom:5px}
:is(.tm-palette-smt,div[class*="st-key-tm_cell_smt_"]){--tm-accent:#2563b9;--tm-ink:#17417f;--tm-card:#d6e9ff;--tm-tint:#f0f7ff}
:is(.tm-palette-assembly,div[class*="st-key-tm_cell_assembly_"]){--tm-accent:#00836f;--tm-ink:#065b4e;--tm-card:#cbeee6;--tm-tint:#eefaf7}
:is(.tm-palette-projects,div[class*="st-key-tm_cell_projects_"]){--tm-accent:#7844bc;--tm-ink:#542981;--tm-card:#eadcff;--tm-tint:#f7f1ff}
:is(.tm-palette-others,div[class*="st-key-tm_cell_others_"]){--tm-accent:#b96817;--tm-ink:#793e09;--tm-card:#ffe3bc;--tm-tint:#fff7ec}
:is(.tm-palette-cross,div[class*="st-key-tm_cell_cross_"]){--tm-accent:#526a88;--tm-ink:#344b68;--tm-card:#e1e9f3;--tm-tint:#f3f6fa}
.tm-lane{color:var(--tm-ink);background:var(--tm-card);border-left:4px solid var(--tm-accent);padding:12px 8px;border-radius:8px;margin-top:4px;overflow-wrap:anywhere}
div[class*="st-key-tm_cell_"]{overflow:hidden;background:var(--tm-tint);border-color:var(--tm-card)}
div[class*="st-key-tm_cell_"] [data-testid="stVerticalBlock"]{gap:6px}
div[class*="st-key-tm_cell_"] button{min-height:54px;padding:6px 8px;border-radius:7px;text-align:left;justify-content:flex-start;background:var(--tm-card);border:1px solid var(--tm-card);border-left:3px solid var(--tm-accent);color:var(--tm-ink)}
div[class*="st-key-tm_cell_"] button:hover{border-color:var(--tm-accent);color:var(--tm-ink)}
div[class*="st-key-tm_cell_"] button p{color:inherit;white-space:normal;overflow:hidden;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;line-height:18px;font-size:14px;max-width:100%}
div[class*="st-key-tm_add_"] button{min-height:34px;background:transparent;border:1px dashed var(--tm-accent);color:var(--tm-ink)}
div[class*="st-key-tm_add_"] button p{font-size:13px;white-space:nowrap;display:block}
.tm-week-list{background:#fff;border:1px solid #d5e1f0;border-radius:10px;padding:12px}
.tm-list-toolbar{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:12px;color:#203f69}
.tm-list-toolbar strong{margin-right:auto}.tm-list-toolbar [role="status"]{font-size:13px;color:#176047}
.st-key-tm_week_view [data-variant="segmented_control"]{min-height:36px;background:#f5f9ff;border-color:#cbd9ea;color:#071b38}
.st-key-tm_week_view [data-variant="segmented_control"][aria-checked="true"]{background:#0064ff;border-color:#0064ff;color:#fff}
.st-key-tm_week_view [data-variant="segmented_control"] p{color:inherit}
.tm-copy-table{border:1px solid #2463b5;background:#2463b5;color:#fff;border-radius:7px;padding:7px 12px;font:inherit;cursor:pointer}
.tm-copy-table:hover{background:#174a8d}.tm-copy-table:focus-visible{outline:2px solid #174a8d;outline-offset:3px}
.tm-table-scroll{overflow-x:auto}
.tm-week-table{border-collapse:collapse;min-width:880px;width:100%;font-size:14px;color:#1f3652}
.tm-week-table th,.tm-week-table td{padding:8px;text-align:left;vertical-align:top;border:1px solid #d5e1f0}
.tm-week-table th{background:#e6effa;white-space:nowrap}
.tm-week-table td{overflow-wrap:anywhere;max-width:320px;white-space:pre-line}
.tm-week-table th,.tm-week-table td:is(:nth-child(1),:nth-child(2),:nth-child(5)){text-align:center;vertical-align:middle;white-space:nowrap}
.tm-week-table :is(th,td):nth-child(1){min-width:112px}
.tm-week-table :is(th,td):nth-child(2){min-width:140px}
.tm-week-table :is(th,td):nth-child(4){min-width:126px;white-space:nowrap}
.tm-week-table :is(th,td):nth-child(5){min-width:104px}
.tm-week-table th:nth-child(9){min-width:126px}
.tm-week-table td.tm-category{background:var(--tm-tint);color:var(--tm-ink);font-weight:650}
.tm-week-table td[class^="tm-status-"]{font-weight:650}
.tm-week-table td.tm-status-completed{background:#dcf4e5;color:#216043}
.tm-week-table td.tm-status-pending{background:#fff0d1;color:#754810}
.tm-week-table td.tm-status-in-progress{background:#e2efff;color:#174d92}
.tm-week-table td.tm-status-partial{background:#f1e6ff;color:#633794}
@media(max-width:800px){.tm-kpis{grid-template-columns:repeat(2,minmax(0,1fr))}.tm-project-grid{grid-template-columns:1fr}}
</style>"""


def _notify(message):
    import streamlit as st
    st.session_state["tm_notice"] = message


def _open_editor(item=None, area="SMT", kind="Activity", day=None, revision=0):
    import streamlit as st
    st.session_state["tm_editor"] = {"id": item["id"] if item else None, "area": area,
                                     "kind": kind, "day": (day or today()).isoformat(),
                                     "token": uuid4().hex, "revision": revision}


def _error(exc):
    import streamlit as st
    st.error(str(exc))


def _dismiss_editor():
    import streamlit as st
    st.session_state.pop("tm_editor", None)


def _item_editor(store, start, plan):
    import streamlit as st
    settings = st.session_state["tm_editor"]
    old = next((i for i in plan["items"] if i["id"] == settings["id"]), {})
    token = f"tm_form_{settings['token']}"

    @st.dialog("Activity details", width="large", on_dismiss=_dismiss_editor)
    def dialog():
        locked = plan["state"] == "Closed"
        if locked:
            st.info("This week is closed. Reopen it to edit this activity.")
        if old.get("source_week"):
            st.caption(f"Carried from {week_label(old['source_week'])} · Original due: {short_date(old['original_due_date'])}")
            if old.get("previous_result"):
                st.info("Previous result: " + old["previous_result"])
        original_kind = old.get("kind", settings["kind"])
        kinds = KINDS if original_kind == "Improvement" else KINDS[:-1]
        kind = st.selectbox("Activity type", kinds, index=kinds.index(original_kind),
                            format_func=kind_label, key=token+"kind", disabled=locked)
        with st.form(token, border=False):
            title = st.text_input("Activity / milestone", value=old.get("title", ""), max_chars=160, disabled=locked)
            a, b, c = st.columns(3)
            area = a.selectbox("Area", AREAS, index=AREAS.index(old.get("area", settings["area"])), disabled=locked)
            origin = b.selectbox("Origin", ORIGINS, index=ORIGINS.index(old.get("origin", "Planned")), disabled=locked)
            status = c.selectbox("Weekly status", STATUSES, index=STATUSES.index(old.get("status", "Pending")), disabled=locked)
            a, b = st.columns(2)
            scheduled = a.date_input("Planned day", value=as_date(old.get("scheduled_date", settings["day"])), min_value=start, max_value=start+timedelta(days=6), format="DD/MM/YYYY", disabled=locked)
            due = b.date_input("Current due date", value=as_date(old.get("due_date", scheduled)), format="DD/MM/YYYY", disabled=locked)
            if old:
                st.caption("Original due date: " + short_date(old["original_due_date"]))
            delivery = st.text_area("Expected delivery", value=old.get("expected_delivery", ""), disabled=locked)
            extra = {}
            if kind == "Project":
                st.markdown("#### Project progress")
                extra["project_stage"] = st.text_input("Current stage", value=old.get("project_stage", ""), disabled=locked)
                extra["milestone"] = st.text_input("Weekly milestone", value=old.get("milestone", ""), disabled=locked)
                a, b = st.columns(2)
                extra["project_state"] = a.selectbox("Project situation", PROJECT_STATES, index=PROJECT_STATES.index(old.get("project_state", "On track")), disabled=locked)
                extra["progress"] = b.number_input("Overall project progress (%)", min_value=0, max_value=100, value=int(old.get("progress", 0)), disabled=locked)
                extra["weekly_progress"] = st.text_area("Progress recorded this week", value=old.get("weekly_progress", ""), disabled=locked)
            if kind == "Improvement":
                st.markdown("#### Process improvement")
                extra["indicator"] = st.text_input("Indicator", value=old.get("indicator", ""), disabled=locked)
                a, b = st.columns(2)
                extra["baseline"] = a.text_input("Before / baseline", value=old.get("baseline", ""), disabled=locked)
                extra["after_impact"] = b.text_input("After / impact", value=old.get("after_impact", ""), disabled=locked)
                a, b = st.columns(2)
                extra["implementation_date"] = a.date_input("Implementation date", value=as_date(old["implementation_date"]) if old.get("implementation_date") else None, disabled=locked)
                extra["validation_date"] = b.date_input("Validation date", value=as_date(old["validation_date"]) if old.get("validation_date") else None, disabled=locked)
                extra["validation_state"] = st.selectbox("Validation status", VALIDATION_STATES, index=VALIDATION_STATES.index(old.get("validation_state", "To validate")), disabled=locked)
                extra["validation_evidence"] = st.text_area("Validation evidence / next check", value=old.get("validation_evidence", ""), disabled=locked)
            st.markdown("#### Outcome and follow-up")
            result = st.text_area("Actual result", value=old.get("result", ""), disabled=locked)
            evidence = st.text_input("Evidence / reference", value=old.get("evidence", ""), disabled=locked)
            next_step = st.text_area("Blocker / next step", value=old.get("next_step", ""), disabled=locked)
            next_due = st.date_input("New due date / next step due", value=as_date(old["next_due_date"]) if old.get("next_due_date") else None, disabled=locked)
            save = st.form_submit_button("Save activity", type="primary", disabled=locked)
        if save:
            try:
                store.save_item(start, dict(kind=kind, area=area, title=title, origin=origin, status=status,
                    scheduled_date=scheduled, due_date=due, expected_delivery=delivery, result=result,
                    evidence=evidence, next_step=next_step, next_due_date=next_due, **extra),
                    settings["revision"], old.get("id"))
                st.session_state.pop("tm_editor", None)
                _notify("Activity saved.")
                st.rerun()
            except (ValueError, RuntimeError, PermissionError) as exc:
                _error(exc)
        a, b = st.columns(2)
        if a.button("Close details", key=token+"close"):
            st.session_state.pop("tm_editor", None)
            st.rerun()
        if old and not locked and b.button("Archive activity", key=token+"archive"):
            try:
                store.archive(start, old["id"], settings["revision"])
                st.session_state.pop("tm_editor", None)
                _notify("Activity archived. You can restore it from Archived activities.")
                st.rerun()
            except (ValueError, RuntimeError) as exc:
                _error(exc)
    dialog()


def _calendar(rows, start, plan):
    import streamlit as st
    head = st.columns([1.05] + [1]*7, gap="small")
    head[0].markdown('<div class="tm-head">Area</div>', unsafe_allow_html=True)
    for i, col in enumerate(head[1:]):
        day = start + timedelta(days=i)
        col.markdown(f'<div class="tm-head">{("Mon","Tue","Wed","Thu","Fri","Sat","Sun")[i]}<small>{short_date(day)}</small></div>', unsafe_allow_html=True)
    for lane, (label, kind, area) in CALENDAR_LANES.items():
        lane_rows = [r for r in rows if item_lane(r) == lane]
        if lane == "cross" and not lane_rows:
            continue
        counts = Counter(r["scheduled_date"] for r in lane_rows)
        height = max(128, 65 + max(counts.values(), default=0)*64)
        columns = st.columns([1.05] + [1]*7, gap="small")
        columns[0].markdown(f'<div class="tm-lane tm-palette-{lane}">{label}</div>', unsafe_allow_html=True)
        for i, column in enumerate(columns[1:]):
            day = start + timedelta(days=i)
            with column.container(border=True, height=height, key=f"tm_cell_{lane}_{day}"):
                for item in sorted([r for r in lane_rows if r["scheduled_date"]==day.isoformat()], key=lambda r:r["title"]):
                    if st.button(f"{ICONS[item['status']]} {item['title']}", key=f"tm_cal_edit_{item['id']}", help=f"{item['status']} · {item['area']} · {item['title']}", width="stretch"):
                        _open_editor(item, day=day, revision=plan["revision"])
                        st.rerun()
                if plan["state"] != "Closed" and st.button("+ Add", key=f"tm_add_{lane}_{day}", help=f"Add {kind_label(kind).lower()} · {short_date(day)}", width="stretch"):
                    _open_editor(area=area, kind=kind, day=day, revision=plan["revision"])
                    st.rerun()


def _detail_cards(rows, plan):
    import streamlit as st
    if not rows:
        st.info("No activities in this view. Add one from the calendar or New activity.")
    for item in sorted(rows, key=lambda r:(r["scheduled_date"],r["title"])):
        title = escape(item["title"])
        details = ""
        if item["kind"] == "Project":
            details = '<div class="tm-project-grid">' + "".join(f"<div><small>{label}</small>{escape(str(value or '—'))}</div>" for label, value in (("Weekly milestone", item.get("milestone")), ("Progress recorded", item.get("weekly_progress")), ("Next step", item.get("next_step")))) + '</div>'
        if item["kind"] == "Improvement":
            details = '<div class="tm-project-grid">' + "".join(f"<div><small>{label}</small>{escape(str(value or '—'))}</div>" for label, value in (("Before",item.get("baseline")),("After / impact",item.get("after_impact")),("Validation",item.get("validation_state")))) + '</div>'
        st.markdown(f'<div class="tm-card"><h3>{title}</h3><span class="tm-badge">{escape(item["status"])}</span> <span class="tm-sub">{escape(item["area"])} · {escape(item["origin"])} · Planned {short_date(item["scheduled_date"])} · Due {short_date(item["due_date"])}</span><p><b>Expected:</b> {escape(item.get("expected_delivery") or "—")}</p><p><b>Result:</b> {escape(item.get("result") or "Not recorded")}</p>{details}</div>', unsafe_allow_html=True)
        a,b = st.columns([1,5])
        if a.button("View / edit", key="tm_edit_"+item["id"], width="stretch"):
            _open_editor(item, day=as_date(item["scheduled_date"]), revision=plan["revision"])
            st.rerun()
        if item["kind"] == "Project":
            b.progress(item.get("progress",0)/100, text=f"{item.get('project_state','On track')} · {item.get('progress',0)}% overall project progress")


def _review(store, start, plan):
    import streamlit as st
    import pandas as pd
    locked = plan["state"] == "Closed"
    fields = plan.get("review", {})
    st.markdown("#### Weekly outcome")
    st.caption("Record what was delivered, explain gaps and define next steps. Closing preserves this week's results.")
    with st.form(f"tm_review_{start}_{plan['revision']}"):
        summary = st.text_area("Weekly summary", fields.get("summary", ""), disabled=locked)
        wins = st.text_area("Achievements and improvements", fields.get("wins", ""), disabled=locked)
        risks = st.text_area("Risks / blockers", fields.get("risks", ""), disabled=locked)
        priorities = st.text_area("Next week priorities", fields.get("priorities", ""), disabled=locked)
        a,b = st.columns(2)
        save = a.form_submit_button("Save review", disabled=locked)
        close = b.form_submit_button("Close week", type="primary", disabled=locked)
    if save or close:
        try:
            store.review(start, dict(summary=summary,wins=wins,risks=risks,priorities=priorities), plan["revision"], close=close)
            _notify("Week closed. Open activities remain in its history." if close else "Weekly review saved.")
            st.rerun()
        except (ValueError, RuntimeError) as exc:
            _error(exc)
    if locked and st.button("Reopen week", key="tm_reopen"):
        try:
            store.reopen(start, plan["revision"])
            _notify("Week reopened. The previous closed revision is retained in history.")
            st.rerun()
        except (ValueError,RuntimeError) as exc:
            _error(exc)
    pending = [r for r in active_items(plan) if r["status"] != "Completed"]
    st.markdown("#### Open items and carryover")
    if not pending:
        st.success("No open activities in this week.")
        return
    st.caption("Partial and pending work stays in this week's report. Carryover creates next week's commitment and preserves the original deadline.")
    next_week = start + timedelta(days=7)
    target_day = st.date_input("Destination week", value=next_week, min_value=next_week, key=f"tm_destination_{start}")
    target = monday(target_day)
    st.caption("Destination: " + week_label(target))
    table = []
    for item in pending:
        suggested = as_date(item["next_due_date"]) if item.get("next_due_date") and monday(item["next_due_date"])==target else target+timedelta(days=as_date(item["scheduled_date"]).weekday())
        table.append({"Carry":True,"Activity":item["title"],"Status":item["status"],"Original due":short_date(item["original_due_date"]),"Next step":item.get("next_step", ""),"New due date":suggested})
    edited = st.data_editor(pd.DataFrame(table), hide_index=True, width="stretch", key=f"tm_carry_{start}_{target}_{plan['revision']}",
        disabled=["Activity","Status","Original due"], column_config={"Carry":st.column_config.CheckboxColumn("Carry"),"New due date":st.column_config.DateColumn("New due date",format="DD-MMM-YYYY",min_value=target,max_value=target+timedelta(days=6))})
    if st.button("Carry selected items forward", type="primary", key="tm_carry_forward"):
        try:
            ids, updates = [], {}
            for item, row in zip(pending, edited.to_dict("records")):
                if row["Carry"]:
                    ids.append(item["id"])
                    updates[item["id"]] = {"next_due_date":row["New due date"],"next_step":row["Next step"]}
            if not ids:
                st.warning("Select at least one open activity.")
            else:
                added = store.carry_forward(start,target,ids,updates,source_revision=plan["revision"])
                st.success(f"{added} activities added to {week_label(target)}. Existing carryovers were skipped.")
        except (ValueError,RuntimeError) as exc:
            _error(exc)


def render(store=None):
    import streamlit as st
    try:
        store = store or PlanStore(st.session_state)
    except (ValueError, PermissionError) as exc:
        _error(exc)
        return
    st.markdown(CSS, unsafe_allow_html=True)
    st.markdown("## Time Management")
    st.markdown('<p class="tm-intro">Plan your week, track projects and record results.</p>', unsafe_allow_html=True)
    owner_key = store.person[:12]
    selector = "tm_selected_week_"+owner_key
    start = monday(st.session_state.get(selector, today()))
    if st.session_state.get("tm_context") != (store.owner,start.isoformat()):
        st.session_state.pop("tm_editor",None)
        st.session_state["tm_context"] = (store.owner,start.isoformat())
    controls = st.columns([1.2,3.5,1.2,1.7,1.7,2], gap="small")
    if controls[0].button("Previous", key="tm_previous", width="stretch"):
        st.session_state[selector] = start-timedelta(days=7)
        st.rerun()
    weeks = [start+timedelta(days=7*i) for i in range(-26,53)]
    picked = controls[1].selectbox("Week", weeks, index=26, format_func=week_label, label_visibility="collapsed", key=f"tm_week_pick_{owner_key}_{start}")
    if picked != start:
        st.session_state[selector] = picked
        st.rerun()
    if controls[2].button("Next", key="tm_next", width="stretch"):
        st.session_state[selector] = start+timedelta(days=7)
        st.rerun()
    if controls[3].button("This week", key="tm_today", width="stretch"):
        st.session_state[selector] = monday(today())
        st.rerun()
    if controls[4].button("Reload week", key="tm_reload", width="stretch"):
        st.session_state.pop("tm_editor",None)
        st.rerun()
    try:
        plan = store.load(start)
    except Exception:
        st.error("Your weekly plan could not be loaded. Your saved data has not been replaced. Try Reload week.")
        return
    locked = plan["state"] == "Closed"
    if controls[5].button("+ New activity",type="primary",key="tm_new_activity",width="stretch",disabled=locked):
        _open_editor(day=max(start,min(today(),start+timedelta(days=6))),revision=plan["revision"])
        st.rerun()
    if st.session_state.get("tm_notice"):
        st.success(st.session_state.pop("tm_notice"))
    st.markdown(f'<span class="tm-state">{escape(week_label(start))} · {plan["state"]}</span>',unsafe_allow_html=True)
    stat = metrics(plan)
    rate = f"{stat['completion']:.0%}" if stat["completion"] is not None else "—"
    cards = [(stat["planned"],"Planned activities"),(stat["completed"],"Completed from plan"),(stat["open"],"Open from plan"),(stat["extra"],"Extra activities"),(rate,"Plan completion")]
    st.markdown('<div class="tm-kpis">'+''.join(f'<div class="tm-kpi"><strong>{value}</strong><span>{label}</span></div>' for value,label in cards)+'</div>',unsafe_allow_html=True)
    st.caption("Plan completion covers planned activities, including new items in Others.")
    view_control, filter_control = st.columns([1, 3], vertical_alignment="bottom")
    view = view_control.segmented_control("View", ("Calendar", "List"), default="Calendar",
                                          required=True, key="tm_week_view")
    pending_only = filter_control.toggle("Open items only", key="tm_pending_only",
                                         disabled=view == "List")
    visible = [r for r in active_items(plan) if view == "List" or not pending_only or r["status"] != "Completed"]
    if view == "List":
        _weekly_list(plan)
    else:
        st.caption("Click an item to record results or select + Add to plan that day.")
        _calendar(visible, start, plan)
    tabs = st.tabs(["Activities","Projects","Others","Weekly review"],
                   key=f"tm_detail_tabs_{owner_key}_{start}", on_change="rerun")
    with tabs[0]:
        _detail_cards([r for r in visible if r["kind"]=="Activity"],plan)
    with tabs[1]:
        _detail_cards([r for r in visible if r["kind"]=="Project"],plan)
    with tabs[2]:
        _detail_cards([r for r in visible if item_lane(r) == "others"],plan)
    with tabs[3]:
        _review(store,start,plan)
    with st.expander("Reports and history"):
        c1,c2 = st.columns(2)
        slug=f"{start.isocalendar().year}-WK{start.isocalendar().week:02d}"
        c1.download_button("Download weekly report",data=report_html(plan),file_name=f"Time_Management_{slug}.html",mime="text/html",width="stretch")
        c2.download_button("Download activity data",data=report_csv(plan),file_name=f"Time_Management_{slug}.csv",mime="text/csv",width="stretch")
        st.caption("The weekly report opens in your browser and can be printed or saved as PDF.")
        try:
            versions = store.history(start)
            for version in versions:
                st.caption(f"Revision {version['revision']} · {version.get('action','Saved')} · {version.get('updated_at','')}")
        except Exception:
            st.warning("Revision history could not be loaded. The current plan remains available.")
        for item in [r for r in plan["items"] if r.get("archived")]:
            if st.button("Restore: "+item["title"],key="tm_restore_"+item["id"],disabled=locked):
                try:
                    store.archive(start,item["id"],plan["revision"],archived=False)
                    st.rerun()
                except (ValueError,RuntimeError) as exc:
                    _error(exc)
    st.caption("Personal workspace · Saved in Supabase" if store.cloud else "Personal workspace · Local storage (Supabase is not configured)")
    if st.session_state.get("tm_editor"):
        _item_editor(store,start,plan)
