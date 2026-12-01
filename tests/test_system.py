import copy
import csv
import io
import json
import unittest
from unittest.mock import patch

from admissions_app.domain import UINT32_MAX, Rules, advance, digest, edit_entity, initial_state, projection, run_complete, sample_dataset, validate
from admissions_app.repository import Conflict, MemoryRepository, MySQLRepository, packed, unpacked
from admissions_app.service import Service
from admissions_app.web import create_app
from admissions_app.core.runner import run_all_batches


class DomainTests(unittest.TestCase):
    def setUp(self):
        self.data, self.rules = sample_dataset(), Rules()

    def test_full_legacy_equivalence_and_last_candidate(self):
        result = run_complete(self.data, self.rules)
        original = run_all_batches(self.data["candidates"], self.data["plans"], self.data["autonomous_ranks"])
        for key in original:
            self.assertEqual(result[key], original[key])
        rows, plans = projection(self.data, self.rules, result)
        c = next(p for p in plans if p["plan_id"] == "3-C")
        self.assertEqual((c["lowest_score"], c["last_id"], c["last_score"], c["last_choice"], c["last_tie"]), (650, "S16", 675, 2, 1))
        events = next(r for r in rows if r["candidate"]["id"] == "S16")["events"]
        accepted = [e for e in events if e["message"].endswith("已录取")]
        self.assertEqual((accepted[-1]["balance_before"], accepted[-1]["balance_after"]), (1, 0))

    def test_batch_resume_and_no_duplicate_transfer(self):
        state = initial_state(self.data)
        frozen = copy.deepcopy(state)
        for _ in range(4):
            state = advance(self.data, self.rules, state)
        self.assertEqual(initial_state(self.data), frozen)
        self.assertEqual(state, run_complete(self.data, self.rules))
        self.assertEqual(len(state["transfers"]), 4)
        with self.assertRaises(ValueError):
            advance(self.data, self.rules, state)

    def test_parameters_and_default_independence(self):
        self.assertEqual(Rules(city_cutoff=492, first_gradient=712).gradient_lines, (712, 672, 632, 592, 552, 512, 492))
        low = run_complete(self.data, Rules(city_cutoff=599, first_gradient=720))
        self.assertNotIn("S20", low["admitted"]["4-D"])  # 计划控制线仍为 600。
        lowered_plan = copy.deepcopy(self.data)
        lowered_plan["plans"]["4-D"]["cutoff"] = 599
        low = run_complete(lowered_plan, Rules(city_cutoff=599, first_gradient=720))
        self.assertIn("S20", low["admitted"]["4-D"])
        self.assertNotIn("S20", run_complete(self.data, self.rules)["admitted"]["4-D"])
        for kwargs in ({"interval": 0}, {"city_cutoff": 721}, {"city_cutoff": True}):
            with self.assertRaises(ValueError):
                Rules(**kwargs)

    def test_dataset_validation_references_and_rank(self):
        changes = [lambda d: d["plans"]["3-A"].update(seats=-1),
                   lambda d: d["senior_schools"]["A"].update(general_batch=4),
                   lambda d: d["candidates"][0].update(junior="missing"),
                   lambda d: d["autonomous_ranks"]["A"].update(S02=1),
                   lambda d: d["plans"].pop("3-A")]
        for change in changes:
            d = copy.deepcopy(self.data)
            change(d)
            with self.assertRaises(ValueError):
                validate(d, self.rules)

    def test_storage_integer_bounds_include_transferred_seats(self):
        candidate = self.data["candidates"][0]
        candidate.update(score=UINT32_MAX, tie=UINT32_MAX)
        plans = self.data["plans"]
        other_seats = sum(plan["seats"] for key, plan in plans.items() if key != "1-B")
        plans["1-B"].update(seats=UINT32_MAX - other_seats, cutoff=UINT32_MAX)
        result = run_complete(self.data, self.rules)
        self.assertIn(("1-B", "3-B", UINT32_MAX - other_seats), result["transfers"])
        for field, match in (("score", "总分"), ("tie", "同分序号")):
            with self.subTest(field=field):
                candidate[field] = UINT32_MAX + 1
                with self.assertRaisesRegex(ValueError, match):
                    validate(self.data, self.rules)
                candidate[field] = UINT32_MAX
        plans["1-B"]["seats"] += 1
        with self.assertRaisesRegex(ValueError, "名额合计"):
            validate(self.data, self.rules)
        plans["1-B"]["seats"] = UINT32_MAX + 1
        with self.assertRaisesRegex(ValueError, "1-B 的名额"):
            validate(self.data, self.rules)

    def test_two_independent_choice_variants(self):
        for cid, expected_count, expected_b in [("S11", 15, ["S07", "S11", "S04"]), ("S12", 16, ["S07", "S12", "S04"])]:
            c = copy.deepcopy(next(c for c in self.data["candidates"] if c["id"] == cid))
            c["choices"][3] = ["B", "A"]
            d = edit_entity(self.data, "candidates", cid, c)
            result = run_complete(d, self.rules)
            self.assertEqual(result["admitted"]["3-B"], expected_b)
            self.assertEqual(sum(map(len, result["admitted"].values())), expected_count)
        self.assertEqual(next(c for c in self.data["candidates"] if c["id"] == "S11")["choices"][3], ["A", "B"])

    def test_checkpoint_codec_and_null_empty_plan(self):
        state = run_complete(self.data, self.rules)
        restored = unpacked(packed(state))
        self.assertEqual(digest(restored), digest(state))
        _, plans = projection(self.data, self.rules, state)
        empty = next(p for p in plans if p["plan_id"] == "1-B")
        self.assertIsNone(empty["lowest_score"])
        self.assertIsNone(empty["last_tie"])

    def test_candidate_number_can_equal_gradient_label(self):
        next(c for c in self.data["candidates"] if c["id"] == "S19")["id"] = "G3"
        rows, _ = projection(self.data, self.rules, run_complete(self.data, self.rules))
        aliased = next(r for r in rows if r["candidate"]["id"] == "G3")
        for event in aliased["events"]:
            parts = event["message"].split()
            if event["plan_id"]:
                self.assertEqual(parts[2], "G3")


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.repo = MemoryRepository()
        self.dataset_id = self.repo.put_dataset(sample_dataset(), "原始输入")
        self.run_id = self.repo.create_run(self.dataset_id, Rules(), {})
        self.service = Service(self.repo)

    def test_save_resume_and_stale_writer(self):
        data, rules, old = self.repo.load(self.run_id)
        state = self.service.execute(self.run_id)
        rows, plans = projection(data, rules, state)
        with self.assertRaises(Conflict):
            self.repo.save_step(self.run_id, 0, state, rows, plans)
        self.service.execute(self.run_id, full=True)
        self.assertEqual(self.repo.run(self.run_id)["admitted_count"], 16)
        self.assertEqual(self.repo.audit(self.run_id)["transfers"], 4)

    def test_save_failure_keeps_checkpoint(self):
        with patch.object(self.repo, "save_step", side_effect=RuntimeError("模拟保存前故障")):
            with self.assertRaises(RuntimeError):
                self.service.execute(self.run_id)
        self.assertEqual(self.repo.load(self.run_id)[2]["completed_batch"], 0)
        self.service.execute(self.run_id, full=True)
        self.assertEqual(self.repo.audit(self.run_id)["completed_batch"], 4)

    def test_immutable_input_and_filtering(self):
        data = self.repo.dataset(self.dataset_id)
        data["candidates"][0]["name"] = "新姓名"
        new_id = self.repo.put_dataset(data, "新版本", self.dataset_id)
        self.assertNotEqual(self.repo.dataset(new_id), self.repo.load(self.run_id)[0])
        self.service.execute(self.run_id, full=True)
        rows, count = self.repo.candidates(self.run_id, {"school": "B", "batch": "3"})
        self.assertEqual([r["candidate_no"] for r in rows], ["S07", "S04", "S13"])
        self.assertEqual(count, 3)
        overview = self.repo.overview(self.run_id)
        self.assertEqual(sum(r["candidate_count"] for r in overview["scores"]), 20)
        self.assertEqual(sum(r["admitted_count"] for r in overview["juniors"]), 16)

    def test_drift_detected_and_historical_write_guard(self):
        self.repo._runs[self.run_id]["plans"][0]["remaining_seats"] += 1
        with self.assertRaises(ValueError):
            self.repo.audit(self.run_id)
        with self.assertRaises(ValueError):
            MySQLRepository("unused", database="admissionsim_scale_150000")

    def test_transaction_rollback_contract(self):
        class Cursor:
            def __enter__(self): return self
            def __exit__(self, *args): return False
        class Connection:
            committed, rolled = False, False
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def start_transaction(self, **kwargs): pass
            def cursor(self, **kwargs): return Cursor()
            def commit(self): self.committed = True
            def rollback(self): self.rolled = True
        repository = MySQLRepository("unused")
        con = Connection()
        with patch.object(repository, "connect", return_value=con):
            with self.assertRaises(RuntimeError):
                with repository.transaction():
                    raise RuntimeError("模拟事务故障")
        self.assertTrue(con.rolled)
        self.assertFalse(con.committed)


