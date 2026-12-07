#!/usr/bin/env python3
"""
Shopify Public Site Checker Telegram Bot
Runs locally in Pydroid 3. Checks public storefront pages only.
It does NOT submit checkout forms, enter payment details, or place orders.
"""

import asyncio
import csv
import io
from datetime import datetime
import ipaddress
import logging
import os
import re
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse, urljoin

import requests
from telegram import Update
from telegram.ext import (
    ApplicationBuilder, CommandHandler, MessageHandler,
    ContextTypes, filters,
)

# ===================== CONFIG =====================
BOT_TOKEN = os.getenv("BOT_TOKEN", "9277555121:AAGb_d0b6Wwp2rLaQfbWLp99ZhpmCNhHM2k").strip()
MAX_URLS_PER_BATCH = int(os.getenv("MAX_URLS_PER_BATCH", "3000"))
REQUEST_TIMEOUT = int(os.getenv("REQUEST_TIMEOUT", "8"))
MAX_REDIRECTS = 5
CONCURRENCY = int(os.getenv("CONCURRENCY", "8"))  # VPS: 8 se start karein
REPORT_DIR = os.getenv("REPORT_DIR", "reports")
USER_AGENT = (
    "Mozilla/5.0 (compatible; PublicStorefrontChecker/1.0; "
    "+https://www.example.com/bot)"
)
# ==================================================

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("shopify-checker")

