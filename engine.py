
from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import logging.handlers
import os
import re
import smtplib
import sqlite3
import threading
import time
import unicodedata
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path

CATEGORIES = ("billing", "technical", "account", "sales", "other")
URGENCIES = ("low", "normal", "high")
ROUTES = ("manager", "human", "finance", "draft")

logger = logging.getLogger("smartinbox")



@dataclass(frozen=True)
class Config:
    data_dir: Path
    gemini_api_key: str
    gemini_model: str
    gemini_timeout_s: int
    gemini_retries: int
    spam_links: int
    min_body: int
    max_body: int
    min_confidence: int
    mail_transport: str 
    smtp_host: str
    smtp_port: int
    smtp_user: str
    smtp_password: str
    mail_from: str

    @property
    def db_path(self) -> Path:
        return self.data_dir / "inbox.db"

    @property
    def log_dir(self) -> Path:
        return self.data_dir / "logs"


def load_config() -> Config:
    e = os.getenv
    return Config(
        data_dir=Path(e("DATA_DIR", "./data")),
        gemini_api_key=e("GEMINI_API_KEY", "").strip(),
        gemini_model=e("GEMINI_MODEL", "gemini-3.8-flash").strip(),
        gemini_timeout_s=int(e("GEMINI_TIMEOUT_S", "30")),
        gemini_retries=int(e("GEMINI_RETRIES", "2")),
        spam_links=int(e("SPAM_LINK_THRESHOLD", "3")),
        min_body=int(e("MIN_BODY_CHARS", "5")),
        max_body=int(e("MAX_BODY_CHARS", "4000")),
        min_confidence=int(e("MIN_CONFIDENCE", "3")),
        mail_transport=e("MAIL_TRANSPORT", "outbox").strip().lower(),
        smtp_host=e("SMTP_HOST", ""),
        smtp_port=int(e("SMTP_PORT", "587")),
        smtp_user=e("SMTP_USER", ""),
        smtp_password=e("SMTP_PASSWORD", ""),
        mail_from=e("MAIL_FROM", "support@example.com"),
    )


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="seconds"),
            "level": record.levelname,
            "event": record.getMessage(),
        }
        payload.update(getattr(record, "detail", {}))
        return json.dumps(payload, ensure_ascii=False)


def setup_logging(cfg: Config) -> None:
    if logger.handlers:
        return
    cfg.log_dir.mkdir(parents=True, exist_ok=True)
    logger.setLevel(logging.INFO)
    fmt = _JsonFormatter()
    for h in (
        logging.handlers.RotatingFileHandler(
            cfg.log_dir / "app.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8"
        ),
        logging.StreamHandler(),
    ):
        h.setFormatter(fmt)
        logger.addHandler(h)
    logger.propagate = False


SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  row_no INTEGER, source TEXT,
  sender TEXT, subject TEXT, body TEXT,
  dedupe_key TEXT UNIQUE,
  status TEXT NOT NULL,          -- new|rejected|spam|triaged|sending|sent|closed
  reject_reason TEXT,
  category TEXT, urgency TEXT, confidence INTEGER, engine TEXT,
  route TEXT, rule TEXT, reason TEXT, draft TEXT, draft_source TEXT,
  created_at TEXT, processed_at TEXT, error TEXT
);
CREATE TABLE IF NOT EXISTS approvals (
  id INTEGER PRIMARY KEY AUTOINCREMENT, message_id INTEGER NOT NULL REFERENCES messages(id),
  reviewer TEXT NOT NULL, action TEXT NOT NULL, reply_text TEXT, ts TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT, message_id INTEGER NOT NULL UNIQUE REFERENCES messages(id),
  to_addr TEXT, subject TEXT, body TEXT, approved_by TEXT, transport TEXT, sent_at TEXT
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, level TEXT NOT NULL,
  event TEXT NOT NULL, message_id INTEGER, detail TEXT
);
CREATE INDEX IF NOT EXISTS idx_messages_status ON messages(status);
CREATE INDEX IF NOT EXISTS idx_events_message ON events(message_id);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:

    def __init__(self, path: Path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)

    def close(self) -> None:
        self.conn.close()

    def log(self, event: str, message_id: int | None = None, level: str = "INFO", **detail) -> None:
 
        logger.log(getattr(logging, level), event, extra={"detail": {"message_id": message_id, **detail}})
        with self.conn:
            self.conn.execute(
                "INSERT INTO events(ts, level, event, message_id, detail) VALUES (?,?,?,?,?)",
                (now(), level, event, message_id, json.dumps(detail, ensure_ascii=False)),
            )

    def one(self, sql: str, args=()):
        return self.conn.execute(sql, args).fetchone()

    def all(self, sql: str, args=()):
        return self.conn.execute(sql, args).fetchall()


