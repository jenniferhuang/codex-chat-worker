"""Trusted UTC+8 weekday schedule shared by every execution boundary."""

from datetime import datetime, timedelta
import time
from zoneinfo import ZoneInfo

from .models import WorkerError

ZONE = ZoneInfo("Asia/Shanghai")


def local_day(now):
    return datetime.fromtimestamp(now, ZONE).date().isoformat()


def is_open(config, now=None, margin=0):
    if not config.session_work_hours_only:
        return True
    current = datetime.fromtimestamp(time.time() if now is None else now, ZONE)
    end = current.replace(hour=17, minute=0, second=0, microsecond=0)
    return current.weekday() < 5 and current.hour >= 9 and current + timedelta(seconds=margin) < end


def require_open(config, now=None, margin=0):
    if not is_open(config, now, margin):
        raise WorkerError("outside_work_hours")
