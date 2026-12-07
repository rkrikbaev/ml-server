"""Backtest ml-server on a real series replayed by the fake SCADA.

Usage: python scripts/backtest_real.py [--kit .test_kit_real] [--weeks 14] [--out .test_kit_real/report]

For each cutoff (now - k weeks, so hour of day and weekday match the server's
"now"), the fake SCADA serves history up to the cutoff, every model forecasts
24 hours through /predict -> /tasks, and the forecast is compared with the
actual values after the cutoff. Two references are computed from the data
directly: the value 24 hours earlier and 168 hours earlier.

Writes forecasts.csv, report.md and (if matplotlib is installed) backtest.png.
"""

import argparse
import csv
import json
import math
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fake_scada import load_series  # noqa: E402

HOUR_MS = 3_600_000
WEEK_MS = 7 * 24 * HOUR_MS
MODELS = {
    "real_prophet": "prophet (бандл)",
    "none": "prophet онлайн",
    "real_ar": "ar",
    "real_naive": "naive",
    "real_lgbm": "lgbm_forecast",
}
REFERENCES = {"ref_day": ("сутки назад", 24), "ref_week": ("неделю назад", 168)}
OBJECT_REF = "/root/FP/PROJECT/REAL/load"


def http_json(url: str, payload=None, timeout: float = 30) -> dict:
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as error:
        return json.loads(error.read() or b"{}")


def forecast(base_url: str, model: str, poll_s: int) -> dict:
    started = http_json(f"{base_url}/predict/{model}?version_alias=Production&object_ref={OBJECT_REF}")
    task_id = started.get("task_id") or (started.get("data") or {}).get("task_id")
    if not task_id:
        return {"status": None, "message": f"no task_id: {started}"}
    for _ in range(poll_s):
        result = http_json(f"{base_url}/tasks/{task_id}")
        if result.get("status") != 202:
            return result
        time.sleep(1)
    return {"status": 202, "message": "timeout"}


def metrics(errors: list, actuals: list) -> dict:
    if not errors:
        return {}
    n = len(errors)
    return {
        "n": n,
        "mae": sum(abs(e) for e in errors) / n,
        "rmse": math.sqrt(sum(e * e for e in errors) / n),
        "wape": 100 * sum(abs(e) for e in errors) / max(sum(abs(a) for a in actuals), 1e-9),
        "bias": sum(errors) / n,
    }


