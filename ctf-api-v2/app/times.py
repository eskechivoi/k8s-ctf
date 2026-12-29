from datetime import datetime, timedelta, timezone


def now():
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso(moment):
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if moment else None


def parse(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00")) if text else None


def after(seconds):
    return now() + timedelta(seconds=seconds)