class WebTests(unittest.TestCase):
    def setUp(self):
        self.repo = MemoryRepository()
        self.dataset_id = self.repo.put_dataset(sample_dataset(), "样例")
        self.run_id = self.repo.create_run(self.dataset_id, Rules(), {})
        Service(self.repo).execute(self.run_id, full=True)
        self.app = create_app(self.repo, testing=True)
        self.client = self.app.test_client()
        self.client.get("/")

    def token(self):
        with self.client.session_transaction() as s:
            return s["csrf"]

    def test_all_pages_and_trace(self):
        for path in ["/", f"/datasets/{self.dataset_id}", f"/runs/{self.run_id}",
                     f"/runs/{self.run_id}?view=plans", f"/runs/{self.run_id}/candidates/S16",
                     f"/runs/{self.run_id}/transfers"]:
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200, path)
            self.assertIn("内存演示", response.get_data(as_text=True))
        response = self.client.get(f"/runs/{self.run_id}?view=plans").get_data(as_text=True)
        self.assertIn("末位考生", response)

    def test_csrf_and_rule_validation(self):
        self.assertEqual(self.client.post("/datasets/sample").status_code, 400)
        response = self.client.post("/runs", data={"csrf": self.token(), "dataset_id": self.dataset_id, "interval": 0})
        self.assertEqual(response.status_code, 400)

    def upload_dataset(self, data):
        return self.client.post("/datasets/import", data={
            "csrf": self.token(), "file": (io.BytesIO(json.dumps(data).encode()), "input.json")})

    def test_malformed_json_import_rejects_without_new_version_or_run(self):
        base = sample_dataset()
        invalid = [(None, "数据集"), ({"candidates": {}}, "数据集.candidates"),
                   ({"candidates": [None]}, "candidates[0]"),
                   ({"candidates": [{"choices": []}]}, "candidates[0].choices"),
                   ({**base, "plans": {"3-A": []}}, "plans.3-A"),
                   ({**base, "junior_schools": {"J1": False}}, "junior_schools.J1"),
                   ({**base, "autonomous_ranks": {"A": {"S01": "1"}}}, "autonomous_ranks.A.S01")]
        for change, field in [({"choices": {3: "A", 4: []}}, "candidates[0].choices.3"),
                              ({"choices": {3: [False], 4: []}}, "candidates[0].choices.3[0]"),
                              ({"score": True}, "candidates[0].score"),
                              ({"score": 2**40}, "总分")]:
            data = copy.deepcopy(base)
            data["candidates"][0].update(change)
            invalid.append((data, field))
        for data, field in invalid:
            with self.subTest(field=field):
                response = self.upload_dataset(data)
                self.assertEqual(response.status_code, 400)
                self.assertIn(field, response.get_data(as_text=True))
                self.assertEqual(len(self.repo.datasets()), 1)
                self.assertEqual(len(self.repo.runs()), 1)

    def test_import_normalizes_exported_choices_and_legacy_missing_name(self):
        data = sample_dataset()
        del data["candidates"][0]["name"]
        response = self.upload_dataset(data)
        self.assertEqual(response.status_code, 302)
        imported = self.repo.dataset(self.repo.datasets()[0]["dataset_id"])
        self.assertEqual(imported["candidates"][0]["name"], "S01")
        self.assertEqual(imported["candidates"][0]["choices"], data["candidates"][0]["choices"])

    def test_independent_presets_and_candidate_edit(self):
        response = self.client.post("/datasets/sample", data={"csrf": self.token(), "variant": "A"})
        self.assertEqual(response.status_code, 302)
        latest = self.repo.datasets()[0]["dataset_id"]
        self.assertEqual(next(c for c in self.repo.dataset(latest)["candidates"] if c["id"] == "S11")["choices"][3], ["B", "A"])
        response = self.client.post(f"/datasets/{self.dataset_id}", data={"csrf": self.token(), "kind": "candidates", "key": "S01",
                                   "editor": "candidate", "name": "编辑后的虚构姓名", "junior": "J1", "score": 700, "tie": 1,
                                   "choice": "A", "second_choices": "A", "third_choices": "A", "fourth_choices": "D", "label": "修改姓名"})
        self.assertEqual(response.status_code, 302)
        self.assertNotEqual(self.repo.datasets()[0]["dataset_id"], self.dataset_id)

    def save_form(self, dataset_id, kind, **data):
        return self.client.post(f"/datasets/{dataset_id}", data={"csrf": self.token(), "kind": kind, **data})

    def test_school_forms_create_and_maintain_required_general_plan(self):
        for kind, field in (("junior_schools", "学校名称"), ("senior_schools", "统招初始名额")):
            page = self.client.get(f"/datasets/{self.dataset_id}?kind={kind}")
            self.assertIn(field, page.get_data(as_text=True))
        response = self.save_form(self.dataset_id, "junior_schools", editor="school", key="J3", name="新初中")
        self.assertEqual(response.status_code, 302)
        junior_version = self.repo.datasets()[0]["dataset_id"]
        self.assertEqual(self.repo.dataset(junior_version)["junior_schools"]["J3"], "新初中")
        response = self.save_form(junior_version, "senior_schools", editor="school", key="E",
                                  name="新高中", general_batch=4, seats=2)
        self.assertEqual(response.status_code, 302)
        added = self.repo.datasets()[0]["dataset_id"]
        self.assertEqual(self.repo.dataset(added)["plans"]["4-E"], {"seats": 2})
        response = self.save_form(added, "senior_schools", editor="school", key="E", original_key="E",
                                  name="改名高中", general_batch=3)
        self.assertEqual(response.status_code, 302)
        moved = self.repo.datasets()[0]["dataset_id"]
        self.assertEqual(self.repo.dataset(moved)["plans"]["3-E"], {"seats": 2})
        self.assertNotIn("4-E", self.repo.dataset(moved)["plans"])
        response = self.save_form(moved, "senior_schools", editor="school", key="A", operation="delete")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.repo.datasets()[0]["dataset_id"], moved)
        response = self.save_form(moved, "senior_schools", editor="school", key="E", operation="delete")
        self.assertEqual(response.status_code, 302)
        self.assertNotIn("3-E", self.repo.dataset(self.repo.datasets()[0]["dataset_id"])["plans"])
        self.assertNotIn("E", self.repo.load(self.run_id)[0]["senior_schools"])

    def test_plan_form_preserves_fields_on_error_and_accepts_valid_quota(self):
        page = self.client.get(f"/datasets/{self.dataset_id}?kind=plans")
        self.assertIn("指标所属初中", page.get_data(as_text=True))
        form = {"editor": "plan", "batch": 2, "school": "A", "seats": 7, "cutoff": 680}
        response = self.save_form(self.dataset_id, "plans", **form)
        text = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 400)
        self.assertIn("第二批须选择指标所属初中", text)
        self.assertIn('value="7"', text)
        self.assertEqual(len(self.repo.datasets()), 1)
        response = self.save_form(self.dataset_id, "plans", **{**form, "school": "D", "junior": "J1"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(len(self.repo.datasets()), 1)
        response = self.save_form(self.dataset_id, "plans", **{**form, "school": "C", "junior": "J1"})
        self.assertIn("已存在", response.get_data(as_text=True))
        response = self.save_form(self.dataset_id, "plans", editor="plan", batch=1, school="C", seats=7, cutoff=680)
        self.assertEqual(response.status_code, 302)
        added = self.repo.datasets()[0]["dataset_id"]
        self.assertEqual(self.repo.dataset(added)["plans"]["1-C"], {"seats": 7, "cutoff": 680})
        response = self.save_form(added, "plans", editor="plan", key="3-A", seats=2, cutoff="")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.repo.dataset(self.repo.datasets()[0]["dataset_id"])["plans"]["3-A"], {"seats": 2})
        self.assertNotIn("1-C", self.repo.load(self.run_id)[0]["plans"])

    def test_rank_form_checks_school_candidate_and_unique_rank(self):
        page = self.client.get(f"/datasets/{self.dataset_id}?kind=autonomous_ranks")
        text = page.get_data(as_text=True)
        self.assertIn('value="A"', text)
        self.assertNotIn('value="D"', text)
        for key, candidate_id, rank in [("D", "S03", 8), ("A", "unknown", 8), ("A", "S03", 1)]:
            response = self.save_form(self.dataset_id, "autonomous_ranks", editor="rank", key=key,
                                      candidate_id=candidate_id, rank=rank)
            self.assertEqual(response.status_code, 400)
        self.assertEqual(len(self.repo.datasets()), 1)
        response = self.save_form(self.dataset_id, "autonomous_ranks", editor="rank", key="A", candidate_id="S03", rank=8)
        self.assertEqual(response.status_code, 302)
        added = self.repo.datasets()[0]["dataset_id"]
        self.assertEqual(self.repo.dataset(added)["autonomous_ranks"]["A"]["S03"], 8)
        page = self.client.get(response.location)
        self.assertIn("取消 S03 的资格", page.get_data(as_text=True))
        response = self.save_form(added, "autonomous_ranks", editor="rank", key="A", remove_rank="S03")
        self.assertEqual(response.status_code, 302)
        actual = self.repo.dataset(self.repo.datasets()[0]["dataset_id"])["autonomous_ranks"]
        self.assertEqual(actual, self.repo.load(self.run_id)[0]["autonomous_ranks"])

    def test_csv_filter_and_formula_escaping(self):
        # 直接改演示投影仅用于验证导出转义；不作为业务验收数据。
        self.repo._runs[self.run_id]["candidates"][0]["candidate"]["name"] = "=1+1"
        response = self.client.get(f"/runs/{self.run_id}/export/candidates?q=S01")
        text = response.get_data(as_text=True).lstrip("\ufeff")
        rows = list(csv.DictReader(io.StringIO(text)))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "'=1+1")
        self.assertEqual(rows[0]["run_id"], self.run_id)

    def test_status_and_audit(self):
        response = self.client.get(f"/runs/{self.run_id}/status")
        self.assertEqual(response.json["completed_batch"], 4)
        response = self.client.post(f"/runs/{self.run_id}/audit", data={"csrf": self.token()}, follow_redirects=True)
        self.assertIn("完整一致性核对通过", response.get_data(as_text=True))

    def test_statistics_export_contains_all_dimensions(self):
        response = self.client.get(f"/runs/{self.run_id}/statistics.csv")
        rows = list(csv.DictReader(io.StringIO(response.get_data(as_text=True).lstrip("\ufeff"))))
        self.assertEqual({r["dimension"] for r in rows}, {"overall", "batch", "score", "junior", "senior"})
        self.assertEqual(sum(int(r["admitted_count"]) for r in rows if r["dimension"] == "senior"), 16)
        self.assertEqual(sum(int(r["candidate_count"]) for r in rows if r["dimension"] == "score"), 20)


if __name__ == "__main__":
    unittest.main()
