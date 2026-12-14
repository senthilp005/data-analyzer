import csv
import io
import json
import os
import tempfile
import time
import unittest

import pandas as pd

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app import create_app

DATA_DIR = os.path.join(os.path.dirname(__file__), "data")


class TestDatasetsSecurityAndPerformance(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        db_path = os.path.join(self.tmpdir.name, "suite.db")
        self.app = create_app(database_uri=f"sqlite:///{db_path}", secondary_uri="")
        self.client = self.app.test_client()

    def tearDown(self):
        with self.app.app_context():
            from models import db
            db.session.remove()
            db.engine.dispose()
        self.tmpdir.cleanup()

    def _register(self, username="u1", password="secret", topic="Sales & Retail"):
        res = self.client.post("/api/auth/register", json={
            "username": username, "password": password, "topic": topic
        })
        self.assertEqual(res.status_code, 200)
        return res.get_json()

    def _upload_path(self, filename, mapping=None, replace=False):
        path = os.path.join(DATA_DIR, filename)
        with open(path, "rb") as fh:
            raw = fh.read()
        data = {"files": (io.BytesIO(raw), filename)}
        if mapping is not None:
            data["mapping"] = json.dumps(mapping)
        if replace:
            data["replace"] = "1"
        t0 = time.perf_counter()
        res = self.client.post("/api/upload", data=data, content_type="multipart/form-data")
        elapsed = time.perf_counter() - t0
        return res, elapsed

    def test_sales_1000_performance_pandas_parity_and_exports(self):
        self._register("sales_tester", "secret123", "Sales & Retail")
        res, upload_sec = self._upload_path("sales_1000.xlsx")
        self.assertEqual(res.status_code, 200)
        out = res.get_json()
        self.assertEqual(out[0]["status"], "stored")
        self.assertEqual(out[0]["rows"], 1000)
        self.assertLess(upload_sec, 3.0, f"1000-row upload took {upload_sec:.2f}s (>= 3.0s)")

        # Combined dashboard timing
        t0 = time.perf_counter()
        dash_res = self.client.get("/api/dashboard")
        dash_sec = time.perf_counter() - t0
        self.assertEqual(dash_res.status_code, 200)
        dash = dash_res.get_json()
        ana = dash["analysis"]

        # Independent pandas check
        df = pd.read_excel(os.path.join(DATA_DIR, "sales_1000.xlsx"))
        expected_total = round(float(df["Amount"].sum()), 2)
        grouped = df.groupby("Product")["Amount"].sum().sort_values(ascending=False)
        self.assertEqual(ana["rows_stored"], 1000)
        self.assertAlmostEqual(ana["total_value"], expected_total, places=2)
        self.assertEqual(ana["items"][0]["name"], grouped.index[0])
        self.assertEqual(len(ana["daily"]), df["Date"].nunique())

        # Duplicate skip & replace
        dup_res, _ = self._upload_path("sales_1000.xlsx")
        self.assertEqual(dup_res.get_json()[0]["status"], "skipped")
        rep_res, _ = self._upload_path("sales_1000.xlsx", replace=True)
        self.assertEqual(rep_res.get_json()[0]["status"], "replaced")
        self.assertEqual(self.client.get("/api/dashboard").get_json()["analysis"]["rows_stored"], 1000)

        # Exports match DB row counts and open cleanly
        pdf_res = self.client.get("/api/export/pdf")
        self.assertEqual(pdf_res.status_code, 200)
        self.assertTrue(pdf_res.data.startswith(b"%PDF-"))

        docx_res = self.client.get("/api/export/docx")
        self.assertEqual(docx_res.status_code, 200)
        self.assertTrue(docx_res.data.startswith(b"PK"))

        raw_csv = self.client.get("/api/export/raw").get_data(as_text=True)
        csv_rows = list(csv.reader(io.StringIO(raw_csv)))
        self.assertEqual(len(csv_rows) - 1, 1000)
        print(f"\n[TIMING] sales_1000 upload={upload_sec:.3f}s dashboard={dash_sec:.3f}s")

    def test_marks_1000_averaging_and_topic_isolation_p1_p2_p3(self):
        self._register("dual_topic", "secret123", "Sales & Retail")
        self._upload_path("sales_1000.xlsx")

        # Switch session to Student Marks and upload 1000-row marks file
        self.client.post("/api/auth/topic", json={"topic": "Student Marks"})
        res, marks_sec = self._upload_path(
            "marks_1000.xlsx",
            mapping={"item": "Student Name", "value": "Marks", "group": "Roll No"},
        )
        self.assertEqual(res.get_json()[0]["rows"], 1000)
        self.assertLess(marks_sec, 3.0)

        # P1 & P3: All-datasets in Student Marks must NOT include sales_1000.xlsx, and must average marks
        ana = self.client.get("/api/analysis").get_json()
        self.assertEqual(ana["files"], 1)
        self.assertEqual(ana["rows_stored"], 1000)
        self.assertEqual(ana["profile"]["mode"], "marks")
        self.assertEqual(ana["profile"]["agg"], "avg")

        df = pd.read_excel(os.path.join(DATA_DIR, "marks_1000.xlsx"))
        means = df.groupby("Student Name")["Marks"].mean()
        s001 = next(i for i in ana["items"] if i["name"] == "Student 001")
        self.assertAlmostEqual(s001["value"], round(float(means["Student 001"]), 2), places=2)
        self.assertEqual(s001["status"], "avoid")

        # P2: Selecting sales file by file_id while session topic is Student Marks still uses Sales labels
        files = self.client.get("/api/files").get_json()
        sales_id = next(f["id"] for f in files if f["filename"] == "sales_1000.xlsx")
        sales_scoped = self.client.get(f"/api/analysis?file_id={sales_id}").get_json()
        self.assertEqual(sales_scoped["profile"]["mode"], "sales")
        self.assertEqual(sales_scoped["profile"]["agg"], "sum")
        print(f"\n[TIMING] marks_1000 upload={marks_sec:.3f}s")

    def test_attendance_expenses_and_messy_xlsx(self):
        # Attendance %
        self._register("att_user", "secret123", "Attendance")
        res, _ = self._upload_path("attendance.csv")
        self.assertGreaterEqual(res.get_json()[0]["rows"], 300)
        ana = self.client.get("/api/analysis").get_json()
        df_att = pd.read_csv(os.path.join(DATA_DIR, "attendance.csv"))
        emp1_pct = round(100.0 * float((df_att[df_att["Student"] == "Emp-01"]["Status"] == "Present").mean()), 1)
        emp1 = next(i for i in ana["items"] if i["name"] == "Emp-01")
        self.assertEqual(emp1["value"], emp1_pct)
        self.assertEqual(ana["profile"]["value_label"], "Attendance %")

        # Expenses (excludes Total rows from analysis while storing all rows)
        self.client.post("/api/auth/topic", json={"topic": "Expenses & Finance"})
        exp_res, _ = self._upload_path("expenses.csv")
        self.assertEqual(exp_res.get_json()[0]["rows"], 313)
        exp_ana = self.client.get("/api/analysis").get_json()
        df_exp = pd.read_csv(os.path.join(DATA_DIR, "expenses.csv"))
        expected_exp = round(float(df_exp[df_exp["Description"] != "Total"]["Amount"].sum()), 2)
        self.assertAlmostEqual(exp_ana["total_value"], expected_exp, places=2)

        # Messy Excel: header row > 1, blank rows, Grand Total excluded, "1,250.50", mixed dates
        self.client.post("/api/auth/topic", json={"topic": "Sales & Retail"})
        messy_res, _ = self._upload_path("messy.xlsx")
        self.assertEqual(messy_res.get_json()[0]["rows"], 4)
        messy_id = messy_res.get_json()[0]["id"]
        messy_ana = self.client.get(f"/api/analysis?file_id={messy_id}").get_json()
        self.assertAlmostEqual(messy_ana["total_value"], 1420.0, places=2)
        self.assertTrue(messy_ana["has_dates"])
        self.assertEqual(len(messy_ana["items"]), 3)

    def test_error_handling_security_and_rate_limit(self):
        self._register("err_user", "secret123", "Sales & Retail")

        # broken.xlsx, empty.csv, unsupported extension
        for bad_file in ("broken.xlsx", "empty.csv"):
            res, _ = self._upload_path(bad_file)
            self.assertEqual(res.get_json()[0]["status"], "error")

        bad_ext = self.client.post(
            "/api/upload",
            data={"files": (io.BytesIO(b"%PDF-1.4\n"), "invoice.pdf")},
            content_type="multipart/form-data",
        )
        self.assertEqual(bad_ext.get_json()[0]["status"], "error")
        self.assertEqual(self.client.get("/api/analysis").get_json()["rows_stored"], 0)

        # Oversized upload triggers 413
        self.app.config["MAX_CONTENT_LENGTH"] = 512
        big_res = self.client.post(
            "/api/upload",
            data={"files": (io.BytesIO(b"A,B\n" + b"x,1\n" * 300), "big.csv")},
            content_type="multipart/form-data",
        )
        self.assertEqual(big_res.status_code, 413)

        # Login rate limit (10 attempts -> 11th returns 429)
        self.client.post("/api/auth/logout")
        for _ in range(10):
            r = self.client.post("/api/auth/login", json={"username": "err_user", "password": "wrong"})
            self.assertEqual(r.status_code, 401)
        r11 = self.client.post("/api/auth/login", json={"username": "err_user", "password": "wrong"})
        self.assertEqual(r11.status_code, 429)
        self.assertIn("Retry-After", r11.headers)

        # Cookie security flags
        self.assertTrue(self.app.config["SESSION_COOKIE_HTTPONLY"])

        # Production SECRET_KEY guard
        old_env = os.environ.get("FLASK_ENV")
        old_secret = os.environ.pop("SECRET_KEY", None)
        os.environ["FLASK_ENV"] = "production"
        try:
            with self.assertRaises(RuntimeError):
                create_app()
        finally:
            if old_env is None:
                os.environ.pop("FLASK_ENV", None)
            else:
                os.environ["FLASK_ENV"] = old_env
            if old_secret is not None:
                os.environ["SECRET_KEY"] = old_secret


if __name__ == "__main__":
    unittest.main()