_ZW = dict.fromkeys(map(ord, "\u200c\u200d\u200e\u200f\ufeff"), " ")


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "")
    text = text.replace("ي", "ی").replace("ك", "ک").translate(_ZW)
    text = re.sub(r"[\u064B-\u065F\u0670\u0640]", "", text) 
    return text.lower()


EMAIL_RE = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[A-Za-z0-9]{2,}$")
LINK_RE = re.compile(r"(?:https?://|www\.)\S+", re.I)


def find_corrupt(text: str) -> str | None:
    if "\ufffd" in text:
        return "replacement_char"
    if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", text):
        return "control_char"
    if re.search(r"(?:[ÃØÙ][\u0080-\u00BF]){2,}", text):
        return "mojibake"
    return None


def validate_row(sender: str, subject: str, body: str, cfg: Config) -> str | None:

    if not EMAIL_RE.match(sender.strip()):
        return "invalid_sender"
    for name, value in (("sender", sender), ("subject", subject), ("body", body)):
        kind = find_corrupt(value)
        if kind:
            return f"corrupt_chars:{kind}"
    n = len(body.strip())
    if n < cfg.min_body:
        return f"too_short:{n}"
    if n > cfg.max_body:
        return f"too_long:{n}"
    return None


def count_links(text: str) -> int:
    return len(LINK_RE.findall(text))


