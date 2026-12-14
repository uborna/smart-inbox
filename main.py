"""صندوق پیام هوشمند: وب‌اپ Flask و CLI.
اجرا:  python main.py serve | ingest messages.csv | process"""
from __future__ import annotations

import argparse
import hmac
import os
import secrets
import sys

from dotenv import load_dotenv

load_dotenv()

from flask import Flask, Response, abort, flash, jsonify, redirect, render_template, request, session, url_for

import engine
from agent import build_agent
from engine import ApprovalError, Store, load_config

STATUS_LABELS = {"new": "در صف پردازش", "rejected": "ردشده", "spam": "اسپم", "triaged": "منتظر انسان",
                 "sending": "در حال ارسال", "sent": "ارسال‌شده", "closed": "بسته‌شده"}
ROUTE_LABELS = {"manager": "مدیر", "human": "بازبینی انسان", "finance": "تیم مالی", "draft": "پیش‌نویس"}
ROUTE_ICONS = {"manager": "briefcase", "human": "eye", "finance": "wallet", "draft": "pen"}
CATEGORY_LABELS = {"billing": "مالی", "technical": "فنی", "account": "حساب کاربری", "sales": "فروش", "other": "سایر"}
URGENCY_LABELS = {"low": "کم", "normal": "عادی", "high": "فوری"}


