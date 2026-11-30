"""Weekly commitments, closure history, personal isolation and cloud persistence."""
from copy import deepcopy
from datetime import date, timedelta
import json
from pathlib import Path
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import time_management as tm

START = date(2026, 11, 30)
SESSION = {"authenticated": True, "authenticated_user": "Matheus", "auth_role": "admin"}


def activity(title="Review Function Mando", **changes):
    return {"title": title, "kind": "Activity", "area": "Assembly", "origin": "Planned",
            "status": "Partial", "scheduled_date": "2026-12-03", "due_date": "2026-12-03",
            "result": "Grouped failures by model", "next_step": "Confirm line in MES",
            "next_due_date": "2026-12-08", **changes}


def test_iso_weeks_and_monday_sunday_boundaries():
    assert tm.monday("2026-11-29") == date(2026, 11, 23)
    assert tm.week_label(START) == "WK49 (30-Nov ~ 06-Dec) · 2026"
    assert tm.week_label("2027-01-01") == "WK53 (28-Dec ~ 03-Jan) · 2026"
    assert tm.week_label("2027-01-04") == "WK01 (04-Jan ~ 10-Jan) · 2027"


def test_only_authenticated_owner_can_open_store(tmp_path):
    with pytest.raises(PermissionError):
        tm.PlanStore({}, cloud=False, local_root=tmp_path)
    a = tm.PlanStore(SESSION, cloud=False, local_root=tmp_path)
    b = tm.PlanStore({**SESSION, "authenticated_user": "Another user"}, cloud=False, local_root=tmp_path)
    a.save_item(START, activity(), 0)
    assert b.load(START)["items"] == []
    assert a.folder(START) != b.folder(START)
    assert tm.PlanStore({**SESSION,"authenticated_user":"MATHEUS"},cloud=False,local_root=tmp_path).folder(START) == a.folder(START)


def test_plan_completion_excludes_extra_work_and_archived_items():
    plan = tm.blank_plan(START)
    plan["items"] = [tm.clean_item(activity(status="Completed"), START),
                     tm.clean_item(activity(title="Open", status="Pending"), START),
                     tm.clean_item(activity(title="Urgent OQC",origin="Extra",status="Completed"), START)]
    assert tm.metrics(plan) == {"planned":2,"completed":1,"open":1,"extra":1,"completion":.5,"all_open":1}
    plan["items"].append(tm.clean_item(activity(title="Project milestone", kind="Project"), START))
    assert tm.metrics(plan)["planned"] == 2
    plan["items"][1]["archived"] = True
    assert tm.metrics(plan)["completion"] == 1
    assert tm.metrics(tm.blank_plan(START))["completion"] is None


def test_original_deadline_is_immutable_and_dates_are_validated():
    old=tm.clean_item(activity(),START)
    changed=tm.clean_item(activity(due_date="2026-12-05",original_due_date="2099-01-01"),START,old)
    assert changed["original_due_date"] == "2026-12-03"
    assert changed["due_date"] == "2026-12-05"
    for changes in ({"scheduled_date":"2026-12-07"},{"title":" "},{"status":"Bad"},{"progress":101}):
        with pytest.raises(ValueError): tm.clean_item(activity(**changes),START)


def test_stale_saves_cannot_replace_newer_edits(tmp_path):
    store=tm.PlanStore(SESSION,cloud=False,local_root=tmp_path)
    one=store.save_item(START,activity(),0)
    with pytest.raises(ValueError,match="another session"):
        store.save_item(START,activity(title="Stale"),0)
    two=store.save_item(START,activity(title="Updated"),one["revision"],one["items"][0]["id"])
    assert len(two["items"]) == 1 and two["items"][0]["title"] == "Updated"
    assert len(store.history(START)) == 2
    assert store.history(START)[-1]["items"][0]["title"] == "Review Function Mando"


def test_close_reopen_and_archive_preserve_history(tmp_path):
    store=tm.PlanStore(SESSION,cloud=False,local_root=tmp_path)
    one=store.save_item(START,activity(),0)
    closed=store.review(START,{"summary":"Partial completion","priorities":"Complete MES analysis"},1,close=True)
    assert closed["state"] == "Closed" and closed["closing_metrics"]["open"] == 1
    with pytest.raises(ValueError,match="closed"):
        store.save_item(START,activity(),2)
    reopened=store.reopen(START,2)
    archived=store.archive(START,one["items"][0]["id"],reopened["revision"])
    assert tm.active_items(archived) == []
    restored=store.archive(START,one["items"][0]["id"],archived["revision"],False)
    assert len(tm.active_items(restored)) == 1
    assert any(r["state"]=="Closed" and r["review"]["summary"]=="Partial completion" for r in store.history(START))


