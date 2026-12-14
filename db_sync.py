import logging
from datetime import datetime, timezone

from sqlalchemy import create_engine, inspect, or_, text
from sqlalchemy.engine.url import make_url
from sqlalchemy.orm import sessionmaker

from models import AppUser, BillRow, UploadedFile, db

log = logging.getLogger(__name__)


def normalize_db_url(url):
    """Normalize shorthand Postgres/MySQL URLs for SQLAlchemy drivers."""
    if not url:
        return None
    cleaned = url.strip()
    if not cleaned:
        return None
    if cleaned.startswith("postgres://"):
        return cleaned.replace("postgres://", "postgresql://", 1)
    if cleaned.startswith("mysql://"):
        return cleaned.replace("mysql://", "mysql+pymysql://", 1)
    return cleaned


def dialect_from_url(url):
    normalized = normalize_db_url(url)
    if not normalized:
        return None
    try:
        return make_url(normalized).get_backend_name()
    except Exception:
        return None


def _mysql_server_url_and_db(url):
    parsed = make_url(url)
    db_name = parsed.database
    server_url = parsed.set(database="")
    return server_url, db_name


def ensure_mysql_database(url):
    """Create the target MySQL schema automatically if it does not exist yet."""
    normalized = normalize_db_url(url)
    if not normalized:
        return
    parsed = make_url(normalized)
    if parsed.get_backend_name() != "mysql" or not parsed.database:
        return
    server_url, db_name = _mysql_server_url_and_db(normalized)
    safe_db = db_name.replace("`", "``")
    tmp_engine = create_engine(server_url, pool_pre_ping=True)
    try:
        with tmp_engine.begin() as conn:
            conn.execute(
                text(f"CREATE DATABASE IF NOT EXISTS `{safe_db}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
            )
    finally:
        tmp_engine.dispose()


def ensure_schema_columns(engine):
    """Add user_id/topic columns to uploaded_files if upgrading an older schema."""
    insp = inspect(engine)
    if "uploaded_files" not in insp.get_table_names():
        return
    cols = {c["name"] for c in insp.get_columns("uploaded_files")}
    with engine.begin() as conn:
        if "user_id" not in cols:
            conn.execute(text("ALTER TABLE uploaded_files ADD COLUMN user_id INTEGER"))
        if "topic" not in cols:
            conn.execute(text("ALTER TABLE uploaded_files ADD COLUMN topic TEXT"))


def ensure_schema(engine):
    db.Model.metadata.create_all(bind=engine)
    ensure_schema_columns(engine)


def clip_row_for_dialect(row_dict, dialect_name):
    """Trim indexed text columns to fit MySQL InnoDB VARCHAR(255) limits."""
    copied = dict(row_dict)
    if dialect_name == "mysql":
        if isinstance(copied.get("bill_no"), str) and len(copied["bill_no"]) > 255:
            copied["bill_no"] = copied["bill_no"][:255]
        if isinstance(copied.get("product"), str) and len(copied["product"]) > 255:
            copied["product"] = copied["product"][:255]
    return copied


def build_engine_for_url(url, is_serverless=False):
    normalized = normalize_db_url(url)
    if not normalized:
        return None
    opts = {"pool_pre_ping": True}
    if is_serverless and not normalized.startswith("sqlite"):
        from sqlalchemy.pool import NullPool
        opts = {"poolclass": NullPool}
    elif not normalized.startswith("sqlite"):
        opts["pool_recycle"] = 300
    return create_engine(normalized, **opts)


class SecondaryMirror:
    """Best-effort mirror to a secondary database (e.g. local MySQL Workbench)."""

    def __init__(self, secondary_url=None):
        self.url = normalize_db_url(secondary_url)
        self.dialect = dialect_from_url(self.url)
        self.engine = None
        self.Session = None
        self.last_error = None
        self._initialized = False

    @property
    def configured(self):
        return bool(self.url)

    def _ensure_session_factory(self):
        if not self.url:
            return False
        if not self._initialized:
            ensure_mysql_database(self.url)
            self.engine = build_engine_for_url(self.url, is_serverless=False)
            ensure_schema(self.engine)
            self.Session = sessionmaker(bind=self.engine)
            self._initialized = True
        return True

    def status(self):
        if not self.configured:
            return {"configured": False, "dialect": None, "ok": False, "error": None}
        try:
            self._ensure_session_factory()
            with self.engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            self.last_error = None
            return {"configured": True, "dialect": self.dialect, "ok": True, "error": None}
        except Exception as exc:
            self.last_error = str(exc)[:180]
            return {"configured": True, "dialect": self.dialect, "ok": False, "error": self.last_error}

    def _run(self, fn):
        if not self.configured:
            return
        try:
            self._ensure_session_factory()
            session = self.Session()
            try:
                fn(session)
                session.commit()
                self.last_error = None
            except Exception:
                session.rollback()
                raise
            finally:
                session.close()
        except Exception as exc:
            self.last_error = str(exc)[:180]
            log.warning("Secondary DB mirror failed: %s", self.last_error)

    def _resolve_owner_id(self, session, owner_username):
        if not owner_username:
            return None
        user = session.query(AppUser).filter_by(username=owner_username).first()
        return user.id if user else None

    def mirror_user(self, username, password_hash, topic, created_at=None):
        def _op(session):
            existing = session.query(AppUser).filter_by(username=username).first()
            if existing:
                existing.password_hash = password_hash
                existing.topic = topic
            else:
                session.add(AppUser(
                    username=username,
                    password_hash=password_hash,
                    topic=topic,
                    created_at=created_at or datetime.now(timezone.utc),
                ))
        self._run(_op)

    def mirror_user_topic(self, username, topic):
        if not username:
            return
        def _op(session):
            user = session.query(AppUser).filter_by(username=username).first()
            if user:
                user.topic = topic
        self._run(_op)

    def mirror_upload(self, filename, sha256, owner_username, topic, uploaded_at, rows):
        def _op(session):
            owner_id = self._resolve_owner_id(session, owner_username)
            if owner_id is None:
                return
            if session.query(UploadedFile).filter(
                UploadedFile.user_id == owner_id, UploadedFile.sha256 == sha256
            ).first():
                return
            uf = UploadedFile(
                filename=filename,
                sha256=sha256,
                user_id=owner_id,
                topic=topic,
                uploaded_at=uploaded_at or datetime.now(timezone.utc),
            )
            session.add(uf)
            session.flush()
            mappings = [{"file_id": uf.id, **clip_row_for_dialect(r, self.dialect)} for r in rows]
            if mappings:
                session.bulk_insert_mappings(BillRow, mappings)
        self._run(_op)

    def mirror_delete_file(self, owner_username, sha256):
        def _op(session):
            owner_id = self._resolve_owner_id(session, owner_username)
            if owner_id is None:
                return
            q = session.query(UploadedFile).filter(
                UploadedFile.user_id == owner_id,
                UploadedFile.sha256 == sha256,
            )
            for uf in q.all():
                session.query(BillRow).filter(BillRow.file_id == uf.id).delete(synchronize_session=False)
                session.delete(uf)
        self._run(_op)

    def mirror_delete_all(self, owner_username):
        def _op(session):
            owner_id = self._resolve_owner_id(session, owner_username)
            if owner_id is None:
                return
            file_ids = [
                r[0] for r in session.query(UploadedFile.id).filter(UploadedFile.user_id == owner_id).all()
            ]
            if file_ids:
                session.query(BillRow).filter(BillRow.file_id.in_(file_ids)).delete(synchronize_session=False)
                session.query(UploadedFile).filter(UploadedFile.id.in_(file_ids)).delete(synchronize_session=False)
        self._run(_op)


def sync_databases(source_url, target_url):
    """Idempotently copy all users, files, and rows from source_url to target_url."""
    src_norm = normalize_db_url(source_url)
    tgt_norm = normalize_db_url(target_url)
    if not src_norm or not tgt_norm:
        raise ValueError("Both source and target database URLs are required")

    ensure_mysql_database(tgt_norm)
    src_engine = build_engine_for_url(src_norm)
    tgt_engine = build_engine_for_url(tgt_norm)
    tgt_dialect = dialect_from_url(tgt_norm)

    ensure_schema(tgt_engine)
    SrcSession = sessionmaker(bind=src_engine)
    TgtSession = sessionmaker(bind=tgt_engine)

    stats = {
        "source_dialect": dialect_from_url(src_norm),
        "target_dialect": tgt_dialect,
        "users_synced": 0,
        "files_synced": 0,
        "files_skipped": 0,
        "rows_synced": 0,
    }

    src = SrcSession()
    tgt = TgtSession()
    try:
        user_id_map = {}
        for u in src.query(AppUser).order_by(AppUser.id).all():
            existing = tgt.query(AppUser).filter_by(username=u.username).first()
            if existing:
                existing.password_hash = u.password_hash
                existing.topic = u.topic
                tgt.flush()
                user_id_map[u.id] = existing.id
            else:
                clone = AppUser(
                    username=u.username,
                    password_hash=u.password_hash,
                    topic=u.topic,
                    created_at=u.created_at,
                )
                tgt.add(clone)
                tgt.flush()
                user_id_map[u.id] = clone.id
            stats["users_synced"] += 1
        tgt.commit()

        for uf in src.query(UploadedFile).order_by(UploadedFile.id).all():
            tgt_owner = user_id_map.get(uf.user_id) if uf.user_id is not None else None
            existing_file = (
                tgt.query(UploadedFile)
                .filter(
                    UploadedFile.user_id == tgt_owner if tgt_owner is not None else UploadedFile.user_id.is_(None),
                    UploadedFile.sha256 == uf.sha256,
                )
                .first()
            )
            if existing_file:
                stats["files_skipped"] += 1
                continue

            new_file = UploadedFile(
                filename=uf.filename,
                sha256=uf.sha256,
                user_id=tgt_owner,
                topic=uf.topic,
                uploaded_at=uf.uploaded_at,
            )
            tgt.add(new_file)
            tgt.flush()

            src_rows = src.query(BillRow).filter(BillRow.file_id == uf.id).order_by(BillRow.id).all()
            mappings = [
                clip_row_for_dialect(
                    {
                        "file_id": new_file.id,
                        "sheet": r.sheet,
                        "row_number": r.row_number,
                        "bill_no": r.bill_no,
                        "product": r.product,
                        "qty": r.qty,
                        "price": r.price,
                        "amount": r.amount,
                        "sale_date": r.sale_date,
                        "raw": r.raw,
                    },
                    tgt_dialect,
                )
                for r in src_rows
            ]
            for i in range(0, len(mappings), 500):
                tgt.bulk_insert_mappings(BillRow, mappings[i:i + 500])
            tgt.commit()
            stats["files_synced"] += 1
            stats["rows_synced"] += len(src_rows)
    except Exception:
        tgt.rollback()
        raise
    finally:
        src.close()
        tgt.close()
        src_engine.dispose()
        tgt_engine.dispose()

    return stats
