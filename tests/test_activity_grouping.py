"""Offline activity group/association tests, using only fictional projects."""
from __future__ import annotations

import asyncio
from collections import deque
from datetime import datetime
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

import activity_monitor as monitor
import safety
import server
from tests.test_v2_2_2_model_lock import _make_watcher_req


class TestActivityGrouping(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.ws = self.root / "workspace"
        self.ws.mkdir()
        self.a = self.ws / "ProjectAlpha"
        self.b = self.ws / "ProjectBeta"
        (self.a / ".git").mkdir(parents=True)
        (self.b / ".git").mkdir(parents=True)
        self.old_workspace = safety.get_default_workspace()
        safety.set_default_workspace(self.ws)
        self.key_a = monitor.activity_group_key("read_file", project_hint=str(self.a))
        self.key_b = monitor.activity_group_key("read_file", project_hint=str(self.b))
        self.assertNotEqual(self.key_a,self.key_b)
        self.addCleanup(safety.set_default_workspace, self.old_workspace)
        patch = mock.patch.multiple(
            monitor, ACTIVITY_JSONL_FILE=self.root / "activity.jsonl",
            ACTIVITY_LOG_FILE=self.root / "activity.log",
            GROUP_NAMES_FILE=self.root / "group_names.json",
            ARCHIVE_DIR=self.root / "archive",
            _EVENTS=deque(maxlen=monitor.MAX_MEMORY_EVENTS),
            _GROUP_REGISTRY={}, _CUSTOM_NAMES={}, _GROUP_SEQ=0, _EVENT_SEQ=0,
            _SNAPSHOT_CACHE={}, _STATE_VERSION=0, _SNAPSHOT_CACHE_VERSION=-1,
            _LAST_ARCHIVE_DAY=datetime.now().date().isoformat(),
        )
        patch.start()
        self.addCleanup(patch.stop)

    def record(self, action, target, *, hint="", hints=None, status="ok", summary="fixture"):
        kwargs = {"project_hint": hint, "status": status, "print_to_terminal": False}
        if hints is not None:
            kwargs["project_hints"] = hints
        return monitor.record_activity(action, target, summary, **kwargs)

    def test_public_workspace_vs_unknown_operations(self):
        general = self.record("run_command", "echo fixture", hint=str(self.ws))
        unknown = self.record("delegate_aistudio_web", "Pro/high", status="error", summary="quota_exceeded")
        self.assertEqual(general["session_id"], "工作区通用")
        self.assertEqual(unknown["session_id"], "未归属 · AI Studio")
        self.assertEqual(unknown["status"], "error")
        self.assertEqual(unknown["summary"], "quota_exceeded")
        self.assertEqual(self.record("batch_read_files", "files")["session_id"], "未归属 · 文件读取")
        self.assertEqual(self.record("wait_background_job", "bg-x")["session_id"], "未归属 · 后台任务")
        self.assertEqual(self.record("run_command", "echo x")["session_id"], "未归属 · 命令")

    def test_history_retains_project_association_without_raw_path(self):
        self.record("delegate_aistudio_web", "Pro/high", hint=str(self.a))
        self.record("delegate_aistudio_followup", "opaque-session", hint=str(self.b))
        self.record("wait_background_job", "bg-fixture", hint=str(self.a))
        # A hot-switch/restart must not recompute project from the opaque target.
        safety.set_default_workspace(self.b)
        with mock.patch.multiple(monitor, _EVENTS=deque(maxlen=300), _GROUP_REGISTRY={}, _GROUP_SEQ=0):
            monitor._load_recent_from_disk()
            self.assertEqual([e["session_id"] for e in monitor._EVENTS],
                             [self.key_a, self.key_b, self.key_a])
        disk = [json.loads(line) for line in monitor.ACTIVITY_JSONL_FILE.read_text().splitlines()]
        self.assertEqual([e["session_id"] for e in disk], [self.key_a, self.key_b, self.key_a])

    def test_multi_project_batch_is_not_assigned_to_first_target(self):
        a_file = self.a / "a.py"
        b_file = self.b / "b.py"
        for action in ("batch_read_files", "batch_run_commands", "wait_background_job"):
            same = self.record(action, str(a_file), hints=[str(a_file), str(self.a / "other.py")])
            cross = self.record(action, str(a_file), hints=[str(a_file), str(b_file)])
            mixed = self.record(action, str(a_file), hints=[str(a_file), str(self.root / "unrelated.py")])
            with self.subTest(action=action):
                self.assertEqual(same["session_id"], self.key_a)
                self.assertEqual(cross["session_id"], "跨项目操作")
                self.assertEqual(mixed["session_id"], "跨范围操作")
                self.assertNotIn(str(b_file), json.dumps(cross, ensure_ascii=False))

    def test_followup_inherits_first_request_project_and_ignores_conflicting_hint(self):
        captured = []
        def capture(action, target, summary, **kwargs):
            captured.append((action, kwargs.get("project_hint")))
        first = _make_watcher_req("/activity/delegate/aistudio-web", {
            "prompt": "offline fixture", "cwd": str(self.a), "keep_session": True,
        })
        with mock.patch.dict(server._AISTUDIO_SESSION_META, clear=True), mock.patch.object(
            server,"ENABLE_DELEGATE",True
        ), mock.patch.object(server,"_is_delegate_authorized",return_value=True), mock.patch.object(
            server,"run_aistudio_web_task",return_value={"ok":True,"session_id":"fake-session","account_id":"fixture"}
        ), mock.patch.object(
            server,"aistudio_followup",return_value={"ok":True,"reason":"completed"}
        ), mock.patch.object(server,"record_activity",side_effect=capture):
            self.assertEqual(asyncio.run(server.activity_delegate_aistudio_web(first)).status_code,200)
            for cwd in (None, str(self.b)):
                payload = {"prompt":"offline followup","session_id":"fake-session"}
                if cwd is not None:
                    payload["cwd"] = cwd
                req = _make_watcher_req("/activity/delegate/aistudio-web/followup",payload)
                self.assertEqual(asyncio.run(server.activity_delegate_aistudio_followup(req)).status_code,200)
            self.assertEqual([p for a,p in captured if a=="delegate_aistudio_followup"], [str(self.a)]*4)

    def test_background_job_groups_and_live_summary_filter(self):
        jobs = {}
        for label, path in (("a", self.a),("b",self.b)):
            jobs["bg-"+label] = {"cwd":str(path),"finished_at":None,"started_at":time.time(),
                                  "command":"echo fixture","stall_seconds":180}
        with mock.patch.dict(server._BG_JOBS,jobs,clear=True), mock.patch.object(
            server,"_refresh_bg_job_output_activity",return_value=0
        ):
            summaries=server._get_running_bg_jobs_summary()
        self.assertEqual({j["job_id"]:j.get("session_id") for j in summaries},
                         {"bg-a":self.key_a,"bg-b":self.key_b})
        selected=monitor.build_live_summary(self.key_a,running_jobs=summaries)
        self.assertEqual(selected["breakdown"]["running_jobs_count"],1)
        unknown=[{"job_id":"bg-unknown","command":"fixture"}]
        selected_unknown=monitor.build_live_summary(self.key_a,running_jobs=unknown)
        self.assertEqual(selected_unknown["breakdown"]["running_jobs_count"],0)

    def test_aliases_and_same_basename_projects_do_not_fake_batch_scope(self):
        alias = self.ws / "alias"
        alias.symlink_to(self.b, target_is_directory=True)
        self.assertEqual(self.record("read_file", str(alias / "demo.py"))["session_id"], self.key_b)
        outside = self.root / "outside"
        outside.mkdir()
        outside_alias = self.ws / "unmapped"
        outside_alias.symlink_to(outside, target_is_directory=True)
        self.assertEqual(self.record("read_file", str(outside_alias / "demo.py"))["session_id"], "未归属 · 文件读取")
        p = self.ws / "another" / self.a.name
        (p / ".git").mkdir(parents=True)
        mixed = self.record("batch_read_files", str(self.a / "a.py"),
                            hints=[str(self.a / "a.py"), str(p / "b.py")])
        self.assertEqual(mixed["session_id"], "跨项目操作")

    def test_background_wait_records_scope_and_terminal_failure_not_as_success(self):
        log = self.root / "fixture-job.log"
        log.write_text("fictional output\n")
        now = time.time()
        jobs = {
            "bg-alpha": {"job_id":"bg-alpha","cwd":str(self.a),"session_id":"default","command":"echo fixture",
                         "started_at":now-1,"finished_at":None,"returncode":None,"log_path":str(log),
                         "stall_seconds":180},
            "bg-beta": {"job_id":"bg-beta","cwd":str(self.b),"session_id":"default","command":"echo fixture",
                        "started_at":now-1,"finished_at":now,"returncode":1,"log_path":str(log),
                        "stall_seconds":180},
        }
        with mock.patch.dict(server._BG_JOBS,jobs,clear=True), mock.patch.object(
            server,"_read_bg_job_output_sync",return_value=("fixture",0,0)
        ), mock.patch.object(server,"_collect_bg_job_notifications",return_value=""):
            out=asyncio.run(server.wait_background_job(job_id="bg-alpha",timeout_seconds=0))
            self.assertIn("running",out)
            progress=monitor._EVENTS[-1]
            self.assertEqual((progress["session_id"],progress["activity_phase"],progress["status"]),
                             (self.key_a,"running","ok"))
            out=asyncio.run(server.wait_background_job(job_ids=["bg-alpha","bg-beta"],timeout_seconds=0))
            self.assertIn("退出码：1",out)
            terminal=monitor._EVENTS[-1]
            self.assertEqual((terminal["session_id"],terminal["activity_phase"],terminal["status"]),
                             ("跨项目操作","failed","error"))
            self.assertIn("失败 1",terminal["summary"])

    def test_aistudio_rotation_keeps_group_and_quota_error_event(self):
        import headless_resume
        records=[]
        def fake_single(**kwargs):
            return ({"ok":False,"reason":"quota_exceeded","submission_state":"rejected"} if kwargs["acct"]=="acct-1"
                    else {"ok":True,"text":"offline result"})
        with mock.patch.object(headless_resume,"_ACTIVITY_HOOK",lambda action,target,summary,**kw: records.append((action,summary,kw))), mock.patch.object(
            headless_resume,"_resolve_aistudio_account_order",return_value=["acct-1","acct-2"]
        ), mock.patch.object(headless_resume,"_is_aistudio_account_exhausted_today",return_value=False), mock.patch.object(
            headless_resume,"_mark_aistudio_account_exhausted_today"
        ), mock.patch.object(headless_resume,"_run_aistudio_web_single",side_effect=fake_single):
            res=headless_resume.run_aistudio_web_task(prompt_text="fixture",project_hint=str(self.a),
                                                      group_key="ProjectAlpha",timeout_seconds=120)
        self.assertTrue(res["ok"])
        self.assertEqual(res["account_id"],"acct-2")
        self.assertGreaterEqual(len(records),3)
        self.assertTrue(all(kw.get("group_key")=="ProjectAlpha" for _,_,kw in records))
        self.assertTrue(any(kw.get("status")=="error" and "配额上限" in summary for _,summary,kw in records))

    def test_compaction_is_only_a_view_of_repeated_running_polls(self):
        import shutil
        import subprocess
        node=shutil.which("node")
        if node is None:
            self.skipTest("Node.js is required for headless monitor JS fixtures")
        html=(Path(__file__).resolve().parent.parent/"static"/"activity.html").read_text()
        start=html.index("    function compactBackgroundPollEvents(")
        end=html.index("    function renderView()",start)
        js=html[start:end]
        # The data is already newest-first. Keep same-job completion/stall/errors,
        # other projects, distinct job sets, and non-poll audit/error messages.
        fixture=[
            {"id":9,"session_id":"A","action":"wait_background_job","target":"bg-a, bg-b","status":"ok","activity_phase":"running"},
            {"id":8,"session_id":"A","action":"wait_background_job","target":"bg-b, bg-a","status":"ok","activity_phase":"running"},
            {"id":7,"session_id":"B","action":"wait_background_job","target":"bg-a, bg-b","status":"ok","activity_phase":"running"},
            {"id":6,"session_id":"A","action":"wait_background_job","target":"bg-a, bg-b","status":"ok","activity_phase":"stalled"},
            {"id":5,"session_id":"A","action":"wait_background_job","target":"bg-a, bg-b","status":"ok","activity_phase":"running"},
            {"id":4,"session_id":"A","action":"wait_background_job","target":"bg-a, bg-b","status":"ok","activity_phase":"finished"},
            {"id":3,"session_id":"A","action":"wait_background_job","target":"bg-a, bg-b","status":"error","activity_phase":"failed"},
            {"id":2,"session_id":"A","action":"delegate_aistudio_web","target":"acct-1","status":"error","summary":"quota"},
            {"id":1,"session_id":"A","action":"wait_background_job","target":"bg-a","status":"ok","activity_phase":"running"},
        ]
        result=subprocess.run([node,"-e",js+"\nconst input="+json.dumps(fixture)+";\n"
                               "const out=compactBackgroundPollEvents(input); "
                               "console.log(JSON.stringify({out,input}));"],capture_output=True,text=True,check=True)
        parsed=json.loads(result.stdout)
        self.assertEqual(parsed["input"],fixture)
        self.assertEqual([e["id"] for e in parsed["out"]],[9,7,6,5,4,3,2,1])
        self.assertEqual(parsed["out"][0]["_pollCount"],2)

    def test_same_basename_has_distinct_project_tabs_and_legacy_history(self):
        same_name_different_root = self.ws / "another" / self.a.name
        (same_name_different_root / ".git").mkdir(parents=True)
        a = self.record("run_command", "echo a", hint=str(self.a))
        b = self.record("run_command", "echo b", hint=str(same_name_different_root))
        self.assertNotEqual(a["session_id"], b["session_id"])
        events, groups, _ = monitor.get_activity_snapshot(only_mutations=False, session_id="all")
        labels = {g["session_id"]: g["session_label"] for g in groups}
        self.assertNotEqual(labels[a["session_id"]], labels[b["session_id"]])
        self.assertTrue(all("ProjectAlpha" in label for label in labels.values()))
        selected, _, _ = monitor.get_activity_snapshot(only_mutations=False, session_id=a["session_id"])
        self.assertEqual([e["summary"] for e in selected], ["fixture"])
        for group in labels:
            self.assertNotIn(str(self.ws), group)
        # A legacy event with the same display name cannot safely be assigned
        # to either canonical root. Retain it separately, not guessed.
        with monitor.ACTIVITY_JSONL_FILE.open("a", encoding="utf-8") as fp:
            fp.write(json.dumps({**a, "id": 99, "session_id": "ProjectAlpha",
                                 "session_label": "ProjectAlpha"})+"\n")
        with mock.patch.multiple(monitor, _EVENTS=deque(maxlen=300), _GROUP_REGISTRY={}, _GROUP_SEQ=0,
                                 _SNAPSHOT_CACHE={}, _SNAPSHOT_CACHE_VERSION=-1):
            monitor._load_recent_from_disk()
            selected, _, _ = monitor.get_activity_snapshot(only_mutations=False, session_id=a["session_id"])
            self.assertEqual([e["id"] for e in selected], [a["id"]])
            selected, _, _ = monitor.get_activity_snapshot(only_mutations=False, session_id=b["session_id"])
            self.assertEqual([e["id"] for e in selected], [b["id"]])
            selected, _, _ = monitor.get_activity_snapshot(only_mutations=False, session_id="ProjectAlpha")
            self.assertEqual([e["id"] for e in selected], [99])
        # The status strip should filter by the same canonical identity.
        jobs={"bg-a":{"cwd":str(self.a),"finished_at":None,"started_at":time.time(),"command":"fixture"},
              "bg-b":{"cwd":str(same_name_different_root),"finished_at":None,"started_at":time.time(),"command":"fixture"}}
        with mock.patch.dict(server._BG_JOBS,jobs,clear=True), mock.patch.object(
            server,"_refresh_bg_job_output_activity",return_value=0
        ):
            summaries=server._get_running_bg_jobs_summary()
        self.assertEqual(monitor.build_live_summary(a["session_id"],running_jobs=summaries)["breakdown"]["running_jobs_count"],1)
        self.assertEqual(monitor.build_live_summary(b["session_id"],running_jobs=summaries)["breakdown"]["running_jobs_count"],1)

    def test_new_stall_after_dashboard_observed_progress_gets_new_event(self):
        import os
        from types import SimpleNamespace

        log=self.root/"job.log"
        log.write_text("first")
        clock={"mono":1000.0,"wall":1_700_000_000.0}
        jid="bg-stall-fixture"
        job={"job_id":jid,"cwd":str(self.a),"session_id":"default","command":"fixture",
             "started_at":clock["wall"]-100,"started_mono":900.0,
             "last_output_mono":900.0,"last_output_size":log.stat().st_size,
             "log_path":str(log),"stall_seconds":30,"finished_at":None,
             "returncode":None,"pid":0,"done_event":asyncio.Event()}
        def read_fake(j, **_):
            return "fixture",server._refresh_bg_job_output_activity(j,clock["mono"]),0
        async def instant_wait(tasks, **_):
            return set(),set(tasks)
        with mock.patch.dict(server._BG_JOBS,{jid:job},clear=True), mock.patch.object(
            server,"time",SimpleNamespace(time=lambda:clock["wall"],monotonic=lambda:clock["mono"])
        ), mock.patch.object(server,"_read_bg_job_output_sync",side_effect=read_fake), mock.patch.object(
            asyncio,"wait",side_effect=instant_wait
        ), mock.patch.object(server,"_sample_proc_cpu_sync",return_value=""), mock.patch.object(
            server,"_collect_bg_job_notifications",return_value=""
        ):
            first=asyncio.run(server.wait_background_job(job_id=jid,timeout_seconds=1))
            self.assertIn("警告",first)
            self.assertEqual([e["activity_phase"] for e in monitor._EVENTS],["stalled"])
            repeated=asyncio.run(server.wait_background_job(job_id=jid,timeout_seconds=1))
            self.assertIn("警告",repeated)
            self.assertEqual([e["activity_phase"] for e in monitor._EVENTS],["stalled"])
            # A separate monitor GET observes progress. No wait call sees idle=0.
            log.write_text("first and new")
            os.utime(log,(clock["wall"],clock["wall"]))
            self.assertEqual(server._get_running_bg_jobs_summary()[0]["idle_seconds"],0)
            clock["mono"]+=70
            clock["wall"]+=70
            second=asyncio.run(server.wait_background_job(job_id=jid,timeout_seconds=1))
            self.assertIn("警告",second)
            self.assertEqual([e["activity_phase"] for e in monitor._EVENTS],["stalled","stalled"])

    def test_unknown_frozen_job_scope_stays_unknown_after_workspace_switch(self):
        jobs=[
            {"cwd":str(self.a),"activity_group":"未归属 · 后台任务","activity_scope":""},
            {"cwd":str(self.b),"activity_group":"未归属 · 后台任务","activity_scope":""},
        ]
        self.assertEqual(server._background_wait_group(jobs),"未归属 · 后台任务")
