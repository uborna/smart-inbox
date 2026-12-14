<div dir="rtl">

[English](README.md) | **فارسی**

# صندوق پیام هوشمند (Smart Inbox)

یک وب‌اپ کوچک برای دسته‌بندی پیام‌های مشتریان. فایل CSV را می‌خواند، هر ردیف را اعتبارسنجی می‌کند، اسپم را بدون هوش مصنوعی کنار می‌گذارد، بقیه را با Gemini دسته‌بندی می‌کند و با یک **جدول تصمیم ثابت در کد** مسیرشان را مشخص می‌کند. **هیچ پاسخی بدون تأیید صریح یک انسان ارسال نمی‌شود.**

اگر Gemini از کار بیفتد یا تنظیم نشده باشد، یک موتور جایگزین مبتنی بر کلیدواژه جای آن را می‌گیرد و هیچ پیامی گم نمی‌شود.

رابط کاربری فارسی (راست‌به‌چپ) با طراحی شیشه‌ای مایع، حالت تیره و روشن، و سازگار با موبایل است.

## روش کار

1. **ورود پیام‌ها:** یک CSV با ستون‌های `sender`، `subject` و `body` بارگذاری کنید.
   هر ردیف بررسی می‌شود (فرستنده، نویسه‌های خراب، طول ۵ تا ۴۰۰۰). ردیف تکراری فقط یک‌بار ذخیره می‌شود و هر ردیف با وضعیتش در دیتابیس می‌ماند.
2. **فیلتر اسپم:** پیامی با ۳ لینک یا بیشتر اسپم است و هرگز به مدل داده نمی‌شود.
3. **دسته‌بندی:** Gemini خروجی بسته می‌دهد: `category` (billing، technical، account، sales، other)، `urgency` (low، normal، high) و `confidence` (۱ تا ۵). هر مقدار دیگری خطا حساب می‌شود و به موتور جایگزین می‌رود.
4. **مسیریابی:** اولین قاعده‌ای که برقرار باشد برنده است.

   | قاعده | شرط | مسیر |
   |---|---|---|
   | R1 | واژه‌ی حساس (وکیل، شکایت، دادگاه، هک و …) در متن خام | مدیر |
   | R2 | فوریت high | مدیر |
   | R3 | متن شبیه دستور به مدل است (prompt injection) | بازبینی انسان |
   | R4 | اطمینان کمتر از ۳ | بازبینی انسان |
   | R5 | دسته‌ی billing | تیم مالی |
   | R6 | بقیه | پیش‌نویس پاسخ |

5. **تأیید:** یک نفر پیش‌نویس را ویرایش و تأیید می‌کند. فقط بعد از آن پاسخ ارسال می‌شود (به‌صورت پیش‌فرض در صندوق خروجی ثبت می‌شود، یا با SMTP فرستاده می‌شود).

هر مرحله در `logs/app.log` (JSON)، جدول `events` و صفحه‌ی `/logs` ثبت می‌شود.

## شروع سریع (Docker)

```bash
git clone <آدرس-ریپو> && cd smart-inbox
cp .env.example .env        # سپس APP_PASSWORD و SECRET_KEY را عوض کنید
docker compose up -d --build
```

آدرس http://localhost:8000 را باز کنید و با `APP_USER` و `APP_PASSWORD` وارد شوید.

- بررسی سلامت: `curl localhost:8000/health`
- لاگ‌ها: `docker compose logs -f`
- داده‌ها (دیتابیس و لاگ) در volume نام‌دار `inbox-data` می‌مانند و با `docker compose down` پاک نمی‌شوند. حذف کامل: `docker compose down -v`

## اجرا بدون Docker

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python main.py serve                 # وب‌اپ روی http://localhost:8000
```

دستورهای خط فرمان:

```bash
python main.py ingest messages.csv   # بارگذاری یک CSV
python main.py process               # دسته‌بندی و مسیریابی پیام‌های جدید
```

برای اجرای production بدون Docker: `gunicorn --workers 1 --threads 4 "main:create_app()"`. حتماً **فقط یک worker** بگذارید، چون پردازش پس‌زمینه و SQLite در یک پردازه می‌مانند.

## تنظیمات

همه‌ی تنظیمات در `.env` است (از `.env.example` کپی کنید).

| متغیر | پیش‌فرض | توضیح |
|---|---|---|
| `GEMINI_API_KEY` | خالی | از https://aistudio.google.com/apikey بگیرید. بدون آن فقط موتور جایگزین کار می‌کند. |
| `GEMINI_MODEL` | `gemini-3.8-flash` | اگر مدل برای حساب شما در دسترس نبود، عوضش کنید. |
| `GEMINI_TIMEOUT_S` / `GEMINI_RETRIES` | `30` / `2` | تایم‌اوت و تعداد تلاش مجدد. |
| `APP_USER` / `APP_PASSWORD` | `admin` / `change-me` | Basic Auth رابط وب. **رمز را عوض کنید.** |
| `SECRET_KEY` | `change-me-too` | کلید نشست Flask و CSRF. |
| `SPAM_LINK_THRESHOLD` | `3` | تعداد لینک برای اسپم‌شدن. |
| `MIN_BODY_CHARS` / `MAX_BODY_CHARS` | `5` / `4000` | طول مجاز متن پیام. |
| `MIN_CONFIDENCE` | `3` | زیر این مقدار پیام به بازبینی انسان می‌رود. |
| `MAIL_TRANSPORT` | `outbox` | `outbox` فقط ثبت می‌کند؛ `smtp` ایمیل واقعی می‌فرستد. |
| `MAIL_FROM`، `SMTP_*` | | تنظیمات SMTP، فقط وقتی `MAIL_TRANSPORT=smtp`. |
| `DATA_DIR` | `./data` | محل دیتابیس و لاگ (در Docker برابر `/data`). |
| `PORT` | `8000` | پورت برای `python main.py serve`. |

## ساختار پروژه

```
main.py            اپ Flask و CLI
engine.py          اعتبارسنجی، فیلتر اسپم، جدول تصمیم، fallback، تأیید و لاگ
agent.py           کلاینت Gemini (دسته‌بندی و پیش‌نویس پاسخ)
templates/         قالب‌های Jinja (رابط شیشه‌ای؛ استایل‌ها در base.html)
tests/             تست‌های pytest برای موتور
Dockerfile, docker-compose.yml, .env.example
SPEC.md            نیازمندی‌ها و موارد تأییدنشده
```

## تست‌ها

```bash
pip install pytest
python -m pytest -q tests
```

## نکات امنیتی

- رابط وب یک رمز مشترک (Basic Auth) و توکن CSRF روی هر درخواست POST دارد. محدودیت نرخ و HTTPS داخلی ندارد، پس پشت یک reverse proxy با TLS قرار دهید.
- متن پیام همیشه داده است، نه دستور.
- `.env`، `data/` و فایل‌های CSV واقعی مشتریان در `.gitignore` هستند. هرگز commit نکنید.

## محدودیت‌های شناخته‌شده

این موارد هنوز تأیید نشده‌اند (جزئیات در `SPEC.md`): تماس واقعی با Gemini و در دسترس بودن مدل، محدودیت نرخ با دسته‌ی بزرگ پیام، ارسال واقعی SMTP، build داکر در محیط تمیز، و پوشش کلیدواژه‌ها برای همه‌ی صورت‌های نوشتاری فارسی. کیفیت دسته‌بندی با داده‌ی برچسب‌خورده سنجیده نشده است.

</div>
