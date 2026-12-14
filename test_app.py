import io
import json
import os
import re
import tempfile
import unittest

import pandas as pd
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

# Ensure importing app module never requires a live remote DB during tests
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app import create_app
from db_sync import dialect_from_url, normalize_db_url, sync_databases
from ingest import UNLABELED, inspect_upload, parse_upload
from models import AppUser, BillRow, UploadedFile


class TestIngestAndApp(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        db_path = os.path.join(self.tmpdir.name, "test.db")
        self.app = create_app(database_uri=f"sqlite:///{db_path}", secondary_uri="")
        self.client = self.app.test_client()

    def tearDown(self):
        with self.app.app_context():
            from models import db
            db.session.remove()
            db.engine.dispose()
        self.tmpdir.cleanup()

    def _login_as(self, username="tester", password="secret", topic="Sales & Retail"):
        res = self.client.post("/api/auth/register", json={
            "username": username, "password": password, "topic": topic
        })
        if res.status_code == 409:
            res = self.client.post("/api/auth/login", json={
                "username": username, "password": password, "topic": topic
            })
        self.assertEqual(res.status_code, 200)
        return res.get_json()

    def test_auth_login_topic_guest_and_isolation(self):
        # Unauthenticated requests redirect / return 401
        self.assertEqual(self.client.get("/").status_code, 302)
        self.assertEqual(self.client.get("/api/analysis").status_code, 401)
        login_html = self.client.get("/login").get_data(as_text=True)
        self.assertIn("Topic you work on", login_html)
        self.assertIn("Continue as Guest", login_html)

        # Register user A with custom topic and upload a private file
        reg = self._login_as("alice", "pass1234", "Pharmacy Stock")
        self.assertEqual(reg["topic"], "Pharmacy Stock")
        self.client.post(
            "/api/upload",
            data={"files": (io.BytesIO(b"Item,Value\nParacetamol,100\n"), "pharma.csv")},
            content_type="multipart/form-data",
        )
        self.assertEqual(len(self.client.get("/api/files").get_json()), 1)

        # Switch topic inside dashboard
        t_res = self.client.post("/api/auth/topic", json={"topic": "Medical Billing"})
        self.assertEqual(t_res.get_json()["topic"], "Medical Billing")

        # Logout and verify wrong password fails
        self.client.post("/api/auth/logout")
        bad = self.client.post("/api/auth/login", json={"username": "alice", "password": "wrong"})
        self.assertEqual(bad.status_code, 401)

        # User B should NOT see Alice's private file, and CAN upload the same file independently
        self._login_as("bob", "pass5678", "Student Marks")
        self.assertEqual(len(self.client.get("/api/files").get_json()), 0)
        dup_for_bob = self.client.post(
            "/api/upload",
            data={"files": (io.BytesIO(b"Item,Value\nParacetamol,100\n"), "pharma.csv")},
            content_type="multipart/form-data",
        )
        self.assertEqual(dup_for_bob.get_json()[0]["status"], "stored")

        # Health endpoint and empty-db PDF/DOCX exports
        hz = self.client.get("/healthz")
        self.assertEqual(hz.status_code, 200)
        self.assertTrue(hz.get_json()["ok"])

        # Guest session with chosen topic (isolated from registered users and other guests)
        self.client.post("/api/auth/logout")
        g = self.client.post("/api/auth/guest", json={"topic": "Attendance"})
        self.assertEqual(g.status_code, 200)
        self.assertTrue(g.get_json()["guest"])
        self.assertEqual(g.get_json()["topic"], "Attendance")
        self.assertEqual(len(self.client.get("/api/files").get_json()), 0)
        self.client.post(
            "/api/upload",
            data={"files": (io.BytesIO(b"Item,Value\nGuestItem,42\n"), "guest1.csv")},
            content_type="multipart/form-data",
        )
        self.assertEqual(len(self.client.get("/api/files").get_json()), 1)

        # Second independent guest client does NOT see first guest's file or legacy unowned files
        with self.app.app_context():
            from models import db
            unowned = UploadedFile(filename="legacy.csv", sha256="deadbeef" * 8, user_id=None)
            db.session.add(unowned)
            db.session.commit()
            unowned_id = unowned.id

        guest2 = self.app.test_client()
        self.assertEqual(guest2.post("/api/auth/guest", json={"topic": "Sales"}).status_code, 200)
        self.assertEqual(len(guest2.get("/api/files").get_json()), 0)
        self.assertEqual(guest2.delete(f"/api/files/{unowned_id}").status_code, 403)
        self.assertEqual(self.client.get("/api/export/pdf").status_code, 200)
        self.assertEqual(self.client.get("/api/export/docx").status_code, 200)

    def test_vercel_entrypoint_imports_app(self):
        import importlib
        import api.index as vercel_entry
        importlib.reload(vercel_entry)
        self.assertIsNotNone(vercel_entry.app)
        c = vercel_entry.app.test_client()
        self.assertEqual(c.get("/login").status_code, 200)

    def test_index_renders_generic_ui(self):
        self._login_as()
        res = self.client.get("/")
        self.assertEqual(res.status_code, 200)
        html = res.get_data(as_text=True)
        self.assertIn("Data Analyzer", html)
        self.assertIn("Top performers", html)
        self.assertIn("Avoid (low performers)", html)
        self.assertIn("Column Mapping", html)

    def test_inspect_and_upload_marks_with_unlabeled_row(self):
        self._login_as(topic="Student Marks")
        csv_bytes = (
            "Exam_Date,Roll_No,Student_Name,Marks\n"
            "2026-10-01,R1,Alice,95\n"
            "2026-10-02,R2,,80\n"
            "2026-10-03,R3,Bob,12\n"
            "2026-10-03,,Grand Total,187\n"
        ).encode("utf-8")

        res = self.client.post(
            "/api/inspect",
            data={"file": (io.BytesIO(csv_bytes), "marks.csv")},
            content_type="multipart/form-data",
        )
        self.assertEqual(res.status_code, 200)
        info = res.get_json()
        self.assertEqual(info["detected"]["item"], "Student_Name")
        self.assertEqual(info["detected"]["value"], "Marks")
        self.assertEqual(info["detected"]["date"], "Exam_Date")
        self.assertEqual(info["detected"]["group"], "Roll_No")
        self.assertFalse(info["already_exists"])

        # Upload with mapping
        res_up = self.client.post(
            "/api/upload",
            data={
                "files": (io.BytesIO(csv_bytes), "marks.csv"),
                "mapping": json.dumps(info["detected"]),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(res_up.status_code, 200)
        up_json = res_up.get_json()
        self.assertEqual(up_json[0]["status"], "stored")
        self.assertEqual(up_json[0]["rows"], 4)

        # Duplicate upload is skipped even with different mapping
        res_dup = self.client.post(
            "/api/upload",
            data={
                "files": (io.BytesIO(csv_bytes), "marks.csv"),
                "mapping": json.dumps({"item": "Roll_No", "value": "Marks"}),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(res_dup.get_json()[0]["status"], "skipped")

        # Combined dashboard endpoint returns me, analysis, files, db in one call
        dash = self.client.get("/api/dashboard").get_json()
        self.assertTrue(dash["me"]["authenticated"])
        self.assertEqual(len(dash["files"]), 1)
        self.assertEqual(dash["analysis"]["rows_stored"], 4)

        # Replace duplicate file with updated mapping when replace=1
        res_rep = self.client.post(
            "/api/upload",
            data={
                "files": (io.BytesIO(csv_bytes), "marks.csv"),
                "mapping": json.dumps({"item": "Student_Name", "value": "Marks", "date": "Exam_Date"}),
                "replace": "1",
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(res_rep.get_json()[0]["status"], "replaced")
        self.assertEqual(len(self.client.get("/api/files").get_json()), 1)

        # Analysis includes (unlabeled), excludes Grand Total, and averages marks per student
        ana = self.client.get("/api/analysis").get_json()
        self.assertEqual(ana["rows_stored"], 4)
        self.assertEqual(ana["total_value"], 62.33)  # avg of 95, 80, 12
        self.assertTrue(ana["has_dates"])
        names = [i["name"] for i in ana["items"]]
        self.assertIn("Alice", names)
        self.assertIn(UNLABELED, names)
        self.assertNotIn("Grand Total", names)
        # Verify topic-specific profiles (planner only for sales/inventory, tailored insights for others)
        self.assertEqual(ana["profile"]["mode"], "marks")
        self.assertEqual(ana["profile"]["agg"], "avg")
        self.assertFalse(ana["profile"]["show_planner"])
        self.assertIn("Student Insights", ana["profile"]["suggestions_tab"])
        alice = next(i for i in ana["items"] if i["name"] == "Alice")
        self.assertNotIn("monthly stock", alice["suggestion"].lower())

        # Topic scoping: switching to Sales & Retail does NOT mix the Marks file into "All datasets"
        marks_fid = self.client.get("/api/files").get_json()[0]["id"]
        self.client.post("/api/auth/topic", json={"topic": "Sales & Retail"})
        sales_empty = self.client.get("/api/analysis").get_json()
        self.assertEqual(sales_empty["rows_stored"], 0)
        self.assertEqual(sales_empty["profile"]["mode"], "sales")

        # Selecting the Marks file by file_id still uses that file's stored Student Marks topic & averaging
        marks_scoped = self.client.get(f"/api/analysis?file_id={marks_fid}").get_json()
        self.assertEqual(marks_scoped["rows_stored"], 4)
        self.assertEqual(marks_scoped["profile"]["mode"], "marks")

        # Uploading a Sales CSV in Sales & Retail sums values and uses sales recommendations
        sales_csv = b"Product,Qty,Amount,Date\nAlice,2,95,2026-10-01\nBob,1,12,2026-10-01\n"
        self.client.post(
            "/api/upload",
            data={"files": (io.BytesIO(sales_csv), "sales.csv")},
            content_type="multipart/form-data",
        )
        sales_ana = self.client.get("/api/analysis").get_json()
        self.assertEqual(sales_ana["files"], 1)  # only the sales file, NOT the marks file
        self.assertEqual(sales_ana["profile"]["mode"], "sales")
        self.assertEqual(sales_ana["total_value"], 107.0)
        self.assertTrue(sales_ana["profile"]["show_planner"])
        sales_bob = next(i for i in sales_ana["items"] if i["name"] == "Bob")
        sales_alice = next(i for i in sales_ana["items"] if i["name"] == "Alice")
        self.assertEqual(sales_bob["recommended_qty"], 5)
        self.assertIn("lean 5 units/month", sales_bob["suggestion"])
        self.assertGreater(sales_alice["recommended_qty"], sales_alice["monthly_qty"])
        self.assertIn("Increase monthly stock", sales_alice["suggestion"])

        custom = self.client.get("/api/analysis?high_boost=50&high_min=20&low_level=3").get_json()
        self.assertEqual(custom["planning"]["high_boost_pct"], 50)
        self.assertEqual(custom["planning"]["low_level_qty"], 3)
        custom_bob = next(i for i in custom["items"] if i["name"] == "Bob")
        custom_alice = next(i for i in custom["items"] if i["name"] == "Alice")
        self.assertEqual(custom_bob["recommended_qty"], 3)
        self.assertGreaterEqual(custom_alice["recommended_qty"], 20)

        self.client.post("/api/auth/topic", json={"topic": "Attendance"})
        att_ana = self.client.get("/api/analysis").get_json()
        self.assertEqual(att_ana["profile"]["mode"], "attendance")
        self.assertEqual(att_ana["profile"]["agg"], "avg")
        self.assertFalse(att_ana["profile"]["show_planner"])

    def test_no_numeric_column_counts_each_row_as_one(self):
        csv_bytes = (
            "Date,Department,Employee,Status\n"
            "2026-11-01,Eng,Riya,Present\n"
            "2026-11-02,Eng,Riya,Present\n"
            "2026-11-01,Design,Arjun,Present\n"
        ).encode("utf-8")

        info = inspect_upload("attendance.csv", csv_bytes)
        self.assertIsNone(info["detected"]["value"])
        self.assertEqual(info["detected"]["item"], "Employee")

        rows = parse_upload("attendance.csv", csv_bytes)
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(r["amount"] == 1.0 for r in rows))

    def test_excel_multifile_filter_rows_and_exports(self):
        self._login_as(topic="Expenses")
        buf = io.BytesIO()
        with pd.ExcelWriter(buf, engine="openpyxl") as writer:
            pd.DataFrame({
                "Item": ["Widget A", "Widget B"],
                "Cost": [150, 50],
                "Category": ["Ops", "Tech"],
            }).to_excel(writer, sheet_name="Sheet1", index=False)
        xlsx_bytes = buf.getvalue()

        csv2 = b"Product,Revenue\nCoffee,40\nTea,60\n"

        res = self.client.post(
            "/api/upload",
            data={
                "files": [
                    (io.BytesIO(xlsx_bytes), "expenses.xlsx"),
                    (io.BytesIO(csv2), "drinks.csv"),
                ]
            },
            content_type="multipart/form-data",
        )
        out = res.get_json()
        self.assertEqual(len(out), 2)
        self.assertTrue(all(r["status"] == "stored" for r in out))

        files = self.client.get("/api/files").get_json()
        self.assertEqual(len(files), 2)
        exp_id = next(f["id"] for f in files if f["filename"] == "expenses.xlsx")

        # File-scoped analysis
        ana = self.client.get(f"/api/analysis?file_id={exp_id}").get_json()
        self.assertEqual(ana["total_value"], 200.0)
        self.assertEqual(len(ana["items"]), 2)

        # Raw rows inspector search across original raw columns
        rows_res = self.client.get("/api/rows?q=Tech").get_json()
        self.assertEqual(rows_res["total"], 1)
        self.assertEqual(rows_res["rows"][0]["item"], "Widget B")
        self.assertEqual(rows_res["rows"][0]["raw"]["Category"], "Tech")

        # CSV exports
        sum_csv = self.client.get(f"/api/export/summary?file_id={exp_id}").get_data(as_text=True)
        self.assertIn("Widget A", sum_csv)
        self.assertNotIn("Coffee", sum_csv)

        raw_csv = self.client.get("/api/export/raw").get_data(as_text=True)
        self.assertIn("Category", raw_csv)
        self.assertIn("Widget B", raw_csv)
        self.assertIn("Coffee", raw_csv)

        # PDF & Word report exports (global and file-scoped)
        pdf_res = self.client.get(f"/api/export/pdf?file_id={exp_id}")
        self.assertEqual(pdf_res.status_code, 200)
        self.assertEqual(pdf_res.mimetype, "application/pdf")
        self.assertTrue(pdf_res.data.startswith(b"%PDF-"))

        docx_res = self.client.get(f"/api/export/docx?file_id={exp_id}")
        self.assertEqual(docx_res.status_code, 200)
        self.assertTrue(docx_res.data.startswith(b"PK"))
        from docx import Document
        doc = Document(io.BytesIO(docx_res.data))
        doc_text = "\n".join(p.text for p in doc.paragraphs)
        table_text = "\n".join(c.text for t in doc.tables for row in t.rows for c in row.cells)
        self.assertIn("expenses.xlsx", doc_text)
        self.assertIn("Widget A", table_text)
        self.assertNotIn("Coffee", table_text)

        # Delete single file & delete all
        del_res = self.client.delete(f"/api/files/{exp_id}")
        self.assertEqual(del_res.status_code, 200)
        self.assertEqual(len(self.client.get("/api/files").get_json()), 1)

        del_all = self.client.delete("/api/files")
        self.assertEqual(del_all.status_code, 200)
        self.assertEqual(self.client.get("/api/analysis").get_json()["rows_stored"], 0)

    def test_dual_db_mirror_and_bulk_sync(self):
        primary_uri = f"sqlite:///{os.path.join(self.tmpdir.name, 'primary.db')}"
        secondary_uri = f"sqlite:///{os.path.join(self.tmpdir.name, 'secondary.db')}"
        third_uri = f"sqlite:///{os.path.join(self.tmpdir.name, 'third.db')}"

        dual_app = create_app(database_uri=primary_uri, secondary_uri=secondary_uri)
        try:
            client = dual_app.test_client()
            hz = client.get("/healthz").get_json()
            self.assertTrue(hz["ok"])
            self.assertEqual(hz["primary_dialect"], "sqlite")
            self.assertTrue(hz["secondary_configured"])

            self.assertEqual(
                client.post("/api/auth/register", json={
                    "username": "dualuser", "password": "secret", "topic": "Pharmacy"
                }).status_code,
                200,
            )
            db_stat = client.get("/api/db-status").get_json()
            self.assertEqual(db_stat["primary"]["dialect"], "sqlite")
            self.assertTrue(db_stat["secondary"]["ok"])

            self.assertEqual(
                client.post("/api/auth/topic", json={"topic": "Medical Stock"}).status_code,
                200,
            )

            csv_data = b"Product,Qty,Amount\nParacetamol,10,120\nVitamin C,4,80\n"
            up_res = client.post(
                "/api/upload",
                data={"files": (io.BytesIO(csv_data), "meds.csv")},
                content_type="multipart/form-data",
            ).get_json()
            self.assertEqual(up_res[0]["status"], "stored")

            # Verify secondary DB received user, updated topic, file, and rows
            sec_eng = create_engine(secondary_uri)
            try:
                SecSession = sessionmaker(bind=sec_eng)
                s = SecSession()
                try:
                    u = s.query(AppUser).filter_by(username="dualuser").one()
                    self.assertEqual(u.topic, "Medical Stock")
                    self.assertEqual(s.query(UploadedFile).count(), 1)
                    self.assertEqual(s.query(BillRow).count(), 2)
                finally:
                    s.close()
            finally:
                sec_eng.dispose()

            # Verify idempotent bulk sync to a third DB
            stats1 = sync_databases(primary_uri, third_uri)
            self.assertEqual(stats1["users_synced"], 1)
            self.assertEqual(stats1["files_synced"], 1)
            self.assertEqual(stats1["rows_synced"], 2)

            stats2 = sync_databases(primary_uri, third_uri)
            self.assertEqual(stats2["files_synced"], 0)
            self.assertEqual(stats2["files_skipped"], 1)

            # Verify delete mirrors to secondary DB too
            fid = client.get("/api/files").get_json()[0]["id"]
            self.assertEqual(client.delete(f"/api/files/{fid}").status_code, 200)
            sec_eng2 = create_engine(secondary_uri)
            try:
                SecSession2 = sessionmaker(bind=sec_eng2)
                s2 = SecSession2()
                try:
                    self.assertEqual(s2.query(UploadedFile).count(), 0)
                    self.assertEqual(s2.query(BillRow).count(), 0)
                finally:
                    s2.close()
            finally:
                sec_eng2.dispose()
        finally:
            mirror = dual_app.extensions.get("secondary_mirror")
            if mirror and mirror.engine is not None:
                mirror.engine.dispose()
            with dual_app.app_context():
                from models import db
                db.session.remove()
                db.engine.dispose()

    def test_templates_dom_refs_and_mysql_url_normalization(self):
        self.assertEqual(
            normalize_db_url("mysql://root:pw@127.0.0.1:3306/bill_analyzer"),
            "mysql+pymysql://root:pw@127.0.0.1:3306/bill_analyzer",
        )
        self.assertEqual(dialect_from_url("mysql://root:pw@127.0.0.1:3306/bill_analyzer"), "mysql")
        from db_sync import _mysql_server_url_and_db
        srv_url, db_name = _mysql_server_url_and_db("mysql+pymysql://root:pw@127.0.0.1:3306/bill_analyzer")
        self.assertEqual(db_name, "bill_analyzer")
        self.assertFalse(srv_url.database)

        base_dir = os.path.dirname(__file__)
        for tpl in ("login.html", "index.html"):
            with open(os.path.join(base_dir, "templates", tpl), encoding="utf-8") as fh:
                html = fh.read()
            ids = set(re.findall(r'\bid=["\']([^"\']+)["\']', html))
            refs = set(re.findall(r'\$\(["\']([^"\']+)["\']\)', html))
            self.assertEqual(refs - ids, set(), f"Missing element IDs in {tpl}: {refs - ids}")


if __name__ == "__main__":
    unittest.main()
