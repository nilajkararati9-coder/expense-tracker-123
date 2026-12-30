import math
import os
import secrets
import sqlite3
from contextlib import closing
from datetime import date
from decimal import Decimal, InvalidOperation

from flask import (Flask, abort, flash, redirect, render_template,
                   request, session, url_for)

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)

DATABASE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "expenses.db")
CATEGORIES = ["Food", "Travel", "Bills", "Shopping", "Health", "Education", "Other"]
PAYMENT_MODES = ["Cash", "UPI", "Debit Card", "Credit Card", "Net Banking"]
SORT_OPTIONS = {
    "date_desc": "date DESC, id DESC",
    "date_asc": "date ASC, id ASC",
    "amount_desc": "amount DESC, id DESC",
    "amount_asc": "amount ASC, id ASC",
}
PER_PAGE = 5
NEAR_LIMIT = 80          # warn at 80% of a budget
MAX_AMOUNT = 10_000_000  # rupees


# ---------- Database (amounts are stored in paise) ----------
def query(sql, params=()):
    with closing(sqlite3.connect(DATABASE)) as conn, conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(sql, params).fetchall()


def init_db():
    query("""
        CREATE TABLE IF NOT EXISTS expense_records (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            title        TEXT NOT NULL,
            category     TEXT NOT NULL,
            amount       INTEGER NOT NULL CHECK (amount > 0),
            date         TEXT NOT NULL,
            payment_mode TEXT NOT NULL
        )
    """)
    query("""
        CREATE TABLE IF NOT EXISTS income (
            id     INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT NOT NULL,
            amount INTEGER NOT NULL CHECK (amount > 0),
            date   TEXT NOT NULL
        )
    """)
    query("""
        CREATE TABLE IF NOT EXISTS budgets (
            category TEXT PRIMARY KEY,
            amount   INTEGER NOT NULL CHECK (amount > 0)
        )
    """)


# ---------- Security and formatting ----------
def csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_hex(16)
    return session["csrf_token"]


app.jinja_env.globals["csrf_token"] = csrf_token


@app.before_request
def check_csrf():
    if request.method == "POST":
        expected = session.get("csrf_token", "")
        received = request.form.get("csrf_token", "")
        if not expected or not secrets.compare_digest(received.encode(), expected.encode()):
            abort(400)


@app.template_filter("money")
def money(paise):
    sign = "-" if paise < 0 else ""
    return f"{sign}₹{abs(paise) / 100:,.2f}"


# ---------- Validation ----------
def parse_amount(text):
    """Return the amount in paise, or None if invalid."""
    try:
        value = Decimal(text.strip())
    except InvalidOperation:
        return None
    if not value.is_finite() or not 0 < value <= MAX_AMOUNT:
        return None
    if value != value.quantize(Decimal("0.01")):
        return None
    return int(value * 100)


def parse_date(text):
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        return None


def read_expense():
    data = {
        "title": request.form.get("title", "").strip(),
        "category": request.form.get("category", ""),
        "amount": parse_amount(request.form.get("amount", "")),
        "date": parse_date(request.form.get("date", "")),
        "payment_mode": request.form.get("payment_mode", ""),
    }
    valid = (all(data.values())
             and data["category"] in CATEGORIES
             and data["payment_mode"] in PAYMENT_MODES)
    return data if valid else None


def get_expense(expense_id):
    rows = query("SELECT * FROM expense_records WHERE id = ?", (expense_id,))
    if not rows:
        abort(404)
    return rows[0]


def show_form(template, form):
    return render_template(template, form=form, categories=CATEGORIES,
                           modes=PAYMENT_MODES, today=date.today().isoformat())