def create_app() -> Flask:
    cfg = load_config()
    engine.setup_logging(cfg)
    app = Flask(__name__)
    app.config.update(SECRET_KEY=os.getenv("SECRET_KEY") or secrets.token_hex(32), MAX_CONTENT_LENGTH=5 * 1024 * 1024)
    agent = build_agent(cfg)
    processor = engine.BackgroundProcessor()
    user, password = os.getenv("APP_USER", "admin"), os.getenv("APP_PASSWORD", "")
    if not password:
        engine.logger.warning("APP_PASSWORD تنظیم نشده؛ رابط وب بدون رمز است (فقط برای توسعه)")
    app.jinja_env.globals.update(status_labels=STATUS_LABELS, route_labels=ROUTE_LABELS, route_icons=ROUTE_ICONS,
                                 category_labels=CATEGORY_LABELS, urgency_labels=URGENCY_LABELS)

    def db() -> Store:
        return Store(cfg.db_path)

    @app.before_request
    def guard():
        if request.endpoint == "health":
            return None
        if password:
            a = request.authorization
            ok = a and hmac.compare_digest(a.username or "", user) and hmac.compare_digest(a.password or "", password)
            if not ok:
                return Response("نیاز به ورود", 401, {"WWW-Authenticate": 'Basic realm="Smart Inbox"'})
        if request.method == "POST":
            sent = request.form.get("csrf", "")
            if not sent or not hmac.compare_digest(sent, session.get("csrf", "")):
                abort(400, "CSRF token نامعتبر")
        return None

    @app.context_processor
    def inject_csrf():
        session.setdefault("csrf", secrets.token_hex(16))
        return {"csrf": session["csrf"], "gemini_on": agent is not None, "model": cfg.gemini_model}

    def reviewer_name() -> str:
        return (request.authorization.username if request.authorization else request.form.get("reviewer", "")).strip()

    @app.get("/health")
    def health():
        return jsonify(status="ok")

    @app.get("/")
    def index():
        s = db()
        try:
            counts = {r["status"]: r["n"] for r in s.all("SELECT status, COUNT(*) n FROM messages GROUP BY status")}
            status, route = request.args.get("status", ""), request.args.get("route", "")
            sql, args = "SELECT * FROM messages WHERE 1=1", []
            if status in STATUS_LABELS:
                sql += " AND status=?"; args.append(status)
            if route in ROUTE_LABELS:
                sql += " AND route=?"; args.append(route)
            rows = s.all(sql + " ORDER BY id DESC LIMIT 300", args)
            routes = {r["route"]: r["n"] for r in s.all(
                "SELECT route, COUNT(*) n FROM messages WHERE route IS NOT NULL GROUP BY route")}
            fb = s.one("SELECT COUNT(*) n FROM messages WHERE engine='fallback' AND status='triaged'")["n"]
            return render_template("index.html", rows=rows, counts=counts, routes=routes, status=status,
                                   route=route, fallback_pending=fb)
        finally:
            s.close()

    @app.post("/upload")
    def upload():
        f = request.files.get("file")
        if not f or not f.filename:
            flash("فایلی انتخاب نشد", "err")
            return redirect(url_for("index"))
        s = db()
        try:
            stats = engine.ingest_csv(s, cfg, f.read(), source=os.path.basename(f.filename))
            flash("ورودی: " + "، ".join(f"{k}={v}" for k, v in stats.items()), "ok")
        except ValueError as exc:
            s.log("ingest_failed", None, "ERROR", error=str(exc))
            flash(str(exc), "err")
        finally:
            s.close()
        return redirect(url_for("index"))

    @app.post("/process")
    def process():
        flash("پردازش شروع شد" if processor.start(cfg, agent) else "پردازش از قبل در حال اجراست", "ok")
        return redirect(url_for("index"))

    @app.get("/progress.json")
    def progress():
        return jsonify(processor.progress)

    @app.post("/requeue-fallback")
    def requeue():
        s = db()
        try:
            flash(f"{engine.requeue_fallback(s)} پیام دوباره در صف قرار گرفت", "ok")
        finally:
            s.close()
        return redirect(url_for("index"))

    @app.get("/messages/<int:mid>")
    def detail(mid: int):
        s = db()
        try:
            m = s.one("SELECT * FROM messages WHERE id=?", (mid,))
            if m is None:
                abort(404)
            events = s.all("SELECT * FROM events WHERE message_id=? ORDER BY id", (mid,))
            approvals = s.all("SELECT * FROM approvals WHERE message_id=? ORDER BY id", (mid,))
            return render_template("detail.html", m=m, events=events, approvals=approvals,
                                   fixed_reviewer=request.authorization.username if request.authorization else "")
        finally:
            s.close()

    @app.post("/messages/<int:mid>/approve")
    def approve(mid: int):
        s = db()
        try:
            engine.approve_and_send(s, cfg, mid, reviewer_name(), request.form.get("reply_text", ""))
            flash("تأیید و ارسال شد", "ok")
        except ApprovalError as exc:
            flash(str(exc), "err")
        finally:
            s.close()
        return redirect(url_for("detail", mid=mid))

    @app.post("/messages/<int:mid>/close")
    def close(mid: int):
        s = db()
        try:
            engine.close_without_reply(s, mid, reviewer_name(), request.form.get("note", ""))
            flash("بدون پاسخ بسته شد", "ok")
        except ApprovalError as exc:
            flash(str(exc), "err")
        finally:
            s.close()
        return redirect(url_for("detail", mid=mid))

    @app.get("/logs")
    def logs():
        level = request.args.get("level", "")
        s = db()
        try:
            sql, args = "SELECT * FROM events", []
            if level in ("INFO", "WARNING", "ERROR"):
                sql += " WHERE level=?"; args.append(level)
            return render_template("logs.html", events=s.all(sql + " ORDER BY id DESC LIMIT 500", args), level=level)
        finally:
            s.close()

    @app.get("/outbox")
    def outbox():
        s = db()
        try:
            return render_template("outbox.html", rows=s.all("SELECT * FROM outbox ORDER BY id DESC LIMIT 300"))
        finally:
            s.close()

    return app


def cli() -> int:
    p = argparse.ArgumentParser(description="Smart Inbox")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve")
    sub.add_parser("process")
    ing = sub.add_parser("ingest")
    ing.add_argument("csv")
    args = p.parse_args()
    cfg = load_config()
    engine.setup_logging(cfg)
    if args.cmd == "serve":
        create_app().run(host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
    elif args.cmd == "ingest":
        s = Store(cfg.db_path)
        try:
            with open(args.csv, "rb") as fh:
                print(dict(engine.ingest_csv(s, cfg, fh.read(), os.path.basename(args.csv))))
        finally:
            s.close()
    elif args.cmd == "process":
        print(dict(engine.process_new(cfg, build_agent(cfg))))
    return 0


# برای gunicorn:  gunicorn "main:create_app()"
if __name__ == "__main__":
    sys.exit(cli())
