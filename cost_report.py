"""Print a daily AWS cost report and send it to the enabled destinations.

The daily figures, the month-end forecast, and open cost anomalies come
from Cost Explorer. A config file lists where the report is sent.
"""

import argparse
import json
import os
import smtplib
import sys
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from email.message import EmailMessage
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import boto3
from botocore.config import Config as BotoConfig
from botocore.exceptions import ClientError, NoCredentialsError


SUPPORTED_DESTINATION_TYPES = ("google_chat", "email")
COST_EXPLORER_REGION = "us-east-1"
DAILY_LOOKBACK_DAYS = 4
TOP_SERVICE_COUNT = 5
ANOMALY_LIMIT = 5
EXCLUDED_RECORD_TYPES = ("Credit", "Refund")


class ConfigError(Exception):
    """The config file is missing, unreadable, or does not match the expected shape."""


class CostExplorerError(Exception):
    """Cost Explorer returned no daily total this program can report."""


@dataclass(frozen=True)
class Destination:
    destination_type: str
    name: str
    enabled: bool
    webhook_url: str
    email_to: str
    email_from: str
    smtp_host: str
    smtp_port: int
    smtp_user: str
    smtp_password: str


@dataclass(frozen=True)
class Config:
    destinations: tuple


@dataclass(frozen=True)
class DayTotal:
    day: date
    amount: Decimal
    unit: str
    estimated: bool


@dataclass(frozen=True)
class MonthComparison:
    month_start: date
    month_through: date
    month_total: Decimal
    prior_start: date
    prior_through: date
    prior_total: Decimal
    unit: str
    estimated: bool


@dataclass(frozen=True)
class MonthForecast:
    projected_total: Decimal
    low: Decimal
    high: Decimal
    unit: str
    known_through: date
    forecast_from: date
    note: str


@dataclass(frozen=True)
class Anomaly:
    start: date
    end: date
    service: str
    impact: Decimal
    unit: str


@dataclass(frozen=True)
class AnomalyReport:
    items: tuple
    note: str


@dataclass(frozen=True)
class ServiceCost:
    name: str
    amount: Decimal


@dataclass(frozen=True)
class CostReport:
    latest_day: str
    previous_day: str
    services: tuple
    previous_total: Decimal
    month_start: str
    month_through: str
    month_total: Decimal
    prior_start: str
    prior_through: str
    prior_total: Decimal
    forecast_total: Decimal
    forecast_low: Decimal
    forecast_high: Decimal
    anomalies: tuple
    unit: str = "USD"


def format_money(amount, unit):
    quantized = Decimal(amount).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return f"{quantized:,.2f} {unit}"


def format_change(current, previous, unit):
    delta = Decimal(current) - Decimal(previous)
    shown = delta.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if Decimal(previous) == 0:
        return f"{shown:+,.2f} {unit} (no earlier spend to compare)"
    percent = (delta / Decimal(previous) * Decimal(100)).quantize(
        Decimal("0.1"), rounding=ROUND_HALF_UP
    )
    return f"{shown:+,.2f} {unit} ({percent:+.1f}%)"


def render(report):
    latest_total = sum((item.amount for item in report.services), Decimal("0"))
    ranked = sorted(report.services, key=lambda item: item.amount, reverse=True)
    lines = [
        "AWS cost report",
        f"Latest complete day: {report.latest_day}",
        f"Total: {format_money(latest_total, report.unit)}",
        f"Previous day: {report.previous_day}",
        f"Total: {format_money(report.previous_total, report.unit)}",
        f"Change: {format_change(latest_total, report.previous_total, report.unit)}",
        "",
        (
            f"Month to date ({report.month_start} to {report.month_through}): "
            f"{format_money(report.month_total, report.unit)}"
        ),
        (
            f"Same point last month ({report.prior_start} to {report.prior_through}): "
            f"{format_money(report.prior_total, report.unit)}"
        ),
        f"Change: {format_change(report.month_total, report.prior_total, report.unit)}",
        "",
        f"Top services on {report.latest_day}:",
    ]
    for index, item in enumerate(ranked, start=1):
        lines.append(f"{index}. {item.name} — {format_money(item.amount, report.unit)}")
    lines.extend(
        [
            "",
            (
                "Month-end forecast: "
                f"{format_money(report.forecast_total, report.unit)} "
                f"(range {format_money(report.forecast_low, report.unit)} "
                f"to {format_money(report.forecast_high, report.unit)})"
            ),
            "Open anomalies:",
        ]
    )
    if report.anomalies:
        lines.extend(f"- {item}" for item in report.anomalies)
    else:
        lines.append("None")
    return "\n".join(lines)


