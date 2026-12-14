# Changelog

## 2026-12-11 — End-to-End Audit, Fixes & Performance Upgrades

### Fixed
- **P1 — Mixed datasets in "All datasets":** `_resolve_scope` in `app.py` now restricts the `"All datasets"` scope to files matching the active workspace topic's mode (e.g. Sales files never mix with Student Marks files).
- **P2 — Topic applied per session instead of per file:** Selecting a specific file in the dashboard or exports now uses that file's stored `uploaded_files.topic` rather than the session topic.
- **P3 — Aggregation & Attendance %:** `build_analysis` now uses `SUM` for Sales/Expenses/General and `AVG` for Student Marks (`Avg Mark`, `Overall Avg Mark`) and Attendance (`Attendance %`, `Avg Attendance %`, computing `Present / Total Logs * 100` from status text when present).
- **P4 — Slow 1,000-row upload:** Replaced per-row ORM object assignment with `db.session.bulk_insert_mappings` in `app.py` and `db_sync.py` (1,000-row upload measured at `0.667s` for `sales_1000.xlsx` and `0.146s` for `marks_1000.xlsx` on SQLite).
- **P5 — Multiple dashboard requests:** Added combined `GET /api/dashboard` returning `me`, `analysis`, `files`, and `db` in a single request (`0.022s` on 1,000 rows), while keeping `/api/auth/me`, `/api/analysis`, `/api/files`, and `/api/db-status` intact.
- **P6 — Security:**
  - Enforced `SECRET_KEY` presence when `FLASK_ENV=production` or `REQUIRE_SECRET_KEY=1` (logs an error on Vercel if missing).
  - Added IP-based sliding-window rate limiting on `POST /api/auth/login` (`10` failed attempts per `15` minutes -> `429 Too Many Requests` with `Retry-After`).
  - Verified `HttpOnly`, `SameSite=None; Secure` (on Vercel HTTPS) / `SameSite=Lax` (locally).
- **P7 — Deployment region & upload size errors:** Configured `regions: ["bom1"]` (Mumbai) in `vercel.json` to match `ap-south-1` Supabase, and added clear client-side (>4.3 MB) and `413` error handling in `templates/index.html`.
- **Ingest bugs uncovered by synthetic dataset tests (`ingest.py`):**
  - Fixed `Price` being picked before `Amount` as the `value` column when both exist (`sales_1000.xlsx`).
  - Added automatic header-row promotion for Excel sheets with title/banner rows above the table (`messy.xlsx`).
  - Fixed ISO `YYYY-MM-DD` date parsing to avoid pandas `dayfirst=True` warnings.
- **UI & Isolation:**
  - Removed the `#plannerCard` ("Monthly Quantity Planner & Stock Targets") panel from `templates/index.html`.
  - Enforced strict per-user and per-guest isolation (`guest_<token>` ephemeral users; legacy `user_id = NULL` rows never leak into user workspaces).
  - Added duplicate-file replacement (`replace=1`) checkbox and backend cleanup of child `bill_rows`.

### Tests Added
- `tests/generate_datasets.py` + synthetic datasets in `tests/data/` (`sales_1000.xlsx`, `marks_1000.xlsx`, `attendance.csv`, `expenses.csv`, `messy.xlsx`, `broken.xlsx`, `empty.csv`).
- `tests/test_datasets_and_security.py` covering P1–P7, independent pandas parity, PDF/DOCX/CSV exports, error handling, and login rate limiting (`12 / 12` total unit tests passing).