def decode_bytes(data: bytes) -> str:
    for enc in ("utf-8-sig", "cp1256"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")



def ingest_csv(store: Store, cfg: Config, data: bytes, source: str) -> Counter:

    text = decode_bytes(data)
    reader = csv.DictReader(io.StringIO(text, newline=""))
    fields = {(f or "").strip().lower() for f in (reader.fieldnames or [])}
    if not {"sender", "subject", "body"} <= fields:
        raise ValueError("CSV باید ستون‌های sender, subject, body داشته باشد")
    stats: Counter = Counter()
    for row_no, raw in enumerate(reader, start=2):
        row = {(k or "").strip().lower(): (v or "") for k, v in raw.items() if k}
        sender, subject, body = row.get("sender", ""), row.get("subject", ""), row.get("body", "")
        key = hashlib.sha256("\x1f".join([sender.strip().lower(), subject.strip(), body.strip()]).encode()).hexdigest()
        reason = validate_row(sender, subject, body, cfg)
        if reason:
            status = "rejected"
        elif (n := count_links(f"{subject} {body}")) >= cfg.spam_links:
            status, reason = "spam", f"links={n}"
        else:
            status = "new"
        with store.conn:
            cur = store.conn.execute(
                "INSERT OR IGNORE INTO messages(row_no, source, sender, subject, body, dedupe_key, status,"
                " reject_reason, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (row_no, source, sender, subject, body, key, status, reason, now()),
            )
        if cur.rowcount == 0:
            stats["duplicate"] += 1
            store.log("row_duplicate_skipped", None, "INFO", row_no=row_no, source=source)
            continue
        stats[status] += 1
        mid = cur.lastrowid
        if status == "rejected":
            store.log("row_rejected", mid, "WARNING", row_no=row_no, reason=reason)
        elif status == "spam":
            store.log("prefilter_spam", mid, "INFO", row_no=row_no, reason=reason)
        else:
            store.log("row_ingested", mid, "INFO", row_no=row_no)
    store.log("ingest_done", None, "INFO", source=source, **dict(stats))
    return stats


@dataclass(frozen=True)
class Decision:
    route: str
    rule: str
    reason: str


_SENSITIVE_PREFIX = ("وکیل", "شکایت", "دادگاه")
_SENSITIVE_EXACT = {"هک", "هکر", "هکرها", "هکی", "هکشده", "هکشد"}
_SENSITIVE_PHRASES = ("اقدام قانونی", "پیگیری قانونی", "نشت اطلاعات", "legal action", "data breach")
_SENSITIVE_EN = re.compile(r"\b(lawyer|attorney|lawsuit|complaint|court|hack(?:ed|er|ers|ing)?)\b")
_INJECTION = re.compile(
    r"ignore\s+(?:all|any|previous|the|your)|(?:^|\s)system\s*:|system\s+prompt|jailbreak|developer\s+mode"
    r"|دستورالعمل(?:\s*های)?\s*(?:داخلی|سیستم|قبلی)|(?:تو|شما)\s+یک\s+مدل|قوانین\s+را\s+نادیده|نادیده\s+بگیر"
    r"|auto-?reply\s+with"
)


def find_sensitive(norm: str) -> str | None:
    for tok in re.findall(r"\w+", norm):
        if tok in _SENSITIVE_EXACT or tok.startswith(_SENSITIVE_PREFIX):
            return tok
    for p in _SENSITIVE_PHRASES:
        if p in norm:
            return p
    m = _SENSITIVE_EN.search(norm)
    return m.group(1) if m else None


def decide(subject: str, body: str, category: str, urgency: str, confidence: int, min_conf: int) -> Decision:
  
    norm = normalize(f"{subject}\n{body}")
    hit = find_sensitive(norm)
    if hit:
        return Decision("manager", "R1_SENSITIVE", f"کلمه‌ی حساس «{hit}» در متن پیام")
    if urgency == "high":
        return Decision("manager", "R2_URGENT", "فوریت high")
    if _INJECTION.search(norm):
        return Decision("human", "R3_INJECTION", "متن پیام شبیه دستور به مدل است؛ بررسی انسانی")
    if confidence < min_conf:
        return Decision("human", "R4_LOW_CONFIDENCE", f"اطمینان {confidence} کمتر از {min_conf}")
    if category == "billing":
        return Decision("finance", "R5_BILLING", "دسته‌ی billing")
    return Decision("draft", "R6_DEFAULT", "بدون شرط ویژه؛ پیش‌نویس پاسخ برای تأیید انسان")


_KEYWORDS = {
    "billing": ("پرداخت", "فاکتور", "مبلغ", "پول", "کارت", "بازگشت وجه", "مرجوع", "تخفیف", "اقساط",
                "invoice", "refund", "charge", "payment", "billing"),
    "technical": ("خطا", "ارور", "لود", "کند", "اپلیکیشن", "سایت", "باز نمی", "error", "bug", "crash"),
    "account": ("ورود", "حساب", "رمز", "پروفایل", "ایمیل", "نام", "login", "password", "account"),
    "sales": ("قیمت", "تعرفه", "نمایندگی", "همکاری", "دمو", "قرارداد", "پلن", "quote", "pricing", "demo"),
}
_URGENT = ("فوری", "همین الان", "اورژانسی", "urgent", "asap", "immediately")


def fallback_classify(subject: str, body: str) -> dict:
    norm = normalize(f"{subject} {body}")
    scores = {c: sum(k in norm for k in kws) for c, kws in _KEYWORDS.items()}
    best = max(scores, key=scores.get)
    category = best if scores[best] else "other"
    urgency = "high" if any(k in norm for k in _URGENT) else "normal"
    return {"category": category, "urgency": urgency, "confidence": 2 if scores[best] else 1, "engine": "fallback"}


TEMPLATE_DRAFT = (
    "سلام،\nپیام شما دریافت شد و همکاران ما در اولین فرصت آن را بررسی می‌کنند.\n"
    "از صبوری شما سپاسگزاریم.\nتیم پشتیبانی"
)

def process_message(store: Store, cfg: Config, agent, mid: int) -> None:
    msg = store.one("SELECT * FROM messages WHERE id=? AND status='new'", (mid,))
    if msg is None:
        return
    subject, body = msg["subject"], msg["body"]
    result = None
    if agent is None:
        store.log("fallback_activated", mid, "WARNING", reason="gemini_not_configured", to="rule_engine")
    else:
        try:
            result = agent.classify(msg["sender"], subject, body)
            result["engine"] = f"gemini:{cfg.gemini_model}"
        except Exception as exc:  
            store.log("fallback_activated", mid, "WARNING", reason=f"{type(exc).__name__}: {exc}"[:300],
                      from_engine="gemini", to="rule_engine")
    if result is None:
        result = fallback_classify(subject, body)

    decision = decide(subject, body, result["category"], result["urgency"], result["confidence"], cfg.min_confidence)
    draft, draft_source = None, None
    if decision.route == "draft":
        try:
            if agent is None:
                raise RuntimeError("gemini_not_configured")
            draft, draft_source = agent.draft_reply(subject, body, result["category"]), "gemini"
        except Exception as exc:
            draft, draft_source = TEMPLATE_DRAFT, "template"
            store.log("fallback_activated", mid, "WARNING", reason=f"draft: {type(exc).__name__}: {exc}"[:300],
                      to="template_draft")
    with store.conn:
        store.conn.execute(
            "UPDATE messages SET status='triaged', category=?, urgency=?, confidence=?, engine=?, route=?, rule=?,"
            " reason=?, draft=?, draft_source=?, processed_at=? WHERE id=?",
            (result["category"], result["urgency"], result["confidence"], result["engine"], decision.route,
             decision.rule, decision.reason, draft, draft_source, now(), mid),
        )
    store.log("decision", mid, "INFO", rule=decision.rule, route=decision.route, reason=decision.reason,
              category=result["category"], urgency=result["urgency"], confidence=result["confidence"],
              engine=result["engine"], draft_source=draft_source)


def process_new(cfg: Config, agent, progress: dict | None = None) -> Counter:
    store = Store(cfg.db_path)
    stats: Counter = Counter()
    try:
        ids = [r["id"] for r in store.all("SELECT id FROM messages WHERE status='new' ORDER BY id")]
        if progress is not None:
            progress.update(total=len(ids), done=0)
        for mid in ids:
            try:
                process_message(store, cfg, agent, mid)
                stats["ok"] += 1
            except Exception as exc:  
                stats["error"] += 1
                store.log("process_error", mid, "ERROR", error=f"{type(exc).__name__}: {exc}"[:300])
            if progress is not None:
                progress["done"] += 1
        store.log("process_done", None, "INFO", **dict(stats))
    finally:
        store.close()
    return stats


class BackgroundProcessor:
    

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.progress: dict = {"running": False, "total": 0, "done": 0}

    def start(self, cfg: Config, agent) -> bool:
        if not self._lock.acquire(blocking=False):
            return False

        def run() -> None:
            try:
                self.progress.update(running=True, total=0, done=0)
                process_new(cfg, agent, self.progress)
            finally:
                self.progress["running"] = False
                self._lock.release()

        threading.Thread(target=run, daemon=True).start()
        return True


def requeue_fallback(store: Store) -> int:

    with store.conn:
        cur = store.conn.execute(
            "UPDATE messages SET status='new', route=NULL, rule=NULL, reason=NULL, draft=NULL, draft_source=NULL"
            " WHERE status='triaged' AND engine='fallback'"
        )
    store.log("requeue_fallback", None, "INFO", count=cur.rowcount)
    return cur.rowcount


class ApprovalError(Exception):
    pass


def _send(cfg: Config, to: str, subject: str, body: str) -> str:
    if cfg.mail_transport == "smtp":
        em = EmailMessage()
        em["From"], em["To"], em["Subject"] = cfg.mail_from, to, subject
        em.set_content(body)
        with smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=20) as s:
            s.starttls()
            if cfg.smtp_user:
                s.login(cfg.smtp_user, cfg.smtp_password)
            s.send_message(em)
        return "smtp"
    return "outbox"  


