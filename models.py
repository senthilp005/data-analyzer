from datetime import datetime, timezone
from flask_sqlalchemy import SQLAlchemy

db = SQLAlchemy()


class AppUser(db.Model):
    __tablename__ = "app_users"
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), nullable=False, unique=True, index=True)
    password_hash = db.Column(db.Text, nullable=False)
    topic = db.Column(db.Text, nullable=False, default="General Analytics")
    created_at = db.Column(db.DateTime(timezone=True), nullable=False,
                           default=lambda: datetime.now(timezone.utc))


class UploadedFile(db.Model):
    __tablename__ = "uploaded_files"
    id = db.Column(db.Integer, primary_key=True)
    filename = db.Column(db.Text, nullable=False)
    sha256 = db.Column(db.String(64), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("app_users.id", ondelete="SET NULL"),
                        nullable=True, index=True)
    topic = db.Column(db.Text, nullable=True)
    uploaded_at = db.Column(db.DateTime(timezone=True), nullable=False,
                            default=lambda: datetime.now(timezone.utc))
    rows = db.relationship("BillRow", back_populates="file",
                           cascade="all, delete-orphan", passive_deletes=True)


class BillRow(db.Model):
    __tablename__ = "bill_rows"
    id = db.Column(db.Integer, primary_key=True)
    file_id = db.Column(db.Integer, db.ForeignKey("uploaded_files.id", ondelete="CASCADE"),
                        nullable=False, index=True)
    sheet = db.Column(db.Text)
    row_number = db.Column(db.Integer)
    bill_no = db.Column(db.Text().with_variant(db.String(255), "mysql"), index=True)
    product = db.Column(db.Text().with_variant(db.String(255), "mysql"), index=True)
    qty = db.Column(db.Float)
    price = db.Column(db.Float)
    amount = db.Column(db.Float)
    sale_date = db.Column(db.Date, index=True)
    raw = db.Column(db.JSON, nullable=False)  # the original row, untouched
    file = db.relationship("UploadedFile", back_populates="rows")