# Session reuses TCP/TLS connections instead of a new handshake per request.
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": USER_AGENT, "Accept": "text/html,application/json,*/*"})

PAYMENT_HINTS = [
    "shop pay", "paypal", "stripe", "klarna", "afterpay",
    "apple pay", "google pay", "authorize.net", "adyen",
    "worldpay", "square", "amazon pay",
]


def normalize_url(value: str):
    value = value.strip()
    if not value:
        return None
    if not re.match(r"^https?://", value, re.I):
        value = "https://" + value
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    if parsed.username or parsed.password:
        return None
    return value


def is_public_host(url: str):
    """Block localhost, private, link-local, reserved and non-public IP targets."""
    parsed = urlparse(url)
    host = parsed.hostname
    if not host:
        return False
    if host.lower() in ("localhost",) or host.lower().endswith(".localhost"):
        return False
    try:
        addresses = {ipaddress.ip_address(host)}
    except ValueError:
        try:
            infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
            addresses = {ipaddress.ip_address(item[4][0]) for item in infos}
        except Exception:
            return False
    return bool(addresses) and all(
        ip.is_global and not ip.is_private and not ip.is_loopback
        and not ip.is_link_local and not ip.is_reserved
        for ip in addresses
    )


def safe_get(url: str):
    """GET a public URL while validating every redirect target."""
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        if not is_public_host(current):
            raise ValueError("Blocked non-public or unreachable host")
        response = SESSION.get(
            current, timeout=REQUEST_TIMEOUT,
            allow_redirects=False, stream=False,
        )
        if response.status_code in (301, 302, 303, 307, 308):
            location = response.headers.get("Location")
            response.close()
            if not location:
                return None
            current = urljoin(current, location)
            continue
        return response
    raise ValueError("Too many redirects")


def fetch_probe(url: str):
    started = time.perf_counter()
    response = safe_get(url)
    elapsed = round((time.perf_counter() - started) * 1000)
    return response, elapsed


def _probe(name, target):
    """Run one storefront probe. Returns (name, value, error_or_None)."""
    try:
        resp, _ = fetch_probe(target)
        if resp is None:
            return name, "Unknown", None
        code = resp.status_code
        resp.close()
        ok = code < 400
        if name == "checkout":
            # A redirect to hosted checkout is still evidence the public checkout route responds.
            val = f"Responds (HTTP {code})" if ok else f"HTTP {code}"
        else:
            val = f"Accessible (HTTP {code})" if ok else f"HTTP {code}"
        return name, val, None
    except Exception as exc:
        return name, "Unavailable / blocked", f"{name}: {str(exc)[:100]}"


def check_store(raw_url: str):
    url = normalize_url(raw_url)
    if not url:
        return {"input": raw_url, "error": "Invalid URL"}

    result = {
        "url": url, "status": "Unknown", "http": "N/A",
        "time_ms": "N/A", "shopify": "No clear evidence",
        "product": "Not checked", "cart": "Not checked",
        "checkout": "Not checked", "currency": "Not detected",
        "payment_hints": [], "errors": [],
    }

    try:
        home, ms = fetch_probe(url)
        if home is None:
            result["errors"].append("Redirect response missing Location")
            return result
        result["http"] = str(home.status_code)
        result["time_ms"] = str(ms)
        result["status"] = "Online" if home.status_code < 500 else "Server error"
        content_type = home.headers.get("Content-Type", "")
        html = home.text[:1_500_000] if "text" in content_type or not content_type else ""
        final_url = home.url
        lower = html.lower()

        shopify_signals = [
            "cdn.shopify.com", "shopify.theme", "shopify-section",
            "myshopify.com", "shopify-payment-button",
            "content=\"shopify\"",
        ]
        if any(signal in lower for signal in shopify_signals):
            result["shopify"] = "Likely Shopify"
        elif "shopify" in final_url.lower():
            result["shopify"] = "Likely Shopify"

        currency_match = re.search(
            r'"currency"\s*:\s*"([A-Z]{3})"|'
            r'"shopCurrency"\s*:\s*"([A-Z]{3})"|'
            r'property=["\']og:price:currency["\']\s+content=["\']([A-Z]{3})',
            html, re.I
        )
        if currency_match:
            result["currency"] = next((g for g in currency_match.groups() if g), "Not detected")

        visible = re.sub(r"<[^>]+>", " ", html).lower()
        hints = [hint for hint in PAYMENT_HINTS if hint in lower or hint in visible]
        result["payment_hints"] = hints[:8]

        # Public storefront probes only; no cart mutation and no checkout submission.
        # The three probes run in parallel to cut per-store time.
        base = f"{urlparse(final_url).scheme}://{urlparse(final_url).netloc}"
        probes = [
            ("product", urljoin(base + "/", "products")),
            ("cart", urljoin(base + "/", "cart")),
            ("checkout", urljoin(base + "/", "checkout")),
        ]
        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = [pool.submit(_probe, n, t) for n, t in probes]
            for f in futures:
                name, val, err = f.result()
                result[name] = val
                if err:
                    result["errors"].append(err)

        home.close()
    except requests.exceptions.SSLError:
        result["status"] = "SSL error"
        result["errors"].append("SSL certificate/handshake error")
    except requests.exceptions.Timeout:
        result["status"] = "Timeout"
        result["errors"].append("Request timed out")
    except requests.exceptions.ConnectionError:
        result["status"] = "Connection error"
        result["errors"].append("Could not connect")
    except Exception as exc:
        result["status"] = "Error"
        result["errors"].append(str(exc)[:160])

    return result


def format_result(r):
    if "error" in r:
        return f"❌ {r['input']}\nError: {r['error']}"
    hints = ", ".join(r["payment_hints"]) if r["payment_hints"] else "No public hints found"
    errors = "; ".join(r["errors"]) if r["errors"] else "None"
    return (
        f"🌐 {r['url']}\n"
        f"Status: {r['status']} | HTTP: {r['http']}\n"
        f"Response: {r['time_ms']} ms\n"
        f"Shopify: {r['shopify']}\n"
        f"Products: {r['product']}\n"
        f"Cart: {r['cart']}\n"
        f"Checkout route: {r['checkout']}\n"
        f"Currency: {r['currency']}\n"
        f"Public payment hints: {hints}\n"
        f"Errors: {errors}\n"
        f"Note: payment hints are not proof of an active gateway."
    )


def extract_urls(text: str):
    urls = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.lower() in ("url", "website", "domain", "link"):
            continue
        # CSV: use first column, commonly a URL column.
        if "," in line:
            try:
                row = next(csv.reader([line]))
                line = next((cell.strip() for cell in row if cell.strip()), "")
            except Exception:
                pass
        normalized = normalize_url(line)
        if normalized:
            urls.append(normalized)
    # Keep order, remove duplicates.
    return list(dict.fromkeys(urls))


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👋 Shopify Public Site Checker\n\n"
        "Send one or more website URLs, or upload a .txt/.csv file.\n"
        "Commands:\n/start - Welcome\n/check - Usage\n/status - Current job\n/stop - Stop current batch\n/help - Help\n\n"
        "Checks public website, Shopify clues, products, cart and checkout route. "
        "No payment or order is submitted."
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await start(update, context)


async def check_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Send URLs as text (one per line), or upload a TXT/CSV file. "
        "Example:\nhttps://example.com\nhttps://store.example.com"
    )


async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    job = context.chat_data.get("job")
    if job and not job.done():
        await update.message.reply_text("⏳ A batch check is running.")
    else:
        await update.message.reply_text("No active checking job.")


async def stop_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    job = context.chat_data.get("job")
    if job and not job.done():
        job.cancel()
        await update.message.reply_text("🛑 Stop requested.")
    else:
        await update.message.reply_text("No active batch to stop.")


async def run_batch(update: Update, context: ContextTypes.DEFAULT_TYPE, urls):
    if not urls:
        await update.message.reply_text("No valid URLs found.")
        return
    if len(urls) > MAX_URLS_PER_BATCH:
        await update.message.reply_text(
            f"Batch has {len(urls)} URLs. Limit is {MAX_URLS_PER_BATCH} per batch."
        )
        urls = urls[:MAX_URLS_PER_BATCH]

    existing = context.chat_data.get("job")
    if existing and not existing.done():
        await update.message.reply_text("A batch is already running. Use /stop first.")
        return

    progress = await update.message.reply_text(f"Starting: 0/{len(urls)} checked.")

    async def worker():
        sem = asyncio.Semaphore(CONCURRENCY)
        results = [None] * len(urls)
        done = 0

        async def one(i, url):
            nonlocal done
            async with sem:
                item = await asyncio.to_thread(check_store, url)
            results[i] = format_result(item)
            done += 1
            if done == len(urls) or done % 10 == 0:
                await progress.edit_text(f"⏳ Progress: {done}/{len(urls)} checked.")

        stopped = False
        try:
            await asyncio.gather(*(one(i, u) for i, u in enumerate(urls)))
        except asyncio.CancelledError:
            # Keep and deliver all results completed before /stop was requested.
            stopped = True
        except Exception:
            log.exception("Batch failed")
            stopped = True

        completed_results = [item for item in results if item is not None]
        if completed_results:
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            title = (
                f"SHOPIFY PUBLIC SITE CHECK REPORT\n"
                f"Completed: {len(completed_results)}/{len(urls)}\n"
                f"Status: {'STOPPED / PARTIAL' if stopped else 'COMPLETED'}\n"
                f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
                + "=" * 60 + "\n\n"
            )
            report = title + "\n\n".join(completed_results)
            os.makedirs(REPORT_DIR, exist_ok=True)
            report_path = os.path.join(REPORT_DIR, f"shopify_check_report_{stamp}.txt")
            with open(report_path, "w", encoding="utf-8") as saved_report:
                saved_report.write(report)
            report_file = io.BytesIO(report.encode("utf-8"))
            report_file.name = os.path.basename(report_path)
            await update.message.reply_document(
                document=report_file,
                filename=report_file.name,
                caption=(
                    f"📄 {'Partial report' if stopped else 'Check report'}: "
                    f"{len(completed_results)}/{len(urls)} websites."
                ),
            )

        if stopped:
            await progress.edit_text(
                f"🛑 Stopped. {len(completed_results)}/{len(urls)} checked. "
                f"Completed results sent as a TXT file."
            )
        else:
            await progress.edit_text(
                f"✅ Completed: {len(completed_results)}/{len(urls)} checked. "
                f"Full report sent as a TXT file."
            )

    task = asyncio.create_task(worker())
    context.chat_data["job"] = task
    await task


async def text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    urls = extract_urls(update.message.text or "")
    await run_batch(update, context, urls)


async def document_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    doc = update.message.document
    filename = (doc.file_name or "").lower()
    if not filename.endswith((".txt", ".csv")):
        await update.message.reply_text("Please upload a .txt or .csv file.")
        return
    if doc.file_size and doc.file_size > 1_000_000:
        await update.message.reply_text("File too large. Maximum size is 1 MB.")
        return
    tg_file = await context.bot.get_file(doc.file_id)
    data = await tg_file.download_as_bytearray()
    content = bytes(data).decode("utf-8-sig", errors="replace")
    urls = extract_urls(content)
    await run_batch(update, context, urls)


def main():
    if not BOT_TOKEN:
        raise SystemExit(
            "BOT_TOKEN environment variable missing. Set it before starting the bot."
        )
    app = ApplicationBuilder().token(BOT_TOKEN).concurrent_updates(True).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("check", check_cmd))
    app.add_handler(CommandHandler("web", check_cmd))
    app.add_handler(CommandHandler("status", status_cmd))
    app.add_handler(CommandHandler("stop", stop_cmd))
    app.add_handler(MessageHandler(filters.Document.ALL, document_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_handler))
    print("Shopify public site checker is running. Reports are saved in: " + REPORT_DIR)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