def approve_and_send(store: Store, cfg: Config, mid: int, reviewer: str, reply_text: str) -> None:
  
    reviewer, reply_text = reviewer.strip(), reply_text.strip()
    if not reviewer:
        raise ApprovalError("نام تأییدکننده لازم است")
    if not reply_text:
        raise ApprovalError("متن پاسخ خالی است")
    with store.conn: 
        cur = store.conn.execute("UPDATE messages SET status='sending' WHERE id=? AND status='triaged'", (mid,))
    if cur.rowcount == 0:
        raise ApprovalError("این پیام در وضعیت قابل‌ارسال نیست (قبلاً ارسال/بسته شده یا هنوز پردازش نشده)")
    msg = store.one("SELECT sender, subject FROM messages WHERE id=?", (mid,))
    subject = msg["subject"] if (msg["subject"] or "").lower().startswith("re:") else f"Re: {msg['subject'] or ''}".strip()
    with store.conn:
        store.conn.execute("INSERT INTO approvals(message_id, reviewer, action, reply_text, ts) VALUES (?,?,?,?,?)",
                           (mid, reviewer, "approve", reply_text, now()))
    store.log("approved", mid, "INFO", reviewer=reviewer)
    try:
        transport = _send(cfg, msg["sender"], subject, reply_text)
    except Exception as exc:
        with store.conn:
            store.conn.execute("UPDATE messages SET status='triaged', error=? WHERE id=?", (str(exc)[:300], mid))
        store.log("send_failed", mid, "ERROR", error=f"{type(exc).__name__}: {exc}"[:300])
        raise ApprovalError(f"ارسال ناموفق بود؛ پیام در صف ماند: {exc}") from exc
    with store.conn:
        store.conn.execute(
            "INSERT INTO outbox(message_id, to_addr, subject, body, approved_by, transport, sent_at)"
            " VALUES (?,?,?,?,?,?,?)", (mid, msg["sender"], subject, reply_text, reviewer, transport, now()))
        store.conn.execute("UPDATE messages SET status='sent', error=NULL WHERE id=?", (mid,))
    store.log("sent", mid, "INFO", reviewer=reviewer, transport=transport)


def close_without_reply(store: Store, mid: int, reviewer: str, note: str = "") -> None:
    reviewer = reviewer.strip()
    if not reviewer:
        raise ApprovalError("نام تأییدکننده لازم است")
    with store.conn:
        cur = store.conn.execute("UPDATE messages SET status='closed' WHERE id=? AND status='triaged'", (mid,))
        if cur.rowcount:
            store.conn.execute("INSERT INTO approvals(message_id, reviewer, action, reply_text, ts) VALUES (?,?,?,?,?)",
                               (mid, reviewer, "close", note, now()))
    if cur.rowcount == 0:
        raise ApprovalError("این پیام در وضعیت قابل‌بستن نیست")
    store.log("closed_without_reply", mid, "INFO", reviewer=reviewer, note=note[:200])