def load_config(path):
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError as exc:
        raise ConfigError(f"Config file not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Config file is not valid JSON: {path}") from exc

    if not isinstance(data, dict) or "destinations" not in data:
        raise ConfigError("Config must contain a destinations list.")
    raw_destinations = data["destinations"]
    if not isinstance(raw_destinations, list):
        raise ConfigError("destinations must be a list.")

    destinations = tuple(
        _destination_from_item(index, item)
        for index, item in enumerate(raw_destinations, start=1)
    )
    return Config(destinations=destinations)


def _destination_from_item(index, item):
    if not isinstance(item, dict):
        raise ConfigError(f"Destination {index} must be an object.")
    name = item.get("name")
    destination_type = item.get("type")
    enabled = item.get("enabled")
    if not isinstance(name, str) or name.strip() == "":
        raise ConfigError(f"Destination {index} needs a name.")
    if destination_type not in SUPPORTED_DESTINATION_TYPES:
        supported = ", ".join(SUPPORTED_DESTINATION_TYPES)
        raise ConfigError(
            f"Destination {index} has type {destination_type!r}. Supported types: {supported}."
        )
    if not isinstance(enabled, bool):
        raise ConfigError(f"Destination {index} needs enabled set to true or false.")
    webhook_url = resolve_secret(item.get("webhook_url"), index, "webhook_url")
    email_to = optional_text(item.get("to"), index, "to")
    email_from = optional_text(item.get("from"), index, "from")
    smtp_host = optional_text(item.get("smtp_host"), index, "smtp_host")
    smtp_port = smtp_port_from_item(item.get("smtp_port"), index)
    smtp_user = resolve_secret(item.get("smtp_user"), index, "smtp_user")
    smtp_password = resolve_secret(item.get("smtp_password"), index, "smtp_password")
    return Destination(
        destination_type=destination_type,
        name=name,
        enabled=enabled,
        webhook_url=webhook_url,
        email_to=email_to,
        email_from=email_from,
        smtp_host=smtp_host,
        smtp_port=smtp_port,
        smtp_user=smtp_user,
        smtp_password=smtp_password,
    )


def optional_text(value, index, field):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ConfigError(f"Destination {index} {field} must be text.")
    return value


def smtp_port_from_item(value, index):
    if value is None:
        return 587
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ConfigError(f"Destination {index} smtp_port must be a positive number.")
    return value


def resolve_secret(value, index, field):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ConfigError(f"Destination {index} {field} must be text.")
    if value.startswith("${") and value.endswith("}") and len(value) > 3:
        return os.environ.get(value[2:-1], "")
    return value


def day_totals_by_date(results, today):
    totals = {}
    for item in results:
        day = date.fromisoformat(item["TimePeriod"]["Start"])
        if day >= today:
            continue
        cost = item["Total"]["UnblendedCost"]
        totals[day] = DayTotal(
            day=day,
            amount=Decimal(cost["Amount"]),
            unit=cost["Unit"],
            estimated=bool(item.get("Estimated", False)),
        )
    return totals


def select_latest_day_and_previous(results, today):
    totals = day_totals_by_date(results, today)
    earliest = today - timedelta(days=DAILY_LOOKBACK_DAYS)
    candidates = [item for day, item in totals.items() if day >= earliest]
    if not candidates:
        raise CostExplorerError("Cost Explorer returned no daily totals before today.")
    complete = [item for item in candidates if not item.estimated]
    pool = complete if complete else candidates
    latest = max(pool, key=lambda item: item.day)
    previous_day = latest.day - timedelta(days=1)
    previous = totals.get(previous_day)
    if previous is None:
        previous = DayTotal(
            day=previous_day,
            amount=Decimal("0"),
            unit=latest.unit,
            estimated=False,
        )
    return latest, previous


