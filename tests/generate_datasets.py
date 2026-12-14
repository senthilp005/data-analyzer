import os
import random
from datetime import date, timedelta

import openpyxl
import pandas as pd

OUT_DIR = os.path.join(os.path.dirname(__file__), "data")
os.makedirs(OUT_DIR, exist_ok=True)


def make_sales_1000():
    rng = random.Random(42)
    products = [
        ("Wireless Mouse", 25.0),
        ("USB-C Hub", 45.0),
        ("Mechanical Keyboard", 110.0),
        ("Monitor Stand", 40.0),
        ("Webcam HD", 55.0),
        ("Mouse Pad", 9.0),
        ("Laptop Sleeve", 18.0),
        ("HDMI Cable", 12.0),
        ("SSD 1TB", 95.0),
        ("Desk Lamp", 32.0),
        ("Headset Pro", 75.0),
        ("Power Bank", 38.0),
    ]
    regions = ["North", "South", "East", "West"]
    start = date(2026, 1, 1)
    rows = []
    for i in range(1000):
        prod, price = products[i % len(products)]
        qty = rng.randint(1, 10)
        d = start + timedelta(days=(i * 3) % 360)
        rows.append({
            "Bill No": f"BILL-{1000 + (i // 3)}",
            "Date": d.isoformat(),
            "Region": regions[i % len(regions)],
            "Product": prod,
            "Qty": qty,
            "Price": price,
            "Amount": round(qty * price, 2),
        })
    pd.DataFrame(rows).to_excel(os.path.join(OUT_DIR, "sales_1000.xlsx"), index=False)


def make_marks_1000():
    rng = random.Random(99)
    subjects = ["Math", "Science", "English", "History", "CS"]
    classes = ["10-A", "10-B", "10-C", "10-D"]
    rows = []
    for s_idx in range(1, 201):
        name = f"Student {s_idx:03d}"
        roll = f"R-{s_idx:03d}"
        cls = classes[(s_idx - 1) % len(classes)]
        # Give a few students consistently low marks so avoid/attention tier is deterministic
        base = 28 if s_idx <= 10 else rng.randint(55, 92)
        for subj in subjects:
            mark = max(5, min(100, base + rng.randint(-8, 8)))
            rows.append({
                "Roll No": roll,
                "Student Name": name,
                "Class": cls,
                "Subject": subj,
                "Marks": mark,
                "Max Marks": 100,
            })
    pd.DataFrame(rows).to_excel(os.path.join(OUT_DIR, "marks_1000.xlsx"), index=False)


def make_attendance_csv():
    rng = random.Random(7)
    start = date(2026, 2, 1)
    rows = []
    for stu_idx in range(1, 31):
        student = f"Emp-{stu_idx:02d}"
        for day in range(12):
            d = (start + timedelta(days=day)).isoformat()
            if stu_idx <= 3:
                status = "Absent" if day % 2 == 0 else "Present"
            else:
                r = rng.random()
                status = "Present" if r < 0.85 else ("Late" if r < 0.93 else "Absent")
            rows.append({"Student": student, "Date": d, "Status": status})
    pd.DataFrame(rows).to_csv(os.path.join(OUT_DIR, "attendance.csv"), index=False)


def make_expenses_csv():
    rng = random.Random(13)
    cats = ["Cloud", "Software", "Travel", "Supplies", "Marketing", "Utilities"]
    start = date(2026, 1, 5)
    rows = []
    for i in range(310):
        c = cats[i % len(cats)]
        rows.append({
            "Date": (start + timedelta(days=i % 300)).isoformat(),
            "Category": c,
            "Description": f"{c} Item {i % 15}",
            "Amount": round(rng.uniform(15.0, 650.0), 2),
        })
        if i in (99, 199, 299):
            rows.append({"Date": "", "Category": "Total", "Description": "Total", "Amount": 99999.0})
    pd.DataFrame(rows).to_csv(os.path.join(OUT_DIR, "expenses.csv"), index=False)


def make_messy_xlsx():
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "MessySheet"
    ws.append(["ACME Corp Q1 Sales Report"])
    ws.append(["Generated automatically"])
    ws.append(["Bill No", "Date", "Product", "Qty", "Amount"])
    ws.append(["INV-1", "2026-03-01", "Laptop", 1, "1,250.50"])
    ws.append([None, None, None, None, None])
    ws.append(["INV-2", "15/03/2026", "Mouse", 2, "49.50"])
    ws.append(["INV-3", "Mar 20, 2026", "Keyboard", 1, "120.00"])
    ws.append(["", "", "Grand Total", 4, "1,420.00"])
    wb.save(os.path.join(OUT_DIR, "messy.xlsx"))


def make_error_files():
    with open(os.path.join(OUT_DIR, "broken.xlsx"), "wb") as f:
        f.write(b"NOT_A_REAL_XLSX_ARCHIVE_123456")
    with open(os.path.join(OUT_DIR, "empty.csv"), "wb") as f:
        f.write(b"")


if __name__ == "__main__":
    make_sales_1000()
    make_marks_1000()
    make_attendance_csv()
    make_expenses_csv()
    make_messy_xlsx()
    make_error_files()
    print("Generated test datasets in", OUT_DIR)