def test_carryover_keeps_source_results_and_original_due_date_without_duplicates(tmp_path):
    store=tm.PlanStore(SESSION,cloud=False,local_root=tmp_path)
    old=store.save_item(START,activity(),0)
    item=old["items"][0]
    closed=store.review(START,{"summary":"To be continued"},1,close=True)
    target=START+timedelta(days=7)
    assert store.carry_forward(START,target,[item["id"]],source_revision=closed["revision"]) == 1
    assert store.carry_forward(START,target,[item["id"]],source_revision=closed["revision"]) == 0
    assert store.load(START) == closed
    carried=store.load(target)["items"][0]
    assert carried["original_due_date"]=="2026-12-03" and carried["due_date"]=="2026-12-08"
    assert carried["status"]=="Pending" and carried["result"]==""
    assert carried["previous_result"]=="Grouped failures by model" and carried["source_week"]==START.isoformat()
    assert carried["root_id"]==item["root_id"]
    # A repeated root cannot enter the destination through another source week.
    assert store.carry_forward(START,target,[item["id"]]) == 0


def test_carryover_rejects_invalid_destination_completed_items_and_stale_source(tmp_path):
    store=tm.PlanStore(SESSION,cloud=False,local_root=tmp_path)
    old=store.save_item(START,activity(status="Completed"),0)
    with pytest.raises(ValueError): store.carry_forward(START,START,[old["items"][0]["id"]])
    with pytest.raises(ValueError): store.carry_forward(START,START+timedelta(days=7),[old["items"][0]["id"]])
    updated=store.save_item(START,activity(),1,old["items"][0]["id"])
    with pytest.raises(ValueError,match="source week changed"):
        store.carry_forward(START,START+timedelta(days=7),[old["items"][0]["id"]],source_revision=1)
    with pytest.raises(ValueError,match="destination week"):
        store.carry_forward(START,START+timedelta(days=7),[old["items"][0]["id"]],{old["items"][0]["id"]:{"next_due_date":"2027-01-01"}})


def test_cloud_revisions_are_atomic_private_and_persist_across_store_instances(tmp_path):
    blobs={}
    class FakeStorage:
        def list(self,prefix,options):
            names=[{"name":k[len(prefix)+1:]} for k in blobs if k.startswith(prefix+"/") and "/" not in k[len(prefix)+1:]]
            return names[options["offset"]:options["offset"]+options["limit"]]
    fake=FakeStorage()
    def upload(path,data,*,upsert):
        assert upsert is False
        assert path.startswith("time-management/")
        if path in blobs: raise RuntimeError("409 duplicate object")
        blobs[path]=data
    with patch("tools.supabase_store._storage",return_value=(fake,{})),patch("tools.supabase_store._remote_object_path",side_effect=lambda p:p),patch("tools.supabase_store._download_with_retry",side_effect=lambda s,p:blobs[p]),patch("tools.supabase_store.upload_bytes",side_effect=upload):
        store=tm.PlanStore(SESSION,cloud=True,local_root=tmp_path)
        original=store.load(START)
        saved=store.save_item(START,activity(),0)
        assert tm.PlanStore(SESSION,cloud=True,local_root=tmp_path).load(START)==saved
        assert not list(tmp_path.iterdir())
        # Simulate an inter-process race: both have observed revision zero.
        with patch.object(store,"load",return_value=deepcopy(original)):
            with pytest.raises(RuntimeError,match="not confirmed"):
                store.save_item(START,activity(title="Racing write"),0)
        assert len(blobs)==1 and store.load(START)==saved
        with patch("tools.supabase_store.upload_bytes",side_effect=RuntimeError("network failed")):
            with pytest.raises(RuntimeError): store.save_item(START,activity(),1)
        assert not list(tmp_path.iterdir())


def test_reports_escape_markup_and_csv_formula_injection(tmp_path):
    store=tm.PlanStore(SESSION,cloud=False,local_root=tmp_path)
    plan=store.save_item(START,activity(title="=HYPERLINK(test)",result="<script>alert(1)</script>",kind="Project",milestone="Verify MES"),0)
    html=tm.report_html(plan).decode()
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert "Verify MES" in html and "Original due" in html
    assert "'=HYPERLINK(test)" in tm.report_csv(plan).decode("utf-8-sig")