def cost_explorer_client():
    session = boto3.Session()
    return session.client(
        "ce",
        region_name=COST_EXPLORER_REGION,
        config=BotoConfig(
            retries={"total_max_attempts": 3, "mode": "adaptive"},
            connect_timeout=5,
            read_timeout=30,
        ),
    )


def previous_month_start(day):
    this_month_start = day.replace(day=1)
    return (this_month_start - timedelta(days=1)).replace(day=1)


def same_point_last_month(day):
    prior_start = previous_month_start(day)
    prior_month_end = day.replace(day=1) - timedelta(days=1)
    through_day = min(day.day, prior_month_end.day)
    return prior_start, prior_start.replace(day=through_day)


def report_window_start(today):
    yesterday = today - timedelta(days=1)
    return previous_month_start(yesterday)


def sum_days(totals, start, through):
    total = Decimal("0")
    unit = "USD"
    estimated = False
    day = start
    while day <= through:
        item = totals.get(day)
        if item is not None:
            total += item.amount
            unit = item.unit
            if item.estimated:
                estimated = True
        day += timedelta(days=1)
    return total, unit, estimated


def month_comparison(results, today, latest_day):
    totals = day_totals_by_date(results, today)
    month_start = latest_day.replace(day=1)
    month_total, unit, month_estimated = sum_days(totals, month_start, latest_day)
    prior_start, prior_through = same_point_last_month(latest_day)
    prior_total, prior_unit, prior_estimated = sum_days(totals, prior_start, prior_through)
    return MonthComparison(
        month_start=month_start,
        month_through=latest_day,
        month_total=month_total,
        prior_start=prior_start,
        prior_through=prior_through,
        prior_total=prior_total,
        unit=unit if unit else prior_unit,
        estimated=month_estimated or prior_estimated,
    )


def cost_filter():
    return {
        "Not": {
            "Dimensions": {
                "Key": "RECORD_TYPE",
                "Values": list(EXCLUDED_RECORD_TYPES),
            }
        }
    }


def fetch_daily_totals(client, today):
    start = report_window_start(today)
    end = today + timedelta(days=1)
    request = {
        "TimePeriod": {"Start": start.isoformat(), "End": end.isoformat()},
        "Granularity": "DAILY",
        "Metrics": ["UnblendedCost"],
        "Filter": cost_filter(),
    }
    results = []
    # GetCostAndUsage has no paginator. Follow NextPageToken until it is absent.
    while True:
        page = client.get_cost_and_usage(**request)
        results.extend(page.get("ResultsByTime", []))
        token = page.get("NextPageToken")
        if not token:
            return results
        request["NextPageToken"] = token


def fetch_service_costs(client, day):
    request = {
        "TimePeriod": {
            "Start": day.isoformat(),
            "End": (day + timedelta(days=1)).isoformat(),
        },
        "Granularity": "DAILY",
        "Metrics": ["UnblendedCost"],
        "GroupBy": [{"Type": "DIMENSION", "Key": "SERVICE"}],
        "Filter": cost_filter(),
    }
    results = []
    while True:
        page = client.get_cost_and_usage(**request)
        results.extend(page.get("ResultsByTime", []))
        token = page.get("NextPageToken")
        if not token:
            return results
        request["NextPageToken"] = token


def service_costs_from_results(results):
    services = []
    for item in results:
        for group in item.get("Groups", []):
            cost = group["Metrics"]["UnblendedCost"]
            amount = Decimal(cost["Amount"])
            shown = amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if shown > 0:
                services.append(ServiceCost(group["Keys"][0], amount))
    return services


def top_services(services, limit=TOP_SERVICE_COUNT):
    ranked = sorted(services, key=lambda item: (-item.amount, item.name))
    return tuple(ranked[:limit])


def next_month_start(day):
    if day.month == 12:
        return date(day.year + 1, 1, 1)
    return date(day.year, day.month + 1, 1)


