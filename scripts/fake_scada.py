"""Fake SCADA archive API that replays a real series, shifted into "now".

Usage: python scripts/fake_scada.py --csv real.csv [--temperature-csv temperature.csv]
                                    [--tz-offset-hours 5] [--port 7080]

CSV: header line, then ``datetime;value`` rows (Numbers export). Rows that are
not on the hour or have no value are skipped. Datetimes are local time
UTC+tz-offset-hours.

API
  POST /api/v1/read/archives  {"from", "to", "archive": [...], "step"} -> {archive: [[ts_ms, value], ...]}
      An archive whose path contains "/temperature/" gets the temperature
      series, every other archive gets the main one.
  GET /api/v1/weather/forecast?hours=N -> {"hourly": [{"timestamp", "temperature"}, ...]}
      Temperature for N hours from the current hour, taken from the temperature
      series with the shift of the last archive request. It is the recorded
      temperature, not a forecast made at the cutoff. lat/lon are ignored.
  POST /cutoff {"cutoff_ms": int | null}
      With a cutoff, the request window ending at "to" (the server's current
      hour) is served from the window ending at cutoff_ms: shift = to - cutoff_ms.
      Without one, real timestamps are served as they are.
  GET /state -> {"cutoff_ms", "last_shift_ms", "first_ms", "last_ms", "points"}

Standard library only, so it runs in any Python 3 image.
"""

import argparse
import bisect
import json
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HOUR_MS = 3_600_000
TEMPERATURE_MARK = "/temperature/"


def load_series(path: str, tz_offset_hours: float) -> tuple:
    tz = timezone(timedelta(hours=tz_offset_hours))
    points = {}
    with open(path, encoding="utf-8-sig") as handle:
        next(handle)  # header
        for line in handle:
            parts = line.strip().split(";")
            if len(parts) < 2 or not parts[1].strip():
                continue
            stamp = datetime.fromisoformat(parts[0].strip()).replace(tzinfo=tz)
            ts = int(stamp.timestamp() * 1000)
            if ts % HOUR_MS:
                continue
            points[ts] = float(parts[1].replace(",", "."))
    timestamps = sorted(points)
    return timestamps, [points[ts] for ts in timestamps]


class State:
    timestamps: list = []
    values: list = []
    temperature: tuple = ([], [])
    cutoff_ms = None
    last_shift_ms = 0


def window(series: tuple, start_ms: int, end_ms: int, shift: int) -> list:
    """Points of [start_ms, end_ms) in server time, read from the series shifted back."""
    timestamps, values = series
    lo = bisect.bisect_left(timestamps, start_ms - shift)
    hi = bisect.bisect_left(timestamps, end_ms - shift)
    return [[ts + shift, value] for ts, value in zip(timestamps[lo:hi], values[lo:hi])]


class Handler(BaseHTTPRequestHandler):
    def _send(self, status: int, payload) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(length) or b"{}")

    def do_GET(self) -> None:
        url = urlparse(self.path)
        if url.path.rstrip("/").endswith("/forecast"):
            hours = int(parse_qs(url.query).get("hours", ["24"])[0])
            start_ms = int(time.time() * 1000) // HOUR_MS * HOUR_MS
            points = window(State.temperature, start_ms, start_ms + hours * HOUR_MS, State.last_shift_ms)
            self._send(200, {"hourly": [{"timestamp": ts, "temperature": value} for ts, value in points]})
        elif url.path.rstrip("/") == "/state":
            self._send(200, {
                "cutoff_ms": State.cutoff_ms,
                "last_shift_ms": State.last_shift_ms,
                "first_ms": State.timestamps[0],
                "last_ms": State.timestamps[-1],
                "points": len(State.timestamps),
            })
        else:
            self._send(404, {"status": 404, "message": "not found"})

    def do_POST(self) -> None:
        body = self._body()
        if self.path.rstrip("/") == "/cutoff":
            State.cutoff_ms = body.get("cutoff_ms")
            self._send(200, {"cutoff_ms": State.cutoff_ms})
            return

        archives = body.get("archive") or ["archive"]
        start_ms, end_ms = int(body["from"]), int(body["to"])
        shift = end_ms - State.cutoff_ms if State.cutoff_ms is not None else 0
        State.last_shift_ms = shift
        main = (State.timestamps, State.values)
        result = {
            name: window(State.temperature if TEMPERATURE_MARK in name else main, start_ms, end_ms, shift)
            for name in archives
        }
        if not any(result.values()):
            self._send(200, {"status": 422, "message": "no data in the requested window"})
            return
        self._send(200, result)

    def log_message(self, fmt: str, *args) -> None:
        print("fake-scada:", fmt % args, flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--csv", required=True)
    parser.add_argument("--temperature-csv", help="same format as --csv; skipped if the file does not exist")
    parser.add_argument("--tz-offset-hours", type=float, default=5)
    parser.add_argument("--port", type=int, default=7080)
    args = parser.parse_args()

    State.timestamps, State.values = load_series(args.csv, args.tz_offset_hours)
    if args.temperature_csv and Path(args.temperature_csv).exists():
        State.temperature = load_series(args.temperature_csv, args.tz_offset_hours)
    print(f"fake-scada: {len(State.timestamps)} hourly points, "
          f"{len(State.temperature[0])} temperature points, port {args.port}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