def test_weekly_list_includes_active_items_and_keeps_legacy_improvement_details(tmp_path):
    store = tm.PlanStore(SESSION, cloud=False, local_root=tmp_path)
    legacy = store.save_item(START, activity(title="Legacy improvement", kind="Improvement", baseline="7 scrap boards"), 0)
    other = store.save_item(START, activity(title="Leadership meeting", kind="Other", status="Completed", scheduled_date="2026-11-30"), 1)
    project = store.save_item(START, activity(title="<Review project>", kind="Project", milestone="Check MES", result="", weekly_progress="Pilot complete"), 2)
    archived = store.save_item(START, activity(title="Archived item"), 3)
    plan = store.archive(START, archived["items"][-1]["id"], 4)
    table = tm.weekly_list_html(plan)
    assert table.count(">Others</td>") == 2
    assert table.count("<tr>") == 4
    assert table.index("Leadership meeting") < table.index("Legacy improvement")
    assert "&lt;Review project&gt;" in table and "<Review project>" not in table
    assert "Check MES" in table and "Pilot complete" in table and "Archived item" not in table
    assert tm.metrics(plan)["planned"] == tm.metrics(plan)["completed"] == 1
    assert store.load(START)["items"][0] == legacy["items"][0]
    assert "7 scrap boards" in tm.report_html(plan).decode()


def test_time_management_is_nested_in_about_and_previous_content_is_retained():
    app=(Path(__file__).resolve().parents[1]/"app.py").read_text()
    assert '"About": {"color": "#1D5FBF", "tabs": ["Time Management", "About the portal"]}' in app
    assert 'from tools.time_management import render as render_time_management' in app
    assert 'def about_page()' in app and 'render_cloud_storage_panel()' in app


def test_weekly_list_styles_each_status_without_changing_the_label():
    plan = tm.blank_plan(START)
    plan["items"] = [tm.clean_item(activity(title=status, status=status), START)
                     for status in tm.STATUSES]
    markup = tm.weekly_list_html(plan)
    for status, slug in (("Pending", "pending"), ("In progress", "in-progress"),
                         ("Partial", "partial"), ("Completed", "completed")):
        assert f'<td class="tm-status-{slug}">{status}</td>' in markup


def test_ui_create_activity_save_review_and_reload(tmp_path):
    from streamlit.testing.v1 import AppTest
    script=f'''
import streamlit as st
from tools import time_management as tm
st.session_state["authenticated"]=True
st.session_state["authenticated_user"]="Matheus"
owner=tm.sha256(b"matheus").hexdigest()[:12]
st.session_state.setdefault("tm_selected_week_"+owner,tm.as_date("2026-11-30"))
store=tm.PlanStore(st.session_state,local_root={str(tmp_path)!r},cloud=False)
tm.render(store=store)
'''
    at=AppTest.from_string(script,default_timeout=20).run()
    assert not at.exception
    assert [t.label for t in at.tabs]==["Activities","Projects","Others","Weekly review"]
    at.button(key="tm_new_activity").click().run()
    assert not at.exception
    title=next(w for w in at.text_input if w.label=="Activity / milestone")
    title.set_value("Review FPY")
    next(b for b in at.button if b.label=="Save activity").click().run()
    assert not at.exception and not at.error
    store=tm.PlanStore(SESSION,cloud=False,local_root=tmp_path)
    saved=store.load(START)
    assert len(saved["items"])==1 and saved["items"][0]["title"]=="Review FPY"
    at.button(key="tm_add_others_2026-12-01").click().run()
    assert not at.exception
    kind = next(w for w in at.selectbox if w.label == "Activity type")
    assert kind.value == "Other" and "Improvement" not in kind.options
    assert not any(w.label == "Validation status" for w in at.selectbox)
    next(w for w in at.text_input if w.label == "Activity / milestone").set_value("Staff meeting")
    next(w for w in at.selectbox if w.label == "Weekly status").set_value("Completed")
    next(b for b in at.button if b.label == "Save activity").click().run()
    assert not at.exception and not at.error
    assert [(item["title"], item["kind"]) for item in store.load(START)["items"]] == [
        ("Review FPY", "Activity"), ("Staff meeting", "Other"),
    ]
    at.toggle(key="tm_pending_only").set_value(True).run()
    assert not any("Staff meeting" in b.label for b in at.button)
    view = at.get("button_group")[0]
    assert view.key == "tm_week_view" and view.value == "Calendar"
    view.set_value("List").run()
    assert not at.exception
    assert at.toggle(key="tm_pending_only").disabled
    markup = next(element.proto.body for element in at.get("html") if "tm-week-list" in element.proto.body and "<table" in element.proto.body)
    assert "Copy weekly table as image" in markup and "Review FPY" in markup and "Staff meeting" in markup
    at.get("button_group")[0].set_value("Calendar").run()
    assert not at.exception and not at.toggle(key="tm_pending_only").disabled
    assert at.button(key="tm_add_others_2026-12-01")
    next(b for b in at.button if b.label=="Close week").click().run()
    assert not at.exception and store.load(START)["state"]=="Closed"
    assert at.button(key="tm_new_activity").disabled
    at.button(key="tm_reopen").click().run()
    assert not at.exception and store.load(START)["state"]=="Open"
