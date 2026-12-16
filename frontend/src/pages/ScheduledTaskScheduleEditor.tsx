import { useState } from "react";

const units = {
  minute: { label: "分钟", maximum: 59 },
  hour: { label: "小时", maximum: 23 },
  day: { label: "天", maximum: 31 },
} as const;

type IntervalUnit = keyof typeof units;
type Interval = { count: string; unit: IntervalUnit; time: string };
type ScheduleMode = "interval" | "cron";

const emptyInterval: Interval = { count: "", unit: "minute", time: "09:00" };

function boundedInteger(value: string, minimum: number, maximum: number) {
  const number = Number(value);
  return /^\d+$/.test(value) && number >= minimum && number <= maximum ? number : null;
}

function fieldInterval(value: string, maximum: number) {
  if (value === "*") return 1;
  return value.startsWith("*/") ? boundedInteger(value.slice(2), 1, maximum) : null;
}

function readInterval(expression: string): Interval | null {
  const fields = expression.trim().split(/\s+/);
  if (fields.length !== 6) return null;
  const [second, minute, hour, day, month, weekday] = fields;
  if (second !== "0" || month !== "*" || weekday !== "*") return null;

  const minuteStep = fieldInterval(minute, units.minute.maximum);
  if (minuteStep !== null && hour === "*" && day === "*") {
    return { ...emptyInterval, count: String(minuteStep), unit: "minute" };
  }

  const minuteOffset = boundedInteger(minute, 0, 59);
  if (minuteOffset === null) return null;
  const hourStep = fieldInterval(hour, units.hour.maximum);
  if (hourStep !== null && day === "*") {
    return { count: String(hourStep), unit: "hour", time: `00:${String(minuteOffset).padStart(2, "0")}` };
  }

  const hourOffset = boundedInteger(hour, 0, 23);
  const dayStep = fieldInterval(day, units.day.maximum);
  if (hourOffset === null || dayStep === null) return null;
  return { count: String(dayStep), unit: "day", time: `${String(hourOffset).padStart(2, "0")}:${String(minuteOffset).padStart(2, "0")}` };
}

function intervalCron({ count, unit, time }: Interval) {
  const interval = boundedInteger(count, 1, units[unit].maximum);
  if (interval === null) return "";
  const step = interval === 1 ? "*" : `*/${interval}`;
  if (unit === "minute") return `0 ${step} * * * *`;
  if (!time) return "";
  const [hour, minute] = time.split(":").map(Number);
  if (unit === "hour") return `0 ${minute} ${step} * * *`;
  return `0 ${minute} ${hour} ${step} * *`;
}

function intervalDescription({ count, unit, time }: Interval) {
  const interval = Number(count);
  if (unit === "minute") {
    if (interval === 1) return "每分钟执行";
    return 60 % interval === 0 ? `每${interval}分钟执行` : `每小时从第0分钟起，每隔${interval}分钟执行`;
  }
  if (unit === "hour") {
    const minute = Number(time.slice(3));
    if (interval === 1) return minute === 0 ? "每小时整点执行" : `每小时第${minute}分钟执行`;
    return `每天从0时起，每隔${interval}小时在第${minute}分钟执行`;
  }
  return interval === 1 ? `每天${time}执行` : `每月从1日起，每隔${interval}天于${time}执行`;
}

function describeSchedule(expression: string) {
  const interval = readInterval(expression);
  if (interval) return intervalDescription(interval);
  const fields = expression.trim().split(/\s+/);
  if (fields.length === 6 && fields.slice(1).every((field) => field === "*")) {
    const second = boundedInteger(fields[0], 1, 59);
    if (second !== null) return `每分钟第${second}秒执行`;
    const step = fieldInterval(fields[0], 59);
    if (step !== null && step > 1) return `每${step}秒执行`;
  }
  return "按自定义计划执行";
}

export function ScheduledTaskScheduleEditor({ expression, timezone, onChange }: {
  expression: string;
  timezone: string;
  onChange: (expression: string) => void;
}) {
  const [interval, setInterval] = useState(() => readInterval(expression) ?? emptyInterval);
  const [mode, setMode] = useState<ScheduleMode>(() => readInterval(expression) ? "interval" : "cron");
  const [previousCron, setPreviousCron] = useState(expression);

  function selectMode(nextMode: ScheduleMode) {
    setMode(nextMode);
    if (nextMode === "cron") {
      if (!expression) onChange(previousCron);
      return;
    }
    setPreviousCron(expression);
    const converted = readInterval(expression);
    setInterval(converted ?? emptyInterval);
    if (!converted) onChange("");
  }

  function updateInterval(next: Interval) {
    setInterval(next);
    onChange(intervalCron(next));
  }

  return (
    <div className="scheduled-task-schedule-editor">
      <label><span>计划格式</span><select aria-label="计划格式" value={mode} onChange={(event) => selectMode(event.target.value as ScheduleMode)}>
        <option value="interval">间隔</option>
        <option value="cron">Cron 表达式</option>
      </select></label>
      {mode === "interval" ? <>
        <div className="scheduled-task-interval-fields">
          <label><span>间隔数值</span><input type="number" min={1} max={units[interval.unit].maximum} step={1} value={interval.count}
            onChange={(event) => updateInterval({ ...interval, count: event.target.value })} /></label>
          <label><span>间隔单位</span><select aria-label="间隔单位" value={interval.unit}
            onChange={(event) => updateInterval({ ...interval, unit: event.target.value as IntervalUnit, time: interval.time || emptyInterval.time })}>
            {Object.entries(units).map(([key, unit]) => <option key={key} value={key}>{unit.label}</option>)}
          </select></label>
        </div>
        {interval.unit === "hour" && <label><span>每小时的分钟</span>
          <input type="number" min={0} max={59} step={1} value={interval.time.slice(3) ? Number(interval.time.slice(3)) : ""}
            onChange={(event) => {
              const minute = boundedInteger(event.target.value, 0, 59);
              updateInterval({ ...interval, time: minute === null ? "" : `00:${String(minute).padStart(2, "0")}` });
            }} />
        </label>}
        {interval.unit === "day" && <label><span>执行时间</span>
          <input type="time" value={interval.time} onChange={(event) => updateInterval({ ...interval, time: event.target.value })} />
        </label>}
      </> : <label><span>Cron（秒 分 时 日 月 周）</span>
        <input aria-label="Cron 表达式" value={expression} onChange={(event) => onChange(event.target.value)} />
      </label>}
      {expression && <small>计划预览：{describeSchedule(expression)} · {timezone}</small>}
    </div>
  );
}