# ---------- Home: dashboard and expense list ----------
@app.route("/")
def index():
    keys = ("q", "category", "month", "start", "end", "sort", "dash")
    filters = {key: request.args.get(key, "").strip() for key in keys}
    dash = filters["dash"] or date.today().strftime("%Y-%m")

    conditions, params = [], []
    rules = [
        ("q", "title LIKE ?", f"%{filters['q']}%"),
        ("category", "category = ?", filters["category"]),
        ("month", "substr(date, 1, 7) = ?", filters["month"]),
        ("start", "date >= ?", filters["start"]),
        ("end", "date <= ?", filters["end"]),
    ]
    for key, condition, value in rules:
        if filters[key]:
            conditions.append(condition)
            params.append(value)

    where = "WHERE " + " AND ".join(conditions) if conditions else ""
    order = SORT_OPTIONS.get(filters["sort"], SORT_OPTIONS["date_desc"])

    summary = query(
        f"SELECT COUNT(*) AS n, COALESCE(SUM(amount), 0) AS total "
        f"FROM expense_records {where}", params)[0]
    pages = max(1, math.ceil(summary["n"] / PER_PAGE))
    page = min(max(request.args.get("page", 1, type=int), 1), pages)
    expenses = query(
        f"SELECT * FROM expense_records {where} ORDER BY {order} LIMIT ? OFFSET ?",
        params + [PER_PAGE, (page - 1) * PER_PAGE])

    # Dashboard for the selected month
    by_category = query("""
        SELECT category, SUM(amount) AS total FROM expense_records
        WHERE substr(date, 1, 7) = ? GROUP BY category ORDER BY total DESC
    """, (dash,))
    month_total = sum(row["total"] for row in by_category)
    highest = query("""
        SELECT * FROM expense_records WHERE substr(date, 1, 7) = ?
        ORDER BY amount DESC LIMIT 1
    """, (dash,))

    spent = {row["category"]: row["total"] for row in by_category}
    budgets = []
    for row in query("SELECT * FROM budgets ORDER BY category"):
        used = spent.get(row["category"], 0)
        percent = used * 100 / row["amount"]
        if percent > 100:
            status, color = "Budget exceeded", "danger"
        elif percent == 100:
            status, color = "Budget reached", "danger"
        elif percent >= NEAR_LIMIT:
            status, color = "Near budget", "warning"
        else:
            status, color = "Within budget", "success"
        budgets.append({"category": row["category"], "limit": row["amount"],
                        "used": used, "percent": percent,
                        "status": status, "color": color})

    balance = query("""
        SELECT (SELECT COALESCE(SUM(amount), 0) FROM income) AS income,
               (SELECT COALESCE(SUM(amount), 0) FROM expense_records) AS expense
    """)[0]
    incomes = query("SELECT * FROM income ORDER BY date DESC, id DESC")

    return render_template(
        "index.html", expenses=expenses, summary=summary, filters=filters,
        page=page, pages=pages, dash=dash, by_category=by_category,
        month_total=month_total, highest=highest[0] if highest else None,
        budgets=budgets, balance=balance, incomes=incomes,
        categories=CATEGORIES, today=date.today().isoformat())


# ---------- Expenses ----------
@app.route("/add", methods=["GET", "POST"])
def add():
    if request.method == "POST":
        data = read_expense()
        if data:
            query("""
                INSERT INTO expense_records (title, category, amount, date, payment_mode)
                VALUES (:title, :category, :amount, :date, :payment_mode)
            """, data)
            flash("Expense added.", "success")
            return redirect(url_for("index", dash=data["date"][:7]))
        flash("Fill in all fields. Amount must be positive (maximum 2 decimals).", "warning")

    return show_form("add.html", request.form)


@app.route("/edit/<int:expense_id>", methods=["GET", "POST"])
def edit(expense_id):
    row = get_expense(expense_id)

    if request.method == "POST":
        data = read_expense()
        if data:
            query("""
                UPDATE expense_records
                SET title = :title, category = :category, amount = :amount,
                    date = :date, payment_mode = :payment_mode
                WHERE id = :id
            """, {**data, "id": expense_id})
            flash("Expense updated.", "success")
            return redirect(url_for("index", dash=data["date"][:7]))
        flash("Fill in all fields. Amount must be positive (maximum 2 decimals).", "warning")
        return show_form("edit.html", request.form)

    form = {**dict(row), "amount": f"{row['amount'] / 100:.2f}"}
    return show_form("edit.html", form)


@app.route("/delete/<int:expense_id>", methods=["POST"])
def delete(expense_id):
    get_expense(expense_id)
    query("DELETE FROM expense_records WHERE id = ?", (expense_id,))
    flash("Expense deleted.", "success")
    return redirect(url_for("index"))


# ---------- Income and budgets ----------
@app.route("/income/add", methods=["POST"])
def add_income():
    source = request.form.get("source", "").strip()
    amount = parse_amount(request.form.get("amount", ""))
    day = parse_date(request.form.get("date", ""))

    if source and amount and day:
        query("INSERT INTO income (source, amount, date) VALUES (?, ?, ?)",
              (source, amount, day))
        flash("Income added.", "success")
    else:
        flash("Enter a source, a positive amount and a date.", "warning")
    return redirect(url_for("index"))


@app.route("/income/delete/<int:income_id>", methods=["POST"])
def delete_income(income_id):
    query("DELETE FROM income WHERE id = ?", (income_id,))
    flash("Income deleted.", "success")
    return redirect(url_for("index"))


@app.route("/budget", methods=["POST"])
def set_budget():
    category = request.form.get("category", "")
    text = request.form.get("amount", "").strip()
    amount = parse_amount(text)

    if category not in CATEGORIES:
        flash("Select a valid category.", "warning")
    elif not text:
        query("DELETE FROM budgets WHERE category = ?", (category,))
        flash(f"{category} budget removed.", "success")
    elif amount:
        query("INSERT OR REPLACE INTO budgets (category, amount) VALUES (?, ?)",
              (category, amount))
        flash(f"{category} budget saved.", "success")
    else:
        flash("Budget must be a positive amount.", "warning")
    return redirect(url_for("index"))


init_db()

if __name__ == "__main__":
    app.run(debug=os.environ.get("FLASK_DEBUG") == "1")