def iso(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


def plot(rows: list, cutoffs: list, names: dict, path: Path, tz_offset_ms: int, actual: dict) -> bool:
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        import matplotlib.dates as mdates
    except ImportError:
        return False

    fig = plt.figure(figsize=(14, 8))
    grid = fig.add_gridspec(2, 3, height_ratios=[3, 2])
    tops = [fig.add_subplot(grid[0, i]) for i in range(3)]
    bottom = fig.add_subplot(grid[1, :])
    local = lambda ts: datetime.fromtimestamp((ts + tz_offset_ms) / 1000, tz=timezone.utc).replace(tzinfo=None)  # noqa: E731
    # One panel per recent cutoff: a day of history, then the 24 h forecast window.
    for top, cutoff in zip(tops, cutoffs[-3:]):
        pts = [(t, actual[t]) for t in range(cutoff - 24 * HOUR_MS, cutoff + 24 * HOUR_MS, HOUR_MS) if t in actual]
        top.plot([local(t) for t, _ in pts], [v for _, v in pts], color="black", lw=2, label="факт")
        for key, label in names.items():
            if key == "real_naive":
                continue  # identical to "сутки назад"
            pts = sorted((r["ts_ms"], r["forecast"]) for r in rows if r["model"] == key and r["cutoff_ms"] == cutoff)
            if pts:
                top.plot([local(t) for t, _ in pts], [v for _, v in pts], lw=1.2,
                         color=f"C{list(names).index(key)}", label=label)
        top.axvline(local(cutoff), color="grey", ls=":", lw=1)
        top.set_title(f"отсечение {local(cutoff):%d.%m %H:%M} (местное)", fontsize=10)
        top.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))
    tops[0].legend(fontsize=7)

    for key, label in names.items():
        by_h = {}
        for r in rows:
            if r["model"] == key:
                by_h.setdefault(r["h"], []).append(abs(r["forecast"] - r["actual"]))
        hs = sorted(by_h)
        bottom.plot(hs, [sum(by_h[h]) / len(by_h[h]) for h in hs], marker="o", ms=3,
                    color=f"C{list(names).index(key)}", label=label)
    bottom.set_xlabel("шаг прогноза, ч")
    bottom.set_ylabel("MAE")
    bottom.set_title("Средняя абсолютная ошибка по шагу прогноза")
    bottom.legend(ncol=3, fontsize=8)
    fig.tight_layout()
    fig.savefig(path, dpi=120)
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--kit", default=".test_kit_real")
    parser.add_argument("--base-url", default="http://localhost:8030")
    parser.add_argument("--scada-url", default="http://localhost:7081")
    parser.add_argument("--weeks", type=int, default=14)
    parser.add_argument("--poll-s", type=int, default=90)
    parser.add_argument("--out")
    args = parser.parse_args()

    kit = Path(args.kit)
    info = json.loads((kit / "kit.json").read_text())
    tz_offset_ms = int(info["tz_offset_hours"] * HOUR_MS)
    models = {key: label for key, label in MODELS.items() if key in info.get("models", MODELS)}
    timestamps, values = load_series(str(kit / "real.csv"), info["tz_offset_hours"])
    actual = dict(zip(timestamps, values))
    train_until_ms = int(datetime.fromisoformat(info["train_until_utc"]).replace(tzinfo=timezone.utc).timestamp() * 1000)

    now_hour = int(time.time() * 1000) // HOUR_MS * HOUR_MS
    cutoffs = []
    k = 1
    while len(cutoffs) < args.weeks:
        cutoff = now_hour - k * WEEK_MS
        k += 1
        if cutoff < train_until_ms:
            break
        if cutoff + 24 * HOUR_MS - HOUR_MS <= timestamps[-1]:
            cutoffs.append(cutoff)
    cutoffs.sort()
    if not cutoffs:
        sys.exit("No cutoff fits between train_until and the end of the series")

    rows, failures = [], []
    for cutoff in cutoffs:
        http_json(f"{args.scada_url}/cutoff", {"cutoff_ms": cutoff})
        line = [f"cutoff {iso(cutoff)} UTC:"]
        for model in models:
            result = forecast(args.base_url, model, args.poll_s)
            output = (result.get("data") or {}).get("output") or []
            if result.get("status") != 200 or not output:
                failures.append((iso(cutoff), model, result.get("status"), str(result.get("message"))[:150]))
                line.append(f"{model}=FAIL({result.get('status')})")
                continue
            shift = http_json(f"{args.scada_url}/state")["last_shift_ms"]
            compared = 0
            for h, (ts, value, _) in enumerate(output, start=1):
                real_ts = int(ts) - shift
                if value is not None and real_ts in actual:
                    compared += 1
                    rows.append({"cutoff_ms": cutoff, "model": model, "h": h, "ts_ms": real_ts,
                                 "forecast": float(value), "actual": actual[real_ts]})
            if not compared:
                failures.append((iso(cutoff), model, 200, "в ответе нет значений, сравнимых с фактом"))
            line.append(f"{model}=ok({compared})")
        for key, (_, lag) in REFERENCES.items():
            for h in range(1, 25):
                ts = cutoff + (h - 1) * HOUR_MS
                if ts in actual and ts - lag * HOUR_MS in actual:
                    rows.append({"cutoff_ms": cutoff, "model": key, "h": h, "ts_ms": ts,
                                 "forecast": actual[ts - lag * HOUR_MS], "actual": actual[ts]})
        print(" ".join(line), flush=True)
    http_json(f"{args.scada_url}/cutoff", {"cutoff_ms": None})

    out = Path(args.out or kit / "report")
    out.mkdir(parents=True, exist_ok=True)
    with open(out / "forecasts.csv", "w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["cutoff_utc", "model", "h", "ts_utc", "forecast", "actual"])
        for r in rows:
            writer.writerow([iso(r["cutoff_ms"]), r["model"], r["h"], iso(r["ts_ms"]), round(r["forecast"], 4), r["actual"]])

    names = {**models, **{k: v[0] for k, v in REFERENCES.items()}}
    table = []
    for key, label in names.items():
        sel = [r for r in rows if r["model"] == key]
        m = metrics([r["forecast"] - r["actual"] for r in sel], [r["actual"] for r in sel])
        if m:
            table.append((m["mae"], f"| {label} | `{key}` | {m['n']} | {m['mae']:.3f} | {m['rmse']:.3f} | {m['wape']:.1f} | {m['bias']:+.3f} |"))
    table.sort()
    has_plot = plot(rows, cutoffs, names, out / "backtest.png", tz_offset_ms, actual)

    report = [
        "# Бэктест ml-server на реальном ряду",
        "",
        f"- Ряд: {info['points']} часовых точек, {info['series_first_utc']} .. {info['series_last_utc']} UTC "
        f"(метки файла приняты как UTC{info['tz_offset_hours']:+g}).",
        f"- `real_prophet` обучен на данных до {info['train_until_utc']} UTC; все точки отсечения позже.",
        *([f"- `real_lgbm` обучен пайплайном `lgbm_forecast` на тех же данных до {info['train_until_utc']} UTC. "
           "Температура взята из архива Open-Meteo, в том числе на часы прогноза: "
           "это записанная температура, а не прогноз погоды на момент отсечения."]
          if "real_lgbm" in models else []),
        f"- Точек отсечения: {len(cutoffs)}, с {iso(cutoffs[0])} по {iso(cutoffs[-1])} UTC, шаг 7 суток; "
        "горизонт 24 ч, история 336 ч.",
        "- Модели работали через сервер (`/predict` → `/tasks`), историю отдавал фейковый SCADA.",
        "  Эталоны «сутки назад» и «неделю назад» посчитаны прямо по данным.",
        "",
        "| Модель | model_id | Точек | MAE | RMSE | WAPE, % | Смещение |",
        "|---|---|---|---|---|---|---|",
        *[line for _, line in table],
        "",
        "WAPE = Σ|ошибка| / Σ|факт|. Смещение = средняя (прогноз − факт).",
    ]
    if failures:
        report += ["", "## Неудачные запросы", "", "| Отсечение UTC | Модель | Статус | Сообщение |", "|---|---|---|---|"]
        report += [f"| {c} | `{m}` | {s} | {msg} |" for c, m, s, msg in failures]
    if has_plot:
        report += ["", "![backtest](backtest.png)"]
    (out / "report.md").write_text("\n".join(report) + "\n")
    print("\n".join(report))
    print(f"\nReport: {out.resolve() / 'report.md'}")


if __name__ == "__main__":
    main()