def forecast_bounds(response):
    mean = Decimal(response["Total"]["Amount"])
    unit = response["Total"]["Unit"]
    low = Decimal("0")
    high = Decimal("0")
    saw_bounds = False
    for item in response.get("ForecastResultsByTime", []):
        if "PredictionIntervalLowerBound" in item and "PredictionIntervalUpperBound" in item:
            low += Decimal(item["PredictionIntervalLowerBound"])
            high += Decimal(item["PredictionIntervalUpperBound"])
            saw_bounds = True
    if not saw_bounds:
        return mean, mean, mean, unit
    return mean, low, high, unit


def month_end_forecast(client, results, today, latest, month):
    totals = day_totals_by_date(results, today)
    month_last = next_month_start(latest.day) - timedelta(days=1)
    known = month.month_total
    bridge_start = latest.day + timedelta(days=1)
    bridge_end = min(month_last, today - timedelta(days=1))
    if bridge_start <= bridge_end:
        bridge_total, _, _ = sum_days(totals, bridge_start, bridge_end)
        known += bridge_total

    forecast_end = next_month_start(latest.day)
    if today >= forecast_end:
        return MonthForecast(
            projected_total=known,
            low=known,
            high=known,
            unit=month.unit,
            known_through=month_last,
            forecast_from=month_last,
            note="",
        )

    try:
        response = client.get_cost_forecast(
            TimePeriod={"Start": today.isoformat(), "End": forecast_end.isoformat()},
            Metric="UNBLENDED_COST",
            Granularity="MONTHLY",
            Filter=cost_filter(),
            PredictionIntervalLevel=80,
        )
    except client.exceptions.DataUnavailableException:
        return MonthForecast(
            projected_total=known,
            low=known,
            high=known,
            unit=month.unit,
            known_through=latest.day,
            forecast_from=today,
            note="Forecast unavailable: Cost Explorer does not have enough history yet.",
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "AccessDeniedException":
            return MonthForecast(
                projected_total=known,
                low=known,
                high=known,
                unit=month.unit,
                known_through=latest.day,
                forecast_from=today,
                note="Forecast unavailable: this AWS identity needs ce:GetCostForecast.",
            )
        raise

    mean, low, high, unit = forecast_bounds(response)
    return MonthForecast(
        projected_total=known + mean,
        low=known + low,
        high=known + high,
        unit=unit,
        known_through=today - timedelta(days=1),
        forecast_from=today,
        note="",
    )


def fetch_report_figures(today):
    client = cost_explorer_client()
    results = fetch_daily_totals(client, today)
    latest, previous = select_latest_day_and_previous(results, today)
    month = month_comparison(results, today, latest.day)
    services = top_services(
        service_costs_from_results(fetch_service_costs(client, latest.day))
    )
    forecast = month_end_forecast(client, results, today, latest, month)
    anomalies = fetch_open_anomalies(client, today, latest.day, latest.unit)
    return latest, previous, month, services, forecast, anomalies


def anomaly_day(value):
    return date.fromisoformat(value[:10])


def open_anomalies(raw_anomalies, latest_day, unit, limit=ANOMALY_LIMIT):
    opened = []
    for item in raw_anomalies:
        if item.get("Feedback") == "NO":
            continue
        end_text = item.get("AnomalyEndDate") or item.get("AnomalyStartDate")
        if not end_text or not item.get("AnomalyStartDate"):
            continue
        end = anomaly_day(end_text)
        if end < latest_day:
            continue
        impact = item.get("Impact") or {}
        opened.append(
            Anomaly(
                start=anomaly_day(item["AnomalyStartDate"]),
                end=end,
                service=item.get("DimensionValue") or "Unknown service",
                impact=Decimal(str(impact.get("TotalImpact", "0"))),
                unit=unit,
            )
        )
    opened.sort(key=lambda item: (-item.impact, item.service, item.start))
    return tuple(opened[:limit])


def fetch_open_anomalies(client, today, latest_day, unit):
    try:
        paginator = client.get_paginator("get_anomalies")
        raw = []
        for page in paginator.paginate(
            DateInterval={
                "StartDate": report_window_start(today).isoformat(),
                "EndDate": today.isoformat(),
            }
        ):
            raw.extend(page.get("Anomalies", []))
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "AccessDeniedException":
            return AnomalyReport(
                items=(),
                note="Anomalies unavailable: this AWS identity needs ce:GetAnomalies.",
            )
        raise
    return AnomalyReport(items=open_anomalies(raw, latest_day, unit), note="")


def describe_day_comparison(latest, previous):
    if latest.estimated:
        label = "Latest day from AWS (still estimated)"
    else:
        label = "Latest complete day from AWS"
    return "\n".join(
        [
            f"{label}: {latest.day.isoformat()}",
            f"Total: {format_money(latest.amount, latest.unit)}",
            f"Previous day: {previous.day.isoformat()}",
            f"Total: {format_money(previous.amount, previous.unit)}",
            f"Change: {format_change(latest.amount, previous.amount, latest.unit)}",
        ]
    )


def describe_month_comparison(month):
    if month.estimated:
        note = " (includes days still estimated)"
    else:
        note = ""
    return "\n".join(
        [
            (
                f"Month to date ({month.month_start.isoformat()} to "
                f"{month.month_through.isoformat()}): "
                f"{format_money(month.month_total, month.unit)}{note}"
            ),
            (
                f"Same point last month ({month.prior_start.isoformat()} to "
                f"{month.prior_through.isoformat()}): "
                f"{format_money(month.prior_total, month.unit)}"
            ),
            f"Change: {format_change(month.month_total, month.prior_total, month.unit)}",
        ]
    )


def describe_top_services(day, services, unit, estimated):
    if estimated:
        heading = f"Top services on {day.isoformat()} (still estimated):"
    else:
        heading = f"Top services on {day.isoformat()}:"
    lines = [heading]
    if not services:
        lines.append("None")
        return "\n".join(lines)
    for index, item in enumerate(services, start=1):
        lines.append(f"{index}. {item.name} — {format_money(item.amount, unit)}")
    return "\n".join(lines)


def describe_forecast(forecast):
    if forecast.note:
        return forecast.note
    if forecast.forecast_from == forecast.known_through:
        return (
            f"Month-end forecast: {format_money(forecast.projected_total, forecast.unit)} "
            f"(spend through {forecast.known_through.isoformat()} is the month total)"
        )
    return "\n".join(
        [
            (
                f"Month-end forecast: {format_money(forecast.projected_total, forecast.unit)} "
                f"(range {format_money(forecast.low, forecast.unit)} "
                f"to {format_money(forecast.high, forecast.unit)})"
            ),
            (
                f"Includes spend through {forecast.known_through.isoformat()} "
                f"plus the forecast from {forecast.forecast_from.isoformat()}."
            ),
        ]
    )


def describe_anomalies(report):
    if report.note:
        return report.note
    lines = ["Open anomalies:"]
    if not report.items:
        lines.append("None")
        return "\n".join(lines)
    for item in report.items:
        lines.append(
            f"- {item.service}, started {item.start.isoformat()}, "
            f"impact {format_money(item.impact, item.unit)}"
        )
    return "\n".join(lines)


def describe_destinations(config):
    enabled = [item for item in config.destinations if item.enabled]
    if not enabled:
        raise ConfigError(
            "No destination is enabled. Set enabled to true for at least one destination."
        )
    lines = ["Destinations:"]
    for item in config.destinations:
        state = "on" if item.enabled else "off"
        lines.append(f"- {item.name} ({item.destination_type}): {state}")
    return "\n".join(lines)


def sample_report():
    return CostReport(
        latest_day="2026-12-15",
        previous_day="2026-12-14",
        services=(
            ServiceCost("Amazon Simple Storage Service", Decimal("9.40")),
            ServiceCost("Amazon Elastic Compute Cloud - Compute", Decimal("18.20")),
            ServiceCost("EC2 - Other", Decimal("2.40")),
            ServiceCost("Amazon Relational Database Service", Decimal("8.15")),
            ServiceCost("AmazonCloudWatch", Decimal("4.03")),
        ),
        previous_total=Decimal("39.01"),
        month_start="2026-12-01",
        month_through="2026-12-15",
        month_total=Decimal("610.22"),
        prior_start="2026-11-01",
        prior_through="2026-11-15",
        prior_total=Decimal("580.00"),
        forecast_total=Decimal("1240.00"),
        forecast_low=Decimal("1180.00"),
        forecast_high=Decimal("1310.00"),
        anomalies=(),
    )


def build_report_text(latest, previous, month, services, forecast, anomalies):
    return "\n\n".join(
        [
            "AWS cost report",
            describe_day_comparison(latest, previous),
            describe_month_comparison(month),
            describe_top_services(latest.day, services, latest.unit, latest.estimated),
            describe_forecast(forecast),
            describe_anomalies(anomalies),
        ]
    )


def send_google_chat(webhook_url, text):
    if not webhook_url.startswith("https://"):
        raise ConfigError("Google Chat webhook URL must start with https://")
    body = json.dumps({"text": text}).encode("utf-8")
    request = Request(
        webhook_url,
        data=body,
        headers={"Content-Type": "application/json; charset=UTF-8"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=20) as response:
            response.read()
    except HTTPError as exc:
        raise ConfigError(
            f"Google Chat rejected the report with HTTP {exc.code}."
        ) from exc
    except URLError as exc:
        raise ConfigError("Google Chat could not be reached.") from exc


def send_email(destination, text):
    missing = [
        field
        for field, value in (
            ("to", destination.email_to),
            ("from", destination.email_from),
            ("smtp_host", destination.smtp_host),
        )
        if value == ""
    ]
    if missing:
        raise ConfigError(
            f"Destination {destination.name} is enabled but is missing {', '.join(missing)}."
        )
    if destination.smtp_user and destination.smtp_password == "":
        raise ConfigError(
            f"Destination {destination.name} is enabled but has no SMTP password."
        )
    message = EmailMessage()
    message["Subject"] = "AWS cost report"
    message["From"] = destination.email_from
    message["To"] = destination.email_to
    message.set_content(text)
    try:
        with smtplib.SMTP(destination.smtp_host, destination.smtp_port, timeout=20) as smtp:
            smtp.starttls()
            if destination.smtp_user:
                smtp.login(destination.smtp_user, destination.smtp_password)
            smtp.send_message(message)
    except smtplib.SMTPException as exc:
        raise ConfigError(f"Email to {destination.name} could not be sent.") from exc
    except OSError as exc:
        raise ConfigError(
            f"Email server for {destination.name} could not be reached."
        ) from exc


def send_report(config, text):
    sent = []
    for destination in config.destinations:
        if not destination.enabled:
            continue
        if destination.destination_type == "google_chat":
            if destination.webhook_url == "":
                raise ConfigError(
                    f"Destination {destination.name} is enabled but has no webhook URL."
                )
            send_google_chat(destination.webhook_url, text)
        elif destination.destination_type == "email":
            send_email(destination, text)
        sent.append(destination.name)
    return sent


def main(argv=None):
    parser = argparse.ArgumentParser(description="Print a daily AWS cost report.")
    parser.add_argument("--config", required=True, help="Path to the JSON config file")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the report and do not send it",
    )
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
        print(describe_destinations(config))
        latest, previous, month, services, forecast, anomalies = fetch_report_figures(
            date.today()
        )
    except ConfigError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except CostExplorerError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except NoCredentialsError:
        print(
            "Error: AWS credentials were not found. "
            "Configure them with aws configure, or set AWS access keys in the environment.",
            file=sys.stderr,
        )
        return 1
    except ClientError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    text = build_report_text(latest, previous, month, services, forecast, anomalies)
    print()
    print(text)
    if args.dry_run:
        print()
        print("Dry run. The report was not sent.")
        return 0
    try:
        sent = send_report(config, text)
    except ConfigError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print()
    print("Sent to: " + ", ".join(sent))
    return 0


if __name__ == "__main__":
    sys.exit(main())
