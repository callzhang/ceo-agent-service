from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import CroniterBadCronError, CroniterBadDateError, croniter


_WEEKDAYS = ("日", "一", "二", "三", "四", "五", "六")


def _bounded_step(field: str, maximum: int) -> int | None:
    prefix, separator, value = field.partition("/")
    if prefix != "*" or separator != "/" or not value.isdigit():
        return None
    interval = int(value)
    return interval if 1 <= interval <= maximum else None


def cron_human_description(expression: str) -> str:
    """Return a short Chinese description for the supported common Cron forms.

    Cron expressions outside the deliberately small, unambiguous set are kept
    as a custom schedule instead of guessing at their meaning.
    """
    fields = " ".join(expression.split()).split(" ")
    if len(fields) != 6:
        return "按自定义计划执行"

    seconds, minutes, hours, days, months, weekdays = fields
    second_interval = _bounded_step(seconds, 59)
    minute_interval = _bounded_step(minutes, 59)
    hour_interval = _bounded_step(hours, 23)
    day_interval = _bounded_step(days, 31)
    if seconds == "0" and minutes == "*" and hours == "*" and days == months == weekdays == "*":
        return "每分钟执行"

    if (
        seconds.isdigit()
        and 0 <= int(seconds) <= 59
        and minutes == hours == days == months == weekdays == "*"
    ):
        return f"每分钟第{int(seconds)}秒执行"

    # In the six-field form the first field is seconds, so this is a seconds
    # interval (for example, */15 * * * * * means every fifteen seconds).
    if (
        second_interval is not None
        and minutes == hours == days == months == weekdays == "*"
    ):
        return f"每{second_interval}秒执行"

    if (
        seconds == "0"
        and minute_interval is not None
        and hours == days == months == weekdays == "*"
    ):
        if 60 % minute_interval == 0:
            return f"每{minute_interval}分钟执行"
        return f"每小时从第0分钟起，每隔{minute_interval}分钟执行"

    if seconds == minutes == "0" and hours == "*" and days == months == weekdays == "*":
        return "每小时整点执行"

    if (
        seconds == "0"
        and minutes.isdigit()
        and 0 <= int(minutes) <= 59
        and hours == days == months == weekdays == "*"
    ):
        return f"每小时第{int(minutes)}分钟执行"

    if (
        seconds == "0"
        and minutes.isdigit()
        and 0 <= int(minutes) <= 59
        and months == weekdays == "*"
    ):
        if hour_interval is not None and days == "*":
            return f"每天从0时起，每隔{hour_interval}小时在第{int(minutes)}分钟执行"
        if hours.isdigit() and 0 <= int(hours) <= 23:
            time_label = f"{int(hours):02d}:{int(minutes):02d}"
            if days == "*":
                return f"每天{time_label}执行"
            if day_interval is not None:
                return f"每月从1日起，每隔{day_interval}天于{time_label}执行"

    if (
        seconds == minutes == "0"
        and hours.isdigit()
        and days == months == "*"
        and weekdays.isdigit()
        and 0 <= int(hours) <= 23
        and 0 <= int(weekdays) <= 6
    ):
        return f"每周{_WEEKDAYS[int(weekdays)]}{int(hours):02d}:00执行"

    return "按自定义计划执行"


@dataclass(frozen=True)
class CronSchedule:
    expression: str
    timezone_name: str

    @classmethod
    def parse(cls, expression: str, timezone_name: str) -> CronSchedule:
        normalized_expression = " ".join(expression.split())
        if len(normalized_expression.split(" ")) != 6:
            raise ValueError("Cron expression must contain exactly six fields")

        try:
            validator = croniter(
                normalized_expression,
                datetime.now(timezone.utc),
                ret_type=datetime,
                second_at_beginning=True,
            )
            validator.get_next(datetime)
        except (CroniterBadCronError, CroniterBadDateError, KeyError, ValueError) as exc:
            raise ValueError(f"Invalid Cron expression: {expression}") from exc

        try:
            ZoneInfo(timezone_name)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"Unknown timezone: {timezone_name}") from exc

        return cls(
            expression=normalized_expression,
            timezone_name=timezone_name,
        )

    def next_after(self, instant: datetime) -> datetime:
        if instant.tzinfo is None or instant.utcoffset() is None:
            raise ValueError("instant must be timezone-aware")

        zone = ZoneInfo(self.timezone_name)
        current_utc = instant.astimezone(timezone.utc)
        local_base = current_utc.astimezone(zone).replace(tzinfo=None)
        schedule = croniter(
            self.expression,
            local_base,
            ret_type=datetime,
            second_at_beginning=True,
        )

        while True:
            local_candidate = schedule.get_next(datetime)
            candidate = local_candidate.replace(tzinfo=zone, fold=0)
            candidate_utc = candidate.astimezone(timezone.utc)
            round_trip = candidate_utc.astimezone(zone)

            if round_trip.replace(tzinfo=None) != local_candidate:
                continue
            if candidate_utc > current_utc:
                return candidate_utc

    def latest_before(self, instant: datetime) -> datetime | None:
        """Return the latest valid trigger strictly before an aware instant."""
        if instant.tzinfo is None or instant.utcoffset() is None:
            raise ValueError("instant must be timezone-aware")

        zone = ZoneInfo(self.timezone_name)
        current_utc = instant.astimezone(timezone.utc)
        cursor = current_utc.astimezone(zone).replace(tzinfo=None)

        while True:
            local_candidate = croniter(
                self.expression,
                cursor,
                ret_type=datetime,
                second_at_beginning=True,
            ).get_prev(datetime)
            candidate = local_candidate.replace(tzinfo=zone, fold=0)
            candidate_utc = candidate.astimezone(timezone.utc)
            round_trip = candidate_utc.astimezone(zone)

            if round_trip.replace(tzinfo=None) != local_candidate:
                cursor = local_candidate
                continue
            if candidate_utc < current_utc:
                return candidate_utc

    def describe(self) -> str:
        return f"{cron_human_description(self.expression)} · {self.timezone_name}"
