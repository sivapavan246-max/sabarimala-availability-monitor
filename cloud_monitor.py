import os
import json
import re
import colorsys
from datetime import datetime
from pathlib import Path

import requests
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError


# ---------------- CONFIGURATION ----------------

PORTAL_URL = "https://sabarimalaonline.org/#/darshanAvailability"

MONTH_KEY = "DEC 2026"
TARGET_MONTH = 12
TARGET_YEAR = 2026

PRIORITY_DATES = [
    "2026-12-23",
    "2026-12-24",
    "2026-12-25",
    "2026-12-26",
    "2026-12-27",
]

ROUTES = {
    "Pamba - Marakkoottam": "1",
    "Erumely - Kalaketti Traditional Path": "2",
    "Vandiperiyar - Sathram - Pulmedu": "3",
}

BASELINE_FILE = Path("logs/previous_status.json")

# ---------------- DATE HELPERS ----------------

def normalize_date(label):
    label = " ".join(label.strip().split())

    formats = [
        "%a %b %d %Y",
        "%A %b %d %Y",
        "%b %d %Y",
        "%B %d, %Y",
        "%a, %B %d, %Y",
    ]

    for fmt in formats:
        try:
            return datetime.strptime(label, fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass

    return None


# ---------------- COLOUR CLASSIFICATION ----------------

def classify_colour(background):
    if not background:
        return "UNKNOWN"

    if "transparent" in background:
        return "GREY"

    numbers = re.findall(r"[\d.]+", background)

    if len(numbers) < 3:
        return "UNKNOWN"

    red, green, blue = [int(float(x)) for x in numbers[:3]]

    if red > 180 and green < 90 and blue < 90:
        return "RED"

    hue, saturation, value = colorsys.rgb_to_hsv(
        red / 255,
        green / 255,
        blue / 255
    )

    hue_degrees = hue * 360

    if saturation < 0.15:
        return "GREY"

    if 15 <= hue_degrees <= 50:
        return "ORANGE"

    if 75 <= hue_degrees <= 165:
        return "GREEN"

    if hue_degrees <= 12 or hue_degrees >= 350:
        return "RED"

    return "UNKNOWN"


# ---------------- TELEGRAM ALERT ----------------

def send_telegram(message):
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")

    if not token or not chat_id:
        raise RuntimeError("Telegram secrets are missing from the workflow.")

    url = f"https://api.telegram.org/bot{token}/sendMessage"

    response = requests.post(
        url,
        data={
            "chat_id": chat_id,
            "text": message,
        },
        timeout=20,
    )

    response.raise_for_status()

    result = response.json()

    if not result.get("ok"):
        raise RuntimeError("Telegram rejected the alert.")

    print("[SUCCESS] Telegram alert sent.")


# ---------------- BASELINE ----------------

def load_baseline():
    if not BASELINE_FILE.exists():
        raise FileNotFoundError(
            f"Baseline file not found: {BASELINE_FILE}"
        )

    with BASELINE_FILE.open("r", encoding="utf-8") as file:
        data = json.load(file)

    if "_priority_status" not in data:
        raise ValueError(
            "Baseline is missing _priority_status. "
            "Please check logs/previous_status.json."
        )

    return data


def save_baseline(data):
    BASELINE_FILE.parent.mkdir(parents=True, exist_ok=True)

    temporary_file = BASELINE_FILE.with_suffix(".tmp")

    with temporary_file.open("w", encoding="utf-8") as file:
        json.dump(data, file, indent=4)

    temporary_file.replace(BASELINE_FILE)


# ---------------- CALENDAR INSPECTION ----------------

def open_calendar(page):
    calendar = page.locator(".mat-calendar")

    if calendar.count() and calendar.first.is_visible():
        return

    open_button = page.locator(
        'button[aria-label="Open calendar"]'
    )

    if open_button.count() == 0:
        raise RuntimeError("Could not find the calendar button.")

    open_button.first.click()
    calendar.first.wait_for(state="visible", timeout=15000)


def inspect_route(page, route_name, route_value):
    print(f"\nInspecting route: {route_name}")

    # Close an already-open calendar before changing routes.
    page.keyboard.press("Escape")

    route_selector = page.locator(
        'select[name="reportingPlace"]'
    )

    route_selector.wait_for(state="visible", timeout=20000)
    route_selector.select_option(value=route_value)

    page.wait_for_timeout(2500)

    open_calendar(page)

    period_button = page.locator(
        ".mat-calendar-period-button"
    )

    period_button.wait_for(state="visible", timeout=10000)

    displayed_month = period_button.inner_text().upper()
    print("Calendar month:", displayed_month)

    if "DEC" not in displayed_month or "2026" not in displayed_month:
        raise RuntimeError(
            f"Expected December 2026, but calendar shows: {displayed_month}"
        )

    cells = page.locator(".mat-calendar-body-cell")

    cells.first.wait_for(state="visible", timeout=10000)

    cell_data = cells.evaluate_all("""
        elements => elements.map(cell => {
            const content = cell.querySelector(
                '.mat-calendar-body-cell-content'
            );

            return {
                label:
                    cell.getAttribute('aria-label') ||
                    (content && content.getAttribute('aria-label')) ||
                    cell.getAttribute('date') ||
                    '',
                text: content
                    ? content.textContent.trim()
                    : cell.textContent.trim(),
                background: content
                    ? getComputedStyle(content).backgroundColor
                    : getComputedStyle(cell).backgroundColor,
                className: cell.className + ' ' +
                    (content ? content.className : '')
            };
        })
    """)

    if len(cell_data) != 31:
        raise RuntimeError(
            f"Expected 31 December dates, found {len(cell_data)}."
        )

    results = {}

    for cell in cell_data:
        date_key = normalize_date(cell["label"])

        # Fallback: use the day number and the verified December 2026 month.
        if not date_key:
            day_text = cell["text"].strip()

            if day_text.isdigit():
                day = int(day_text)

                if 1 <= day <= 31:
                    date_key = (
                        f"{TARGET_YEAR}-{TARGET_MONTH:02d}-{day:02d}"
                    )

        if not date_key:
            continue

        status = classify_colour(cell["background"])

        results[date_key] = status

    missing = [
        date for date in PRIORITY_DATES
        if date not in results
    ]

    if missing:
        raise RuntimeError(
            f"Priority dates missing for {route_name}: {missing}"
        )

    for date in PRIORITY_DATES:
        print(f"  {date}: {results[date]}")

    return results


# ---------------- MAIN MONITORING CYCLE ----------------

def main():
    print("=" * 55)
    print("SABARIMALA CLOUD AVAILABILITY MONITOR")
    print("Time:", datetime.now().strftime("%d-%m-%Y %H:%M:%S"))
    print("=" * 55)

    baseline = load_baseline()
    previous_status = baseline["_priority_status"]

    # Collect all routes first. Do not update baseline if any route fails.
    current_results = {}

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)

        page = browser.new_page()
        page.set_default_timeout(20000)

        try:
            print("\nOpening official Virtual-Q portal...")
            page.goto(
                PORTAL_URL,
                wait_until="domcontentloaded",
                timeout=60000,
            )

            page.locator(
                'select[name="reportingPlace"]'
            ).wait_for(state="visible", timeout=45000)

            for route_name, route_value in ROUTES.items():
                current_results[route_name] = inspect_route(
                    page,
                    route_name,
                    route_value,
                )

        finally:
            browser.close()

    # Compare current statuses with the saved baseline.
    alerts = []
    updated_status = dict(previous_status)

    for route_name in ROUTES:
        for date in PRIORITY_DATES:
            current = current_results[route_name][date]
            key = f"{route_name}|{date}"

            previous = previous_status.get(key, "UNKNOWN")

            print(
                f"\n{route_name} | {date} | "
                f"{previous} -> {current}"
            )

            if current == "UNKNOWN":
                raise RuntimeError(
                    f"Unrecognized calendar colour for {route_name}, {date}. "
                    "Baseline will not be updated."
                )

            if current in ("GREEN", "ORANGE") and previous not in (
                "GREEN", "ORANGE"
            ):
                alerts.append(
                    f"AVAILABLE!\n"
                    f"Route: {route_name}\n"
                    f"Date: {date}\n"
                    f"Status: {current}"
                )

            updated_status[key] = current

    # Save only after all routes were inspected successfully.
    baseline["_priority_status"] = updated_status
    save_baseline(baseline)

    print("\n[SUCCESS] Baseline updated.")

    if alerts:
        message = (
            "SABARIMALA VIRTUAL-Q AVAILABILITY ALERT\n\n"
            + "\n\n".join(alerts)
            + "\n\nPlease verify availability on the official portal."
        )

        send_telegram(message)
    else:
        print("\n[NO NEW PRIORITY AVAILABILITY]")

    print("\nMonitoring cycle completed successfully.")


if __name__ == "__main__":
    main()
