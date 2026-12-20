"""
FastAPI web server — replaces the PySide6 desktop GUI.

Endpoints:
  GET  /            → index.html (SPA)
  WS   /ws          → real-time push (data, connection, write_result, log)
  POST /api/connect → start Modbus worker
  POST /api/disconnect
  POST /api/write   → enqueue a register write
  GET  /api/read    → synchronous single-register read (for control panel prefill)
  GET  /api/state   → current connection state + last snapshot + log tail
  GET  /api/ha/snapshot → flat JSON snapshot for Home Assistant REST sensor
"""

from __future__ import annotations

import asyncio
import bisect
import json
import logging
import math
import os
import statistics
import tempfile
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException
from fastapi.responses import HTMLResponse, FileResponse
from pydantic import BaseModel, Field

from pymodbus.client import ModbusTcpClient

from . import config
from .modbus_client import ModbusWorker
from .prices import PriceWorker, worker_from_env as prices_from_env
from .solcast import SolcastWorker, worker_from_env as solcast_from_env
from .consumption_model import ConsumptionModel, slot_average
from . import optimizer
from .solar_calibration import SolarCalibration
from .ev_charger import EVChargerWorker, worker_from_env as ev_charger_from_env
from .nas_backup import NasBackupWorker, worker_from_env as nas_backup_from_env
from .auto_controller import (
    AutoController, arbitrage_enabled, arbitrage_min_gain, battery_load_w, grid_charge_enabled,
    optimizer_enabled, optimizer_switch_penalty, battery_wear_dkk, USABLE_CAP_FACTOR, optimizer_slots, plan_end_ms, FULL_SOC,
    NEGATIVE_EXPORT_DKK, EXPORT_RESUME_DKK, CHEAP_IMPORT_DKK,
    GRID_CHARGE_W, GRID_CHARGE_TARGET_MAX, GRID_CHARGE_RESTART_GAP,
    FORCE_CHARGE_SOC_MAX, MAX_FORCE_CHARGE_W,
    CHARGE_MARGIN_DKK, CHARGE_HORIZON_H,
    CHARGE_EFF, DISCHARGE_EFF, PLAN_MIN_SOC, GRID_CHARGE_MIN_KWH,
    plan_grid_charge_shortfall,
    HOLD_DELTA_DKK, HOLD_HORIZON_H, MAX_HOLD_IMPORT_DKK, MIN_SOC_HOLD,
    HOLD_SOLAR_REFILL_FACTOR,
    ARBIT_MARGIN_DKK, MIN_SOC_ARBIT, ARBIT_HORIZON_H, ARBIT_MIN_EXCESS_KWH,
)
from . import store

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / 'static'

# ── Shared state (module-level, single-process) ───────────────────────────────
_worker: Optional[ModbusWorker] = None
_connected: bool = False
_connection_msg: str = 'Not connected'
_last_data: dict = {}
_log_buffer: list[dict] = []
_ws_clients: set[WebSocket] = set()
_loop: Optional[asyncio.AbstractEventLoop] = None
_msg_queue: Optional[asyncio.Queue] = None

_price_worker: Optional[PriceWorker] = None
_last_prices: list[dict] = []
_price_status: str = 'Not configured'
_price_status_ok: bool = False

_solcast_worker: Optional[SolcastWorker] = None
_last_solar_forecast: list[dict] = []
_solcast_status: str = 'Not configured'
_solcast_status_ok: bool = False

_consumption_model: Optional[ConsumptionModel] = None
_last_consumption_forecast: list[dict] = []
_last_power_forecast: list[dict] = []
_last_sim_soc: float | None = None  # SoC anchor used for the last simulation run
_auto_controller: AutoController = AutoController()
_MODEL_PATH = Path(__file__).parent.parent / 'lyset_model.json'
_solar_cal: SolarCalibration = SolarCalibration()
_SOLAR_CAL_PATH = Path(__file__).parent.parent / 'lyset_solar_cal.json'


_nas_backup_worker: Optional[NasBackupWorker] = None
_ev_charger_worker: Optional[EVChargerWorker] = None
_last_ev_charger_data: dict = {}
_ev_charger_status: str = 'Not configured'
_ev_charger_status_ok: bool = False
_ev_charger_prev_energy: Optional[float] = None  # last total_energy_charged, for _derive_ev_charging
_TZ_LOCAL = ZoneInfo('Europe/Copenhagen')

# Accumulator: collect 10-s Modbus samples within the current 15-min slot
_slot_samples: list[float] = []   # watts values
_slot_key: int = -1               # int(ts_utc / 900)
# One-shot battery-sign diagnostic (see _on_data): counts captured samples.
_disch_diag: dict = {'n': 0}
_backfill_done: bool = False      # run historical prediction backfill once per process
_last_batt_soc: float | None = None  # used to detect single-poll SoC outliers
_last_batt_soc_ts: float = 0.0      # unix timestamp of last accepted SoC reading
_pv_yield_logged: float | None = None  # last daily_yield value written to daily_solar table


# ── WebSocket broadcast ───────────────────────────────────────────────────────

async def _broadcaster():
    """Asyncio task: drain _msg_queue and fan out to all WebSocket clients."""
    while True:
        try:
            text: str = await _msg_queue.get()
            dead: set[WebSocket] = set()
            for ws in list(_ws_clients):
                try:
                    await ws.send_text(text)
                except Exception:
                    dead.add(ws)
            for ws in dead:
                try:
                    await ws.close()
                except Exception:
                    pass
            _ws_clients.difference_update(dead)
        except Exception as exc:
            log.error('Broadcaster error: %s', exc)


def _push(msg: dict):
    """Thread-safe push: serialise msg and schedule delivery on the asyncio loop."""
    if _loop and _msg_queue is not None and not _loop.is_closed():
        text = json.dumps(msg, default=str)
        _loop.call_soon_threadsafe(_msg_queue.put_nowait, text)


# ── Log handler that forwards Python log records to the browser ───────────────

class _TZFormatter(logging.Formatter):
    """logging.Formatter that renders asctime in Danish local time, not the
    server's timezone (the Proxmox LXC runs in UTC)."""
    def formatTime(self, record, datefmt=None):
        dt = datetime.fromtimestamp(record.created, _TZ_LOCAL)
        return dt.strftime(datefmt or '%H:%M:%S')


class _WebLogHandler(logging.Handler):
    _LEVELS = {
        logging.DEBUG:    'debug',
        logging.INFO:     'info',
        logging.WARNING:  'warn',
        logging.ERROR:    'error',
        logging.CRITICAL: 'error',
    }

    def __init__(self):
        super().__init__()
        self.setFormatter(_TZFormatter(
            '%(asctime)s  %(levelname)-8s  %(name)s — %(message)s',
            datefmt='%H:%M:%S',
        ))

    def emit(self, record: logging.LogRecord):
        try:
            entry = {
                't': datetime.now(_TZ_LOCAL).strftime('%H:%M:%S'),
                'level': self._LEVELS.get(record.levelno, 'info'),
                'msg': self.format(record),
            }
            _log_buffer.append(entry)
            if len(_log_buffer) > 500:
                _log_buffer.pop(0)
            _push({'type': 'log', 'entry': entry})
        except Exception:
            pass


# ── SoC forecast simulation ───────────────────────────────────────────────────

def _price_at(prices_sorted: list[dict], ts_ms: int) -> float | None:
    """Import price of the slot covering ts_ms — the latest record at or before it.
    Assumes prices_sorted is ascending by 'ts'."""
    best = None
    for p in prices_sorted:
        if p['ts'] <= ts_ms:
            best = p
        else:
            break
    return best.get('import') if best else None


def _optimizer_plan_modes(start_soc, capacity_kwh, solar_fc, load_fc, prices_sorted, gc_state,
                          min_soc, charge_eff, discharge_eff, cutoff_ms) -> dict:
    """One optimiser plan → {slot ts_ms: mode}, as far as the controller itself plans
    (plan_end_ms); later slots are absent, i.e. plain self-consumption."""
    solar_by_ts = {r['ts_ms']: r.get('pv_w') or 0.0 for r in solar_fc}
    load_by_ts  = {r['ts_ms']: battery_load_w(r) for r in load_fc if r.get('w') is not None}
    p_ts = [p['ts'] for p in prices_sorted]
    def _price_pair(t):
        i = bisect.bisect_right(p_ts, t) - 1
        return (prices_sorted[i]['import'], prices_sorted[i].get('export') or 0.0) if i >= 0 else None
    first = int((cutoff_ms // 900_000 + 1) * 900_000)
    end   = min(max(r['ts_ms'] for r in solar_fc) + 1, plan_end_ms(prices_sorted, first))
    slots = optimizer_slots(first, end, lambda t: solar_by_ts.get((t // 1_800_000 + 1) * 1_800_000, 0.0),
                            lambda t: load_by_ts.get(t, 0.0), _price_pair)
    modes = optimizer.plan(start_soc, optimizer.CHARGE if gc_state else optimizer.SC, slots,
                           capacity_kwh, optimizer_switch_penalty(), min_soc,
                           min(GRID_CHARGE_W / 1000.0, capacity_kwh / USABLE_CAP_FACTOR * 0.5),
                           charge_eff, discharge_eff, wear=battery_wear_dkk())
    return {sl['ts']: m for sl, m in zip(slots, modes)}


def _simulate_soc(
    start_soc: float,
    capacity_kwh: float,
    solar_fc: list[dict],
    load_fc: list[dict],
    prices: list[dict] | None = None,
    gc_state: bool = False,
    neg_state: bool = False,
    min_soc: float = PLAN_MIN_SOC,
    charge_eff: float = CHARGE_EFF,
    discharge_eff: float = DISCHARGE_EFF,
    start_ms: int = None,
    opt_modes: dict | None = None,
) -> list[dict]:
    """
    Simulate battery SoC, battery power, and grid power forward from start_ms.

    opt_modes: {slot ts_ms: optimizer mode} to follow when the optimiser is on;
               computed here when not given (see _optimizer_plan_modes).

    start_ms:  anchor timestamp (default: now). Pass a past timestamp to backfill.
    solar_fc:  [{ts_ms, pv_w}, ...]  — 30-min period_end UTC ms
    load_fc:   [{ts_ms, w}, ...]     — 15-min slot_start UTC ms
    prices:    [{ts, import, export}, ...] — when provided, mirrors auto-controller
               decision logic (force-charge on negative export, grid-charge on
               cheap import) per slot.  None → pure self-consumption model.
    gc_state:  current grid-charge hysteresis state (True = currently charging)

    Returns:   [{ts_ms, soc, batt_w, grid_w}, ...]
      batt_w: positive = charging, negative = discharging  (matches batt_power key)
      grid_w: positive = importing, negative = exporting   (matches meter_active_power key)

    Iterates over a 15-min time grid (not solar_fc records) so that night periods
    — which Solcast omits entirely because PV=0 — are still stepped through and the
    battery correctly discharges overnight. The grid matches the consumption
    forecast's 15-min slots, and each record is labelled at its slot-START ts_ms
    (the same convention the house-needs line uses), so the plotted battery-power
    line coincides with the house-load line instead of sitting a coarse 30-min
    backward average above it. PV, still on Solcast's 30-min resolution, is read
    from the 30-min period enclosing each 15-min step.
    """
    if not solar_fc or capacity_kwh <= 0:
        return []

    SLOT_MS  = 15 * 60 * 1000  # 15-min steps matching the consumption forecast
    SLOT_H   = SLOT_MS / 3_600_000  # hours per step (0.25) for energy integration
    SOLAR_MS = 30 * 60 * 1000  # Solcast resolution — each 15-min step reads its
                               # enclosing 30-min PV period
    cutoff_ms = start_ms if start_ms is not None else int(time.time() * 1000)

    # Index solar by period-end ts; night periods (omitted by Solcast) default to 0 W
    solar_by_ts  = {r['ts_ms']: r.get('pv_w') or 0.0 for r in solar_fc}
    # load_by_ts is what the BATTERY must cover (battery_load_w drops the EV part
    # under the EV lock); ev_by_ts is the rest, served straight from the grid.
    load_by_ts   = {r['ts_ms']: battery_load_w(r) for r in load_fc if r.get('w') is not None}
    ev_by_ts     = {r['ts_ms']: r['w'] - load_by_ts[r['ts_ms']]
                    for r in load_fc if r.get('w') is not None}
    max_power_kw = capacity_kwh / USABLE_CAP_FACTOR * 0.5  # C/2 — LUNA2000 rated charge rate heuristic

    # Price lookup: sorted ascending so we can walk a pointer forward
    prices_sorted = sorted(prices, key=lambda p: p['ts']) if prices else []
    price_ptr     = 0
    arb_enabled   = arbitrage_enabled()  # Settings toggle; mirrors _decide's gate
    gc_enabled    = grid_charge_enabled()
    arb_min_gain  = arbitrage_min_gain()  # required % gain vs opportunity cost

    end_ms        = max(r['ts_ms'] for r in solar_fc)
    first_slot_ms = int((cutoff_ms // SLOT_MS + 1) * SLOT_MS)

    # Optimiser on: plot ITS plan in place of the grid-charge/hold rules, so the chart
    # shows what the controller will actually do.
    if opt_modes is None and prices_sorted and optimizer_enabled():
        opt_modes = _optimizer_plan_modes(start_soc, capacity_kwh, solar_fc, load_fc, prices_sorted,
                                          gc_state, min_soc, charge_eff, discharge_eff, cutoff_ms)

    soc        = start_soc
    gc_active  = gc_state   # grid-charge commitment state across steps
    gc_floor   = None       # cheapest import banked this charge episode (reset by a PV
                            # surplus) — blocks re-charging at a dearer evening slot
    neg_active = neg_state  # zero-export hysteresis state across steps
    result    = [{'ts_ms': cutoff_ms, 'soc': round(soc, 1), 'batt_w': None, 'grid_w': None}]

    for ts_ms in range(first_slot_ms, int(end_ms) + 1, SLOT_MS):
        # ts_ms is a 15-min slot-START, matching the consumption forecast's own
        # ts_ms convention, so the plotted discharge point lands on the same x as
        # the house-needs line for that slot. PV is a power that's flat across its
        # 30-min Solcast period, so read the period enclosing this slot-start.
        pv_w   = solar_by_ts.get((ts_ms // SOLAR_MS + 1) * SOLAR_MS, 0.0)
        load_w = load_by_ts.get(ts_ms)
        if load_w is None:
            continue  # beyond load forecast window — stop stepping

        net_kw = (pv_w - load_w) / 1000.0
        if net_kw > 0:      # PV surplus → fresh cheap episode, clear the charge floor
            gc_floor = None

        # Advance price pointer to the most recent price at or before this slot
        while (price_ptr + 1 < len(prices_sorted)
               and prices_sorted[price_ptr + 1]['ts'] <= ts_ms):
            price_ptr += 1
        cur_price = (prices_sorted[price_ptr]
                     if price_ptr < len(prices_sorted)
                     and prices_sorted[price_ptr]['ts'] <= ts_ms
                     else None)

        if cur_price and prices_sorted:
            # Mirror AutoController._decide priority order:
            #   1 negative export → self-consumption
            #   2 grid charge   3 hold (deficit only)   4 arbitrage   5 self-consumption
            export_dkk = cur_price.get('export') or 0.0
            import_dkk = cur_price.get('import') or 0.5

            future_from_here = prices_sorted[price_ptr + 1:]

            # Asymmetric hysteresis mirrors AutoController: curtail the instant export
            # < 0, but once curtailing hold until the price is clearly positive so a
            # near-zero export price can't flip the decision (and the plotted export
            # line) every slot.
            neg_thresh = EXPORT_RESUME_DKK if neg_active else NEGATIVE_EXPORT_DKK
            do_neg = export_dkk < neg_thresh
            neg_active = do_neg
            do_gc = do_hold = do_arbit = False
            if not do_neg:
                # Grid charge: pre-charge for a coming expensive deficit (mirrors
                # AutoController branch 2 via the shared plan_grid_charge_shortfall).
                # Forward-simulate the pack over the charge horizon; if the house would
                # run it dry during slots priced above now's loss-adjusted cost, bank that
                # shortfall now — up to 100 % SoC, sized to meet the house until solar
                # surplus returns. Solar refill is modelled, so a deficit the midday sun
                # covers for free produces no shortfall (no wasteful import).
                charge_end = ts_ms + CHARGE_HORIZON_H * 3_600_000
                gc_slots = [
                    {'ts': t, 'import': _price_at(prices_sorted, t),
                     'solar_w': solar_by_ts.get((t // SOLAR_MS + 1) * SOLAR_MS, 0.0),
                     'load_w':  load_by_ts.get(t, 0.0)}
                    for t in range(ts_ms + SLOT_MS, int(charge_end) + 1, SLOT_MS)
                ]
                shortfall_kwh, first_dear_ts = plan_grid_charge_shortfall(
                    gc_slots, soc, capacity_kwh, min_soc, import_dkk, CHARGE_MARGIN_DKK,
                    charge_eff, discharge_eff,
                )
                if (opt_modes is None and gc_enabled and shortfall_kwh > GRID_CHARGE_MIN_KWH
                        and soc < GRID_CHARGE_TARGET_MAX):
                    gc_target = min(GRID_CHARGE_TARGET_MAX,
                                    soc + shortfall_kwh / capacity_kwh * 100.0)
                    pre = [s['import'] for s in gc_slots if s['import'] is not None
                           and (first_dear_ts is None or s['ts'] < first_dear_ts)]
                    price_ok = (not pre) or import_dkk <= min(pre) + CHARGE_MARGIN_DKK
                    # One block, not a picket fence (mirrors AutoController): once charging
                    # (gc_active) finish the block; otherwise START only at a cheap slot
                    # that isn't dearer than the cheapest already banked this episode
                    # (gc_floor + margin). The floor stops the pack sawtoothing against the
                    # evening discharge when the overnight deficit exceeds pack capacity.
                    not_dearer = gc_floor is None or import_dkk <= gc_floor + CHARGE_MARGIN_DKK
                    room = soc < GRID_CHARGE_TARGET_MAX - GRID_CHARGE_RESTART_GAP
                    do_gc = soc < gc_target and (gc_active or (price_ok and not_dearer and room))
                    if do_gc:
                        gc_floor = import_dkk if gc_floor is None else min(gc_floor, import_dkk)

                if opt_modes is not None:
                    om = opt_modes.get(ts_ms, optimizer.SC)
                    # Mirrors the controller: CHARGE at a full pack is executed as HOLD.
                    do_gc     = om == optimizer.CHARGE and soc < FULL_SOC
                    do_hold   = om == optimizer.HOLD or (om == optimizer.CHARGE and soc >= FULL_SOC)
                    gc_target = 100.0

                # Hold: deficit now AND a significantly more expensive slot is coming soon
                if opt_modes is None and not do_gc and net_kw < 0:
                    hold_end = ts_ms + HOLD_HORIZON_H * 3_600_000
                    h_win = [p for p in future_from_here if p['ts'] <= hold_end]
                    if (h_win
                            and import_dkk < MAX_HOLD_IMPORT_DKK
                            and soc > MIN_SOC_HOLD):
                        peak_p = max(h_win, key=lambda p: p['import'])
                        # Solar-aware: don't hoard for a peak the sun will refill the
                        # pack for. Sum forecast PV between now and the peak; suppress
                        # the hold when it covers the battery (mirrors AutoController).
                        solar_kwh = sum(
                            solar_by_ts.get((t // SOLAR_MS + 1) * SOLAR_MS, 0.0)
                            / 1000.0 * SLOT_H
                            for t in range(ts_ms + SLOT_MS, peak_p['ts'] + 1, SLOT_MS)
                        )
                        solar_will_refill = solar_kwh >= capacity_kwh * HOLD_SOLAR_REFILL_FACTOR
                        do_hold = (
                            peak_p['import'] > import_dkk + HOLD_DELTA_DKK
                            and not solar_will_refill
                        )

                # Arbitrage business case (mirrors AutoController._decide branch 4):
                # export only makes sense if it beats the OPPORTUNITY COST of the
                # stored energy — self-consuming it at the most expensive upcoming
                # import. Require export_now ≥ max_upcoming_import × (1 + min_gain);
                # since import > export for a given hour, this can never lose money by
                # dumping the pack into a peak and re-importing the house load higher.
                if arb_enabled and not do_gc and not do_hold and soc > MIN_SOC_ARBIT:
                    arbit_end = ts_ms + ARBIT_HORIZON_H * 3_600_000
                    a_win = [p for p in future_from_here if p['ts'] <= arbit_end]
                    if a_win and export_dkk >= max(p['import'] for p in a_win) * (1.0 + arb_min_gain):
                        # Secondary SoC guard: keep any energy still needed for future
                        # slots pricier than today's export (≈0 under the gate above).
                        available_kwh = max(0.0, (soc - MIN_SOC_ARBIT) / 100.0 * capacity_kwh)
                        reserve_kwh   = 0.0
                        for lt, lw in load_by_ts.items():
                            if lt <= ts_ms or lt > arbit_end:
                                continue
                            imp = _price_at(prices_sorted, lt)
                            if imp is None or imp <= export_dkk:
                                continue
                            # 15-min load slot lt sits in the 30-min solar period
                            # ending at the next boundary (same mapping as above).
                            period_end = (lt // SOLAR_MS + 1) * SOLAR_MS
                            deficit_w  = max(0.0, lw - solar_by_ts.get(period_end, 0.0))
                            reserve_kwh += deficit_w / 1000.0 * 0.25
                        do_arbit = (available_kwh - reserve_kwh) > ARBIT_MIN_EXCESS_KWH

            # Each branch sets only the INTENDED battery power (+ hysteresis state);
            # the SoC-headroom clamp and the grid/energy accounting are unified below
            # so no branch can charge more than the pack can absorb this slot.
            curtail_export = False   # do_neg: curtail surplus rather than export it
            if do_neg:
                # Negative export → charge from surplus only (never import, never
                # discharge). The export-limit overlay (47415=zero export) curtails
                # any surplus beyond what the battery absorbs, so net feed-in is 0.
                gc_active      = False
                curtail_export = True
                batt_kw        = 0.0 if net_kw <= 0 else min(net_kw, max_power_kw)

            elif do_gc:
                gc_active = True
                # The live controller re-checks every 15 s and stops at the target;
                # a whole 15-min step at full rate would overshoot it.
                to_target_kw = ((gc_target - soc) / 100.0 * capacity_kwh
                                / (SLOT_H * charge_eff))
                batt_kw   = min(GRID_CHARGE_W / 1000.0, max_power_kw, to_target_kw)

            elif do_hold:
                gc_active = False
                batt_kw   = 0.0

            elif do_arbit:
                gc_active = False
                batt_kw   = 0.0 if soc <= MIN_SOC_ARBIT else -min(GRID_CHARGE_W / 1000.0, max_power_kw)

            else:
                # Self-consumption (default): charge a surplus, discharge a deficit.
                gc_active = False
                batt_kw   = min(net_kw, max_power_kw) if net_kw >= 0 else max(net_kw, -max_power_kw)

        else:
            # No price data — pure self-consumption
            do_hold = False
            curtail_export = False
            batt_kw = min(net_kw, max_power_kw) if net_kw >= 0 else max(net_kw, -max_power_kw)

        # ── Physical SoC clamp (shared by every branch) ───────────────────────
        # Cap the battery power to the headroom (charging) or usable charge above
        # min_soc (discharging) actually available in THIS 15-min slot. Without this
        # a near-full pack was shown charging a full slot's worth it can't hold — the
        # overshoot was silently dropped by the min(100, …) below and misreported as
        # a charge spike at ~100% SoC. The remainder of a surplus then correctly
        # exports (grid_kw < 0) instead of vanishing into the battery.
        if batt_kw > 0:
            head_kwh      = max(0.0, (100.0 - soc) / 100.0 * capacity_kwh)
            max_charge_kw = head_kwh / (SLOT_H * charge_eff) if charge_eff > 0 else 0.0
            batt_kw = min(batt_kw, max_charge_kw)
        elif batt_kw < 0:
            avail_kwh  = max(0.0, (soc - min_soc) / 100.0 * capacity_kwh)
            max_dis_kw = avail_kwh * discharge_eff / SLOT_H
            batt_kw = max(batt_kw, -max_dis_kw)

        energy_kwh = batt_kw * SLOT_H * (charge_eff if batt_kw >= 0 else 1.0 / discharge_eff)
        if do_hold:
            energy_kwh -= optimizer.HOLD_DRAIN_KW * SLOT_H
        grid_kw    = batt_kw - net_kw + ev_by_ts.get(ts_ms, 0.0) / 1000.0
        if curtail_export:
            grid_kw = max(0.0, grid_kw)   # negative export: curtail surplus, never sell

        soc = max(min_soc, min(100.0, soc + energy_kwh / capacity_kwh * 100.0))
        result.append({
            'ts_ms': ts_ms,
            'soc':    round(soc, 1),
            'batt_w': round(batt_kw * 1000),
            'grid_w': round(grid_kw * 1000),
        })

    # Smooth the SoC column with a 3-point median to remove load-forecast noise
    # that Chart.js bezier interpolation would otherwise amplify into visible spikes.
    socs = [r['soc'] for r in result]
    n = len(socs)
    if n >= 3:
        smoothed = [
            round(statistics.median(socs[max(0, i-1):min(n, i+2)]), 1)
            for i in range(n)
        ]
        for r, s in zip(result, smoothed):
            r['soc'] = s

    return result


# ── Power forecast helpers ────────────────────────────────────────────────────

def _simulate_soc_with_bands(
    start_soc: float,
    capacity_kwh: float,
    solar_fc: list[dict],
    load_fc: list[dict],
    **kwargs,
) -> list[dict]:
    """Run the plan simulation for the mean forecast, then attach a P10/P90
    confidence band to every slot (soc / batt_w / grid_w).

    The band comes from re-running the same simulation over the forecast
    uncertainty envelope:
      • optimistic  — P90 solar + P10 load  (most sun, least house draw)
      • pessimistic — P10 solar + P90 load  (least sun, most house draw)
    For each field the per-slot band is [min, max] across the two envelope runs,
    which handles every sign convention automatically (a bound that is 'high' for
    SoC is 'low' for grid import). Where a forecast lacks P10/P90 (e.g. a stored
    consumption series that only kept its mean), the mean is used for both bounds
    so that field simply contributes no width — the band still reflects whatever
    uncertainty the other input carries (solar dominates the daytime spread).
    """
    # With the optimiser on, every run follows ONE plan (made on the mean forecast):
    # the band then shows what solar/load uncertainty does to that schedule, instead of
    # each envelope re-optimising and flipping modes slot by slot.
    prices = kwargs.get('prices')
    if prices and solar_fc and capacity_kwh > 0 and optimizer_enabled():
        kwargs['opt_modes'] = _optimizer_plan_modes(
            start_soc, capacity_kwh, solar_fc, load_fc, sorted(prices, key=lambda p: p['ts']),
            kwargs.get('gc_state', False), kwargs.get('min_soc', PLAN_MIN_SOC),
            kwargs.get('charge_eff', CHARGE_EFF), kwargs.get('discharge_eff', DISCHARGE_EFF),
            kwargs.get('start_ms') or int(time.time() * 1000))
    base = _simulate_soc(start_soc, capacity_kwh, solar_fc, load_fc, **kwargs)
    if not base:
        return base

    def _swap(records: list[dict], mean_key: str, bound_key: str) -> list[dict]:
        out = []
        for r in records:
            b = r.get(bound_key)
            out.append(r if b is None else {**r, mean_key: b})
        return out

    solar_lo = _swap(solar_fc, 'pv_w', 'p10_w')
    solar_hi = _swap(solar_fc, 'pv_w', 'p90_w')
    load_lo  = _swap(load_fc,  'w',    'p10_w')
    load_hi  = _swap(load_fc,  'w',    'p90_w')

    opt  = _simulate_soc(start_soc, capacity_kwh, solar_hi, load_lo, **kwargs)
    pess = _simulate_soc(start_soc, capacity_kwh, solar_lo, load_hi, **kwargs)
    opt_by  = {r['ts_ms']: r for r in opt}
    pess_by = {r['ts_ms']: r for r in pess}

    for r in base:
        o = opt_by.get(r['ts_ms'])
        p = pess_by.get(r['ts_ms'])
        for f in ('soc', 'batt_w', 'grid_w'):
            ov = o.get(f) if o else None
            pv = p.get(f) if p else None
            mv = r.get(f)
            if ov is None or pv is None or mv is None:
                r[f + '_p10'] = r[f + '_p90'] = None
            else:
                # The envelope runs can take different decisions than the mean run
                # (one grid-charges, the other doesn't), so both can sit on the same
                # side of the mean — the band must still contain the plotted line.
                nd = 1 if f == 'soc' else 0
                r[f + '_p10'] = round(min(ov, pv, mv), nd)
                r[f + '_p90'] = round(max(ov, pv, mv), nd)
    return base


def _backfill_power_forecast(cap_val: float):
    """
    Seed the power_forecast table with historical predictions so the chart
    shows a continuous line from the start of today, not just from 'now'.

    Finds the earliest actual SoC reading from today in the polls table and runs the
    simulation forward from that anchor over the STORED forecast inputs (solar, prices,
    consumption — which retain past timestamps, unlike the future-only _last_* caches).
    Results OVERWRITE the past slots, so a corrected re-simulation flushes stale/buggy
    frozen predictions (e.g. an export line that chattered under an old decision rule)
    rather than INSERT-OR-IGNORE preserving them until they age out.
    """
    global _backfill_done
    _backfill_done = True

    if not _last_solar_forecast or not _last_consumption_forecast:
        return

    history = store.load_last_24h()
    if not history:
        return

    # Find the earliest SoC reading from the start of today (local time)
    today_start_ms = int(
        datetime.now(_TZ_LOCAL).replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000
    )
    anchor_soc: Optional[float] = None
    anchor_ts_ms: int = 0
    for ts, data in history:
        ts_ms = int(ts * 1000)
        soc = data.get('batt_soc')
        if soc is not None and (anchor_soc is None or ts_ms >= today_start_ms):
            anchor_soc = soc
            anchor_ts_ms = ts_ms
            if ts_ms >= today_start_ms:
                break  # found today's earliest — stop

    if anchor_soc is None:
        return

    now_ms = int(time.time() * 1000)
    end_ms = now_ms + 48 * 3_600_000

    # Source the forecast inputs from the DB tables (they keep past timestamps that the
    # future-only _last_* caches don't), so the reconstruction uses the solar and prices
    # actually in effect for each past slot. Smooth the stored raw consumption the same
    # way the served series is, and apply the current decision rules incl. the export
    # hysteresis, so the regenerated past matches the fixed live plan.
    solar_fc = store.load_solar_forecast(anchor_ts_ms, end_ms) or _last_solar_forecast
    # _merge_cons_bands smooths 'w' (as before) AND attaches the p10/p90 band, so the
    # backfilled past power plan carries a load-uncertainty envelope too, not just solar.
    load_fc  = _merge_cons_bands(
        store.load_consumption_forecast(anchor_ts_ms, end_ms) or _last_consumption_forecast,
        _cons_band_predict(),
    )
    prices   = store.load_prices(anchor_ts_ms, end_ms) if _auto_controller.enabled else None

    fc = _simulate_soc_with_bands(
        anchor_soc, cap_val, solar_fc, load_fc,
        prices=prices,
        start_ms=anchor_ts_ms,
    )
    if fc:
        store.save_power_forecast(fc, now_ms, overwrite_past=True)
        past_n = sum(1 for r in fc if r['ts_ms'] <= now_ms)
        log.info(
            'PowerForecast: backfilled %d past slots from SoC %.1f%% at %s',
            past_n, anchor_soc,
            datetime.fromtimestamp(anchor_ts_ms / 1000, tz=_TZ_LOCAL).strftime('%H:%M'),
        )


def _smooth_forecast_soc(records: list[dict]) -> list[dict]:
    """Apply a 5-point sliding median to the soc mean and its P10/P90 band edges so
    the confidence band tracks the same de-noised line the mean is drawn on."""
    HALF = 2
    result = [dict(r) for r in records]
    for key in ('soc', 'soc_p10', 'soc_p90'):
        idx  = [i for i, r in enumerate(result) if r.get(key) is not None]
        vals = [result[i][key] for i in idx]
        n    = len(vals)
        if n < 3:
            continue
        smoothed = [round(statistics.median(vals[max(0, k-HALF):min(n, k+HALF+1)]), 1)
                    for k in range(n)]
        for k, i in enumerate(idx):
            result[i][key] = smoothed[k]
    return result


def _push_power_forecast(fc: list[dict]):
    """Save simulation output to DB and push the full stored window to browsers."""
    global _last_power_forecast
    now_ms = int(time.time() * 1000)
    store.save_power_forecast(fc, now_ms)
    combined = store.load_power_forecast(now_ms - 86_400_000, now_ms + 48 * 3_600_000)
    _last_power_forecast = _smooth_forecast_soc(combined or fc)
    _push({'type': 'power_forecast', 'payload': _last_power_forecast})


def _ev_slot_threshold_w() -> float:
    """House-load slot average above which a 15-min slot is assumed to contain
    EV charging and is excluded from the consumption model. Read live from the
    env so a Settings save applies without restart."""
    try:
        return float(os.getenv('CONSUMPTION_EV_SLOT_W', '6000'))
    except (TypeError, ValueError):
        return 6000.0


# ── Worker callbacks (called from the Modbus daemon thread) ───────────────────

def _on_data(data: dict):
    global _last_data, _slot_samples, _slot_key, _last_batt_soc, _last_batt_soc_ts, _pv_yield_logged, _last_sim_soc
    ts = data.get('_timestamp', time.time())
    # Drop SoC glitches using the same rate-based filter as _clean_history_soc.
    soc = data.get('batt_soc')
    if soc is not None:
        if _last_batt_soc is not None:
            elapsed_s = max(ts - _last_batt_soc_ts, 5.0)
            if abs(soc - _last_batt_soc) > _soc_max_change(elapsed_s):
                log.warning('batt_soc outlier dropped: %.1f%% → %.1f%%', _last_batt_soc, soc)
                data = {**data, 'batt_soc': _last_batt_soc}
            else:
                _last_batt_soc = soc
                _last_batt_soc_ts = ts
        else:
            _last_batt_soc = soc
            _last_batt_soc_ts = ts
    # Strip private keys and non-JSON-serialisable values
    clean = {k: v for k, v in data.items()
             if not k.startswith('_') and isinstance(v, (int, float, str, bool, type(None)))}
    _last_data = clean
    _push({'type': 'data', 'payload': clean})
    store.save(ts, clean)

    # Log daily solar yield whenever the inverter counter changes value
    yield_val = clean.get('daily_yield')
    if yield_val is not None and yield_val != _pv_yield_logged:
        _pv_yield_logged = yield_val
        today_str = datetime.fromtimestamp(ts, tz=_TZ_LOCAL).strftime('%Y-%m-%d')
        store.upsert_daily_solar(today_str, yield_kwh=yield_val)

    # Accumulate house load for the current 15-min slot
    meter_w = clean.get('house_load')
    if meter_w is not None and _consumption_model is not None:
        grid_import_w = max(0.0, meter_w)
        key = int(ts / 900)
        if key != _slot_key:
            avg_w = slot_average(_slot_samples) if _slot_key >= 0 else None
            if avg_w is not None:
                slot_ts = _slot_key * 900.0
                threshold = _ev_slot_threshold_w()
                # EV-charging slots are excluded from the baseline HOUSE profile:
                # the SCharger (22 kW) meters as house load, and one session would
                # blow the slot's EWM (and every forecast/reserve computed from it)
                # for weeks. Until the charger is metered separately, any slot above
                # the threshold is treated as EV + house and skipped for the baseline.
                #
                # It's still fed to update_ev_addon() every slot (exceeding or not)
                # so the model separately learns the EXPECTED extra load this
                # time-of-week — e.g. "charges most weekday afternoons" — and
                # predict() adds that back onto the baseline. Without this, the
                # forecast fed to grid-charge/arbitrage-reserve planning represented
                # only "load with no EV ever", silently blind to a charging session
                # the planner could otherwise have pre-charged cheap energy for.
                if avg_w > threshold:
                    log.info('ConsumptionModel: slot %.0f W > %.0f W — assumed EV '
                             'charging, baseline not updated (addon still learns it)',
                             avg_w, threshold)
                else:
                    _consumption_model.update(slot_ts, avg_w)
                _consumption_model.update_ev_addon(slot_ts, avg_w, threshold)
                _save_model_and_regen()
            _slot_samples = [grid_import_w]
            _slot_key = key
        else:
            _slot_samples.append(grid_import_w)

    # ── One-shot battery-sign diagnostic ─────────────────────────────────────
    # Settles whether house_load's `− batt_power` term correctly counts an
    # overnight battery-supplied standby as load. When PV≈0 and the battery is
    # clearly moving power, log the raw terms a handful of times then go quiet.
    # If batt_power is NEGATIVE while discharging, the formula is right and the
    # overnight zeros are just stale seed (will heal). If POSITIVE, the sign is
    # flipped and house_load is wrongly clamped to 0. (Formula: modbus_client.py)
    if _disch_diag['n'] < 8:
        pv_w = clean.get('active_power')
        bp   = clean.get('batt_power')
        if pv_w is not None and bp is not None and pv_w < 50 and abs(bp) > 100:
            _disch_diag['n'] += 1
            log.info(
                'DISCHARGE-DIAG #%d: active_power=%s meter_active_power=%s '
                'batt_power=%s house_load=%s  [batt sign: %s]',
                _disch_diag['n'], pv_w, clean.get('meter_active_power'),
                bp, clean.get('house_load'),
                'NEGATIVE = discharge (formula correct)' if bp < 0
                else 'POSITIVE = discharge (sign flipped!)',
            )

    # Save and push power forecast whenever we have all prerequisites.
    # Re-simulate only when the anchor SoC shifts by ≥ 1 % to avoid pushing
    # a jittery prediction line on every 10-s poll.
    soc_val = clean.get('batt_soc')
    cap_val = (clean.get('batt_rated_capacity') or 0.0) * USABLE_CAP_FACTOR
    if (soc_val is not None and cap_val and cap_val > 0
            and _last_solar_forecast and _last_consumption_forecast):
        if not _backfill_done:
            _backfill_power_forecast(cap_val)
        if _last_sim_soc is None or abs(soc_val - _last_sim_soc) >= 1.0:
            _last_sim_soc = soc_val
            # Drive the simulation from the SAME consumption forecast shown as the
            # house-needs line (and consumed by the auto-controller and the backfill
            # path above) rather than a fresh predict(). A fresh predict() carries the
            # model's live global-bias term, which drifts above the persisted series
            # (measured ~+420 W) and inflated the plan's overnight discharge to ~2x the
            # real ~350 W load. In self-consumption at night grid_w=0, so batt discharge
            # equals the load fed in — using the served forecast makes predicted
            # discharge track predicted house needs. Overlay it onto a 48h predict() so
            # the tail beyond the persisted ~24h horizon still fills the plan window.
            load_48h = _consumption_model.predict(time.time(), n_slots=192)
            served = {r['ts_ms']: r for r in _last_consumption_forecast
                      if r.get('w') is not None}
            if served:
                load_48h = [{**r, 'w': served[r['ts_ms']]['w'],
                             'ev_w': served[r['ts_ms']].get('ev_w', r['ev_w'])}
                            if r['ts_ms'] in served else r
                            for r in load_48h]
            fc = _simulate_soc_with_bands(
                soc_val, cap_val, _last_solar_forecast, load_48h,
                prices=_last_prices if _auto_controller.enabled else None,
                gc_state=_auto_controller._grid_charging,
                neg_state=_auto_controller._export_curtailed,
            )
            if fc:
                _push_power_forecast(fc)


try:
    _CONS_SMOOTH_SIGMA = float(os.getenv('CONSUMPTION_SMOOTH_SIGMA_SLOTS', '3'))
except (TypeError, ValueError):
    _CONS_SMOOTH_SIGMA = 3.0


def _smooth_w_timeseries(records: list[dict], sigma: float) -> list[dict]:
    """Gaussian-smooth the 'w' of a consumption series along time (15-min slots).

    The consumption model's per-slot profile smoothing only reaches freshly predicted
    slots; rows already frozen in consumption_forecast (INSERT OR IGNORE) keep their
    original per-slot sampling noise — and the plan sim overlays exactly those frozen
    rows as its load input. Smoothing the SERVED series here de-noises the house-needs
    line, the SoC/grid/export plan, and the auto-controller's load input in one place,
    regardless of what the frozen rows hold. Linear (no week wrap); rows missing 'w'
    pass through and locally shorten the kernel.
    """
    if sigma <= 0 or len(records) < 3:
        return records
    recs   = sorted(records, key=lambda r: r['ts_ms'])
    ws     = [r.get('w') for r in recs]
    n      = len(ws)
    rad    = max(1, int(round(3 * sigma)))
    kernel = [math.exp(-0.5 * (k / sigma) ** 2) for k in range(-rad, rad + 1)]
    out    = []
    for i in range(n):
        if ws[i] is None:
            out.append(recs[i])
            continue
        num = den = 0.0
        for k in range(-rad, rad + 1):
            j = i + k
            if 0 <= j < n and ws[j] is not None:
                wk   = kernel[k + rad]
                num += wk * ws[j]
                den += wk
        out.append({**recs[i], 'w': round(num / den, 1) if den else ws[i]})
    return out


def _cons_band_predict() -> list[dict]:
    """One full week of predictions (672 × 15-min), used only as a band source.

    The consumption band is periodic over the hour-of-week and bias-independent, so a
    single week forward from now contains every (weekday, hour, quarter) key exactly
    once — enough to give ANY record a band, past or future, without predicting the
    past. Returns [] when no model is loaded."""
    if not _consumption_model:
        return []
    return _consumption_model.predict(time.time(), n_slots=7 * 96)


def _cons_band_index(band_src: list[dict]) -> dict:
    """Index a band-source predict by hour-of-week → (halfwidth_lo, halfwidth_hi, ev_w).

    Half-widths (mean−p10, p90−mean) are σ-based and bias-independent, so keying on the
    local (weekday, hour, quarter-hour) lets a one-week source band ANY timestamp.
    Half-widths are None where the model has too few observations for a band; ev_w
    (expected EV part) is always present."""
    idx: dict = {}
    for pr in band_src:
        p10, p90, w = pr.get('p10_w'), pr.get('p90_w'), pr.get('w')
        if w is None:
            continue
        dt  = datetime.fromtimestamp(pr['ts_ms'] / 1000, tz=_TZ_LOCAL)
        key = (dt.weekday(), dt.hour, dt.minute // 15)
        hw  = (w - p10, p90 - w) if p10 is not None and p90 is not None else (None, None)
        idx.setdefault(key, (*hw, pr.get('ev_w') or 0.0))
    return idx


def _merge_cons_bands(records: list[dict], band_src: list[dict]) -> list[dict]:
    """Attach a p10/p90 confidence band to each stored consumption record.

    The DB keeps only the mean 'w' (frozen at first write via INSERT OR IGNORE); the
    σ-based band comes from a fresh predict(). Because the fresh predict carries the
    model's *current* global bias while 'w' was frozen under an earlier bias,
    transplanting the raw p10/p90 leaves the band off-centre from the displayed line.
    Transplant only the HALF-WIDTHS (p90−mean, mean−p10 — σ-based and bias-independent)
    onto the displayed 'w' so the band brackets the dashed mean line.

    The band is looked up by HOUR-OF-WEEK (not exact ts) so PAST slots get a band too —
    a now-forward predict never matched a past timestamp, which is why the past portion
    of the consumption plot showed no band. `band_src` should span ≥ 1 week.

    The 'w' is first smoothed along time so the served line (and everything that
    consumes it) is de-noised even where the frozen rows still hold raw per-slot noise.
    """
    records  = _smooth_w_timeseries(records, _CONS_SMOOTH_SIGMA)
    band_idx = _cons_band_index(band_src)
    out = []
    for r in records:
        w   = r.get('w')
        dt  = (datetime.fromtimestamp(r['ts_ms'] / 1000, tz=_TZ_LOCAL)
               if r.get('ts_ms') is not None else None)
        hw  = band_idx.get((dt.weekday(), dt.hour, dt.minute // 15)) if dt else None
        # The DB keeps only 'w', so the EV share is transplanted from the current
        # model the same way the band is (see battery_load_w for why it matters).
        ev  = hw[2] if hw else 0.0
        if w is not None and hw is not None and hw[0] is not None:
            out.append({**r, 'ev_w': ev,
                        'p10_w': round(max(0.0, w - hw[0]), 1),
                        'p90_w': round(w + hw[1], 1)})
        else:
            out.append({**r, 'ev_w': ev, 'p10_w': None, 'p90_w': None})
    return out


def _controller_load_fc() -> list[dict]:
    """The served consumption forecast plus a fresh prediction out to 48 h. The served
    one ends ~24 h ahead but the optimiser plans 36 h: without the tail it reused the
    last known slot's load for all later hours (e.g. tomorrow's whole evening peak)."""
    last = max((r['ts_ms'] for r in _last_consumption_forecast), default=0)
    return _last_consumption_forecast + [
        r for r in _consumption_model.predict(time.time(), n_slots=192) if r['ts_ms'] > last]


def _save_model_and_regen():
    global _last_consumption_forecast
    try:
        _consumption_model.save(_MODEL_PATH)
    except Exception as exc:
        log.warning('ConsumptionModel: save failed — %s', exc)
    # Save next-24h predictions (INSERT OR IGNORE keeps the first prediction per slot,
    # so past predictions are preserved for comparison against actual measurements)
    future = _consumption_model.predict(time.time())
    store.save_consumption_forecast(future)
    # Push the combined window: past 24h of predictions + next 24h. Bands are
    # re-centred on the displayed mean by _merge_cons_bands (see its docstring).
    now_ms = int(time.time() * 1000)
    combined = store.load_consumption_forecast(now_ms - 86_400_000, now_ms + 86_400_000)
    _last_consumption_forecast = _merge_cons_bands(combined or future, _cons_band_predict())
    _auto_controller.set_consumption_forecast(_controller_load_fc())
    _push({'type': 'consumption_forecast', 'payload': _last_consumption_forecast})


def _on_connection(ok: bool, msg: str):
    global _connected, _connection_msg
    _connected = ok
    _connection_msg = msg
    _push({'type': 'connection', 'ok': ok, 'msg': msg})


def _on_write_result(ok: bool, msg: str):
    _push({'type': 'write_result', 'ok': ok, 'msg': msg})


def _on_error(msg: str):
    _push({'type': 'error', 'msg': msg})


def _on_prices(prices: list[dict]):
    global _last_prices
    _last_prices = prices
    store.save_prices(prices)
    _push({'type': 'prices', 'payload': prices})


def _on_price_status(msg: str, ok: bool):
    global _price_status, _price_status_ok
    _price_status = msg
    _price_status_ok = ok


def _curtailed_slot_ts(forecast_rows: list[dict], from_ms: int, to_ms: int) -> set[int]:
    """period_end_ms of 30-min forecast slots whose export price was negative.

    The auto-controller runs zero-export (mode 5) whenever export <
    NEGATIVE_EXPORT_DKK, clipping PV to house load + battery charge. The measured
    PV in those slots understates the sun, so they must not train the calibration.
    A slot's price is the hourly record covering its midpoint (period_end − 15 min);
    bisect makes it robust to any price resolution. Reach one hour before from_ms
    so the first slot still finds its covering price."""
    prices = store.load_prices(from_ms - 3_600_000, to_ms)
    if not prices:
        return set()
    prices.sort(key=lambda p: p['ts'])
    ptimes = [p['ts'] for p in prices]
    skip: set[int] = set()
    for r in forecast_rows:
        ts = r['ts_ms']
        i = bisect.bisect_right(ptimes, ts - 900_000) - 1   # price covering the slot midpoint
        if i >= 0 and prices[i]['export'] < NEGATIVE_EXPORT_DKK:
            skip.add(ts)
    return skip


def _learn_solar_calibration():
    """Update the per-hour Solcast correction factors from every 30-min slot that
    has passed since the last learning pass: stored forecast (solar_forecast
    table, already calibrated at fetch time) vs actual PV averaged from polls.
    Slots that fell in a negative-export (curtailment) window are skipped — the
    inverter clipped PV there, so their low 'actual' is not a forecast miss.
    Runs at startup and before each Solcast fetch is applied (3×/day)."""
    try:
        now_ms   = int(time.time() * 1000)
        # Never reach back before the cursor; on first run, learn from the last 7 days.
        from_ms  = max(_solar_cal.learned_until_ms, now_ms - 7 * 86_400_000)
        past_fc  = store.load_solar_forecast(from_ms, now_ms)
        if not past_fc:
            return
        actuals  = store.load_pv_avg_by_period_end(from_ms / 1000, now_ms / 1000)
        curtailed = _curtailed_slot_ts(past_fc, from_ms, now_ms)
        used     = _solar_cal.learn(past_fc, actuals, skip_ts=curtailed)
        if used:
            _solar_cal.save(_SOLAR_CAL_PATH)
            log.info('SolarCal: learned from %d slot(s), skipped %d curtailed — %s',
                     used, len(curtailed), _solar_cal.summary())
    except Exception as exc:
        log.warning('SolarCal: learning pass failed — %s', exc)


def _on_solar_forecast(records: list[dict]):
    global _last_solar_forecast
    # Learn from slots that have completed since the last fetch, THEN calibrate
    # the incoming raw Solcast records with the updated per-hour factors before
    # anything downstream (DB, controller, simulation, charts) sees them.
    _learn_solar_calibration()
    records = _solar_cal.apply(records)
    store.save_solar_forecast(records)
    # Push the full stored window (past 24 h preserved + new future data) so the
    # chart shows historical forecasts alongside actuals, not just the latest fetch.
    now_ms = int(time.time() * 1000)
    full = store.load_solar_forecast(now_ms - 86_400_000, now_ms + 2 * 86_400_000)
    _last_solar_forecast = full or records
    _auto_controller.set_solar_forecast(_last_solar_forecast)
    _push({'type': 'solar_forecast', 'payload': _last_solar_forecast})

    # Log today's full-day Solcast total to the daily_solar table
    now_local = datetime.now(_TZ_LOCAL)
    today_str = now_local.strftime('%Y-%m-%d')
    today_start_ms = int(now_local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)
    today_end_ms   = today_start_ms + 86_400_000
    fc_total = sum(
        s['pv_w'] * 0.5 / 1000
        for s in _last_solar_forecast
        if today_start_ms < s['ts_ms'] <= today_end_ms
        if s.get('pv_w') is not None
    )
    if fc_total > 0:
        store.upsert_daily_solar(today_str, forecast_kwh=round(fc_total, 2))


def _on_solcast_status(msg: str, ok: bool):
    global _solcast_status, _solcast_status_ok
    _solcast_status = msg
    _solcast_status_ok = ok


def _derive_ev_charging(data: dict) -> Optional[bool]:
    """Best-effort 'is the EV charger drawing power right now' cross-check from a
    FusionSolar cloud poll, fed to AutoController.set_ev_charger_status(). The API
    exposes no live power or session status (see ev_charger.py's module docstring),
    so this compares the cumulative 'Total Energy Charged' counter across
    consecutive polls: any increase is unambiguous proof current flowed during that
    window; no increase on a fresh poll is treated as 'not charging'. Returns None
    (unknown) until two readings exist to compare, or when the field is absent."""
    global _ev_charger_prev_energy
    energy = data.get('total_energy_charged')
    if not isinstance(energy, (int, float)):
        return None
    prev = _ev_charger_prev_energy
    _ev_charger_prev_energy = energy
    if prev is None:
        return None
    return energy > prev + 0.001  # epsilon against float noise


def _on_ev_charger_data(data: dict):
    global _last_ev_charger_data
    ts = data.get('_timestamp', time.time())
    _last_ev_charger_data = data
    store.save_ev_charger_poll(ts, data)
    _auto_controller.set_ev_charger_status(_derive_ev_charging(data))
    _push({'type': 'ev_charger_data', 'payload': data})


def _on_ev_charger_status(msg: str, ok: bool):
    global _ev_charger_status, _ev_charger_status_ok
    _ev_charger_status = msg
    _ev_charger_status_ok = ok
    _push({'type': 'ev_charger_status', 'msg': msg, 'ok': ok})


def _on_auto_command(mode: str, detail: str, changed: bool = True):
    ts = time.time()
    payload = {
        'type': 'auto_mode',
        'enabled': _auto_controller.enabled,
        'last_action': detail,
        'last_action_ts': ts,
        'last_mode': mode,
        'ev_locked': _auto_controller.ev_locked,
        'ev_lock_reason': _auto_controller.ev_lock_reason,
    }
    # Only persist / chart a genuine mode TRANSITION (see AutoController._record's
    # comment) — the live dashboard numbers in 'last_action' still refresh every
    # tick via the push below regardless of `changed`.
    if changed:
        store.save_auto_command(ts, mode, detail)
        payload['cmd'] = {'ts': ts, 'mode': mode, 'detail': detail}
    _push(payload)


def _on_auto_plan(rows: list[dict]):
    """Persist each optimiser re-plan (see store.save_auto_plan) and tell open
    dashboards, so the auto-mode plan view refreshes."""
    store.save_auto_plan(rows, time.time())
    _push({'type': 'auto_plan'})


# ── App lifecycle ─────────────────────────────────────────────────────────────

def _start_worker(host: str, port: int, slave_id: int, poll_interval: float):
    global _worker
    if _worker and _worker.is_alive():
        _worker.stop()
        _worker.join(timeout=3)
    _worker = ModbusWorker(
        host=host,
        port=port,
        slave_id=slave_id,
        poll_interval=poll_interval,
        on_data=_on_data,
        on_connection=_on_connection,
        on_write_result=_on_write_result,
        on_error=_on_error,
    )
    _worker.start()


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _loop, _msg_queue
    _loop = asyncio.get_running_loop()
    _msg_queue = asyncio.Queue()
    asyncio.create_task(_broadcaster())

    handler = _WebLogHandler()
    handler.setLevel(logging.DEBUG)
    for name in ('lyset',):
        logger = logging.getLogger(name)
        logger.setLevel(logging.DEBUG)
        logger.addHandler(handler)
    # pymodbus is noisy; attach the handler but default to WARNING
    _pm_logger = logging.getLogger('pymodbus')
    _pm_logger.setLevel(logging.WARNING)
    _pm_logger.addHandler(handler)

    store.init()
    purged = store.purge_power_outliers()
    if purged:
        log.warning('Startup: purged %d poll row(s) with outlier power values', purged)
    cleaned = store.clean_soc_history()
    if cleaned:
        log.warning('Startup: cleaned %d poll row(s) with SoC outlier values', cleaned)
    # Drop legacy anchor rows BEFORE clean_forecast_soc so its median isn't skewed by
    # the real-SoC anchors interleaved with the predicted 15-min slots.
    anchors = store.delete_power_forecast_anchors()
    if anchors:
        log.warning('Startup: removed %d legacy power-forecast anchor row(s) '
                    '(saw-toothed the predicted SoC line)', anchors)
    cleaned_fc = store.clean_forecast_soc()
    if cleaned_fc:
        log.warning('Startup: cleaned %d forecast row(s) with SoC outlier values', cleaned_fc)

    # Auto-connect inverter worker
    defaults = ConnectRequest()
    _start_worker(defaults.host, defaults.port, defaults.slave_id, defaults.poll_interval)

    # Start electricity price worker if API key is configured
    global _price_worker
    _price_worker = prices_from_env(on_prices=_on_prices, on_status=_on_price_status)
    if _price_worker:
        _price_worker.start()

    # Load solar-forecast calibration and catch up on slots that completed while
    # the server was down — must precede the Solcast worker, whose first fetch
    # applies these factors.
    global _solar_cal
    if _SOLAR_CAL_PATH.exists():
        try:
            _solar_cal = SolarCalibration.load(_SOLAR_CAL_PATH)
            log.info('SolarCal: loaded — %s', _solar_cal.summary())
        except Exception as exc:
            log.warning('SolarCal: load failed (%s) — starting uncalibrated', exc)
    _learn_solar_calibration()

    # Start Solcast solar forecast worker if API key is configured
    global _solcast_worker, _last_solar_forecast
    _solcast_worker = solcast_from_env(on_forecast=_on_solar_forecast, on_status=_on_solcast_status)
    if _solcast_worker:
        _solcast_worker.start()

    # Start the EV charger cloud poller if FusionSolar credentials are configured
    global _ev_charger_worker
    _ev_charger_worker = ev_charger_from_env(on_data=_on_ev_charger_data, on_status=_on_ev_charger_status)
    if _ev_charger_worker:
        _ev_charger_worker.start()

    # Start the NAS backup worker if NAS credentials are configured
    global _nas_backup_worker
    _nas_backup_worker = nas_backup_from_env()
    if _nas_backup_worker:
        _nas_backup_worker.start()

    # Restore the last EV charger poll from DB so the tab has something immediately
    global _last_ev_charger_data
    ev_recent = store.load_ev_charger_history(time.time() - 86_400, time.time())
    if ev_recent:
        r = ev_recent[-1]
        _last_ev_charger_data = {
            'status': r['status'], 'total_energy_charged': r['total_energy_kwh'],
            'model': r['model'], 'rated_power': r['rated_power_kw'],
            'software_version': r['sw_version'], '_timestamp': r['ts'],
        }

    # Restore last solar forecast from DB so it's available immediately after restart
    now_ms = int(time.time() * 1000)
    cached_fc = store.load_solar_forecast(now_ms - 86_400_000, now_ms + 2 * 86_400_000)
    if cached_fc:
        _last_solar_forecast = cached_fc
        _auto_controller.set_solar_forecast(_last_solar_forecast)
        log.info('Solcast: restored %d cached forecast periods from DB', len(cached_fc))
        # Persist today's Solcast total so /api/daily-solar has it before the next fetch
        now_local   = datetime.now(_TZ_LOCAL)
        day_start   = int(now_local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)
        day_end     = day_start + 86_400_000
        fc_total    = sum(
            s['pv_w'] * 0.5 / 1000
            for s in cached_fc
            if day_start < s['ts_ms'] <= day_end and s.get('pv_w') is not None
        )
        if fc_total > 0:
            store.upsert_daily_solar(now_local.strftime('%Y-%m-%d'), forecast_kwh=round(fc_total, 2))

    # Load or create consumption model
    global _consumption_model, _last_consumption_forecast
    if _MODEL_PATH.exists():
        try:
            _consumption_model = ConsumptionModel.load(_MODEL_PATH)
            log.info('ConsumptionModel: loaded from %s (%d/%d slots filled)',
                     _MODEL_PATH.name, _consumption_model.coverage, 96)
        except Exception as exc:
            log.warning('ConsumptionModel: load failed (%s) — starting fresh', exc)
            _consumption_model = ConsumptionModel()
    else:
        _consumption_model = ConsumptionModel()
        excel_path = os.getenv('CONSUMPTION_HISTORY_PATH', '').strip()
        if excel_path:
            try:
                n = _consumption_model.seed_from_excel(excel_path)
                if n:
                    _consumption_model.save(_MODEL_PATH)
                    log.info('ConsumptionModel: seeded from Excel, saved to %s', _MODEL_PATH.name)
            except Exception as exc:
                log.error('ConsumptionModel: Excel seed failed — %s', exc)
        else:
            log.info('ConsumptionModel: no model file and no CONSUMPTION_HISTORY_PATH set — '
                     'learning from scratch (set CONSUMPTION_HISTORY_PATH to seed from Excel)')

    # Re-seed model from actual house_load history in DB.
    # This corrects any D06 (net grid import) Excel seed — house_load is gross
    # consumption and differs from D06 whenever solar is producing.
    poll_records = store.load_house_load_history()
    if poll_records:
        n_updated = _consumption_model.seed_from_polls(
            poll_records, ev_threshold_w=_ev_slot_threshold_w())
        try:
            _consumption_model.save(_MODEL_PATH)
        except Exception as exc:
            log.warning('ConsumptionModel: save after DB seed failed — %s', exc)
        ev_slots = int((_consumption_model.ev_counts > 0).sum())
        log.info('ConsumptionModel: re-seeded from %d poll records, %d baseline slots '
                 'updated, %d EV-addon slots seeded, coverage %d/96',
                 len(poll_records), n_updated, ev_slots, _consumption_model.coverage)

    if _consumption_model and _consumption_model.coverage > 0:
        future = _consumption_model.predict(time.time())
        store.save_consumption_forecast(future)
        now_ms = int(time.time() * 1000)
        stored = store.load_consumption_forecast(now_ms - 86_400_000, now_ms + 86_400_000)
        # Bands re-centred on the displayed mean by _merge_cons_bands (DB only keeps 'w')
        _last_consumption_forecast = _merge_cons_bands(stored or future, _cons_band_predict())
        _auto_controller.set_consumption_forecast(_controller_load_fc())

    # Restore stored power forecast from DB
    global _last_power_forecast
    now_ms = int(time.time() * 1000)
    _last_power_forecast = _smooth_forecast_soc(
        store.load_power_forecast(now_ms - 86_400_000, now_ms + 48 * 3_600_000)
    )
    if _last_power_forecast:
        log.info('PowerForecast: restored %d stored periods from DB', len(_last_power_forecast))

    # Start auto controller — ON by default on (re)start. Override with env
    # AUTO_CONTROLLER_AUTOSTART=0. The run loop only acts once the worker is
    # connected and prices/data are available, and _applied is empty so the
    # first decision re-asserts every register.
    _auto_controller.set_command_callback(_on_auto_command)
    _auto_controller.set_plan_callback(_on_auto_plan)
    autostart = os.getenv('AUTO_CONTROLLER_AUTOSTART', '1').strip().lower() \
        not in ('0', 'false', 'no', 'off')
    _auto_controller.enabled = autostart
    asyncio.create_task(_auto_controller.run(
        lambda: _worker, lambda: _last_prices, lambda: _last_data,
    ))
    log.info('AutoCtrl: task started (autostart=%s)', autostart)

    yield

    if _worker and _worker.is_alive():
        _worker.stop()
        _worker.join(timeout=3)
    if _price_worker and _price_worker.is_alive():
        _price_worker.stop()
        _price_worker.join(timeout=5)
    if _solcast_worker and _solcast_worker.is_alive():
        _solcast_worker.stop()
        _solcast_worker.join(timeout=5)


def _env_int(name: str, default: int) -> int:
    try:
        return int(float(os.getenv(name, '').strip()))
    except (ValueError, TypeError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, '').strip())
    except (ValueError, TypeError):
        return default


class ConnectRequest(BaseModel):
    # Defaults are read from the environment (populated from .env) at request
    # time, so the Settings dialog's saved values become the connection defaults.
    host: str = Field(default_factory=lambda: os.getenv('INVERTER_HOST', '192.168.1.185').strip()
                      or '192.168.1.185')
    port: int = Field(default_factory=lambda: _env_int('INVERTER_PORT', 502))
    slave_id: int = Field(default_factory=lambda: _env_int('INVERTER_SLAVE_ID', 1))
    poll_interval: float = Field(default_factory=lambda: _env_float('INVERTER_POLL_INTERVAL', 30.0))


app = FastAPI(title='Lyset — SUN2000 Monitor', lifespan=lifespan)


# ── Static page ───────────────────────────────────────────────────────────────

@app.get('/', response_class=HTMLResponse)
async def index():
    return (STATIC_DIR / 'index.html').read_text(encoding='utf-8')


# ── REST: connection ──────────────────────────────────────────────────────────


@app.post('/api/connect')
async def api_connect(body: ConnectRequest):
    _start_worker(body.host, body.port, body.slave_id, body.poll_interval)
    return {'ok': True}


@app.post('/api/disconnect')
async def api_disconnect():
    global _worker
    if _worker and _worker.is_alive():
        _worker.stop()
        _worker.join(timeout=3)
        _worker = None
    _on_connection(False, 'Disconnected')
    return {'ok': True}


# ── REST: settings ────────────────────────────────────────────────────────────

def _restart_price_worker():
    global _price_worker
    if _price_worker and _price_worker.is_alive():
        _price_worker.stop()
        _price_worker.join(timeout=5)
    _price_worker = prices_from_env(on_prices=_on_prices, on_status=_on_price_status)
    if _price_worker:
        _price_worker.start()
    return _price_worker is not None


def _restart_ev_charger_worker():
    global _ev_charger_worker
    if _ev_charger_worker and _ev_charger_worker.is_alive():
        _ev_charger_worker.stop()
        _ev_charger_worker.join(timeout=5)
    _ev_charger_worker = ev_charger_from_env(on_data=_on_ev_charger_data, on_status=_on_ev_charger_status)
    if _ev_charger_worker:
        _ev_charger_worker.start()
    return _ev_charger_worker is not None


def _restart_solcast_worker():
    global _solcast_worker
    if _solcast_worker and _solcast_worker.is_alive():
        _solcast_worker.stop()
        _solcast_worker.join(timeout=5)
    _solcast_worker = solcast_from_env(on_forecast=_on_solar_forecast, on_status=_on_solcast_status)
    if _solcast_worker:
        _solcast_worker.start()
    return _solcast_worker is not None


def _restart_nas_backup_worker():
    global _nas_backup_worker
    if _nas_backup_worker and _nas_backup_worker.is_alive():
        _nas_backup_worker.stop()
        _nas_backup_worker.join(timeout=5)
    _nas_backup_worker = nas_backup_from_env()
    if _nas_backup_worker:
        _nas_backup_worker.start()
    return _nas_backup_worker is not None


class SettingsRequest(BaseModel):
    values: dict[str, str]


@app.get('/api/settings')
async def api_settings_get():
    return {'groups': config.schema_with_values()}


@app.post('/api/settings')
async def api_settings_post(body: SettingsRequest):
    written = await asyncio.get_running_loop().run_in_executor(
        None, config.write_settings, body.values)
    # Refresh process env from the freshly-written .env so the workers pick up
    # the new values when we rebuild them.
    load_dotenv(dotenv_path=config.ENV_PATH, override=True)

    written_set = set(written)
    restarted: list[str] = []

    if written_set & {'INVERTER_HOST', 'INVERTER_PORT', 'INVERTER_SLAVE_ID', 'INVERTER_POLL_INTERVAL'}:
        defaults = ConnectRequest()
        _start_worker(defaults.host, defaults.port, defaults.slave_id, defaults.poll_interval)
        restarted.append('inverter')

    if written_set & {'STROMLIGNING_API_KEY', 'STROMLIGNING_POSTAL_CODE',
                      'STROMLIGNING_SUPPLIER_ID', 'PRICE_EXPORT_FEE', 'PRICE_POLL_INTERVAL',
                      'PRICE_TILLAEG_ORE', 'PRICE_TRANSPORT_ORE', 'PRICE_ELAFGIFT_ORE',
                      'PRICE_VAT_PCT'}:
        _restart_price_worker()
        restarted.append('prices')

    if written_set & {'SOLCAST_API_KEY', 'SOLCAST_RESOURCE_ID',
                      'SOLCAST_FETCH_HOURS', 'SOLCAST_POLL_INTERVAL'}:
        _restart_solcast_worker()
        restarted.append('solar')

    if written_set & {'FUSIONSOLAR_USERNAME', 'FUSIONSOLAR_PASSWORD',
                      'FUSIONSOLAR_SUBDOMAIN', 'FUSIONSOLAR_EV_POLL_INTERVAL'}:
        _restart_ev_charger_worker()
        restarted.append('ev_charger')

    if written_set & {'NAS_HOST', 'NAS_SHARE', 'NAS_USERNAME', 'NAS_PASSWORD',
                      'NAS_REMOTE_DIR', 'NAS_BACKUP_INTERVAL_S', 'NAS_RETENTION_DAYS'}:
        _restart_nas_backup_worker()
        restarted.append('nas_backup')

    # CONSUMPTION_HISTORY_PATH / AUTO_CONTROLLER_AUTOSTART only take effect at
    # startup; flag them so the UI can tell the user a restart is needed.
    restart_pending = bool(written_set & {'CONSUMPTION_HISTORY_PATH', 'AUTO_CONTROLLER_AUTOSTART'})

    log.info('Settings saved: %d key(s); restarted %s%s',
             len(written), restarted or 'none',
             ' (restart pending for startup-only keys)' if restart_pending else '')
    return {'ok': True, 'written': written, 'restarted': restarted,
            'restart_pending': restart_pending}


# ── REST: register read/write ─────────────────────────────────────────────────

class WriteRequest(BaseModel):
    type: str    # 'u16' | 'u32' | 'i32'
    address: int
    value: int
    description: str = ''


@app.post('/api/write')
async def api_write(body: WriteRequest):
    if not _worker or not _worker.is_alive():
        raise HTTPException(status_code=400, detail='Not connected')
    if body.type == 'u16':
        _worker.write_u16(body.address, body.value, body.description)
    elif body.type == 'u32':
        _worker.write_u32(body.address, body.value, body.description)
    elif body.type == 'i32':
        _worker.write_i32(body.address, body.value, body.description)
    else:
        raise HTTPException(status_code=400, detail=f'Unknown register type: {body.type}')
    return {'ok': True, 'queued': True}


@app.get('/api/read')
async def api_read(address: int, type: str = 'u16'):
    if not _worker or not _worker.is_alive():
        raise HTTPException(status_code=400, detail='Not connected')
    loop = asyncio.get_running_loop()
    if type == 'u16':
        val = await loop.run_in_executor(None, _worker.read_u16_now, address)
    elif type == 'u32':
        val = await loop.run_in_executor(None, _worker.read_u32_now, address)
    else:
        raise HTTPException(status_code=400, detail=f'Unknown type: {type}')
    if val is None:
        raise HTTPException(status_code=500, detail='Read failed or register not supported')
    return {'value': val}




@app.get('/api/consumption-forecast')
async def api_consumption_forecast(full: int = 0):
    now_ms = int(time.time() * 1000)
    from_ms = 0 if full else now_ms - 86_400_000
    to_ms   = now_ms + 7 * 86_400_000 if full else now_ms + 86_400_000
    loop   = asyncio.get_running_loop()
    data   = await loop.run_in_executor(None, store.load_consumption_forecast, from_ms, to_ms)
    # DB rows carry only the mean 'w'; attach the (re-centred) p10/p90 band from a
    # fresh predict so the expanded modal chart shows confidence bands too.
    if data and _consumption_model:
        data = _merge_cons_bands(data, _cons_band_predict())
    return {
        'forecast': data if data else _last_consumption_forecast,
        'coverage': _consumption_model.coverage if _consumption_model else 0,
    }


class ExcelImportRequest(BaseModel):
    path: str


@app.post('/api/consumption/import-excel')
async def api_consumption_import_excel(body: ExcelImportRequest):
    if not _consumption_model:
        raise HTTPException(status_code=503, detail='Consumption model not initialised')
    loop = asyncio.get_running_loop()
    def _do_import():
        n = _consumption_model.seed_from_excel(body.path)
        if n:
            _consumption_model.save(_MODEL_PATH)
            _save_model_and_regen()
        return n
    n = await loop.run_in_executor(None, _do_import)
    return {'ok': True, 'rows_imported': n, 'coverage': _consumption_model.coverage}


@app.get('/api/solar-forecast')
async def api_solar_forecast(full: int = 0):
    now_ms = int(time.time() * 1000)
    from_ms = 0 if full else now_ms - 86_400_000
    to_ms   = now_ms + 7 * 86_400_000 if full else now_ms + 2 * 86_400_000
    loop   = asyncio.get_running_loop()
    data   = await loop.run_in_executor(None, store.load_solar_forecast, from_ms, to_ms)
    return {'forecast': data if data else _last_solar_forecast, 'status': _solcast_status}


@app.post('/api/solar-forecast/refresh')
async def api_solar_forecast_refresh():
    if not _solcast_worker or not _solcast_worker.is_alive():
        raise HTTPException(status_code=503, detail='Solcast worker not running')
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, _solcast_worker._fetch_once)
    return {'ok': True}


@app.get('/api/daily-solar')
async def api_daily_solar():
    loop = asyncio.get_running_loop()
    data = await loop.run_in_executor(None, store.load_daily_solar, 30)

    # If today's DB row is missing a forecast (e.g. server restarted before next Solcast
    # fetch), compute it on-the-fly from the in-memory forecast cache.
    if _last_solar_forecast:
        today_local = datetime.now(_TZ_LOCAL)
        today_str   = today_local.strftime('%Y-%m-%d')
        day_start   = int(today_local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)
        day_end     = day_start + 86_400_000
        fc_live = round(sum(
            s['pv_w'] * 0.5 / 1000
            for s in _last_solar_forecast
            if day_start < s['ts_ms'] <= day_end and s.get('pv_w') is not None
        ), 2) or None
        if fc_live is not None:
            for d in data:
                if d['date'] == today_str:
                    if d['forecast_kwh'] is None:
                        d['forecast_kwh'] = fc_live
                    break

    return {'days': data}


@app.get('/api/power-forecast')
async def api_power_forecast(full: int = 0):
    """Return stored power forecast: past 24 h (predictions vs actuals) + next 48 h.

    full=1 returns the entire retained history so the chart modal can show the
    prediction line over the whole scrolled-back range, not just ±48 h.
    """
    now_ms = int(time.time() * 1000)
    from_ms = 0 if full else now_ms - 86_400_000
    to_ms   = now_ms + 7 * 86_400_000 if full else now_ms + 48 * 3_600_000
    loop = asyncio.get_running_loop()
    data = await loop.run_in_executor(None, store.load_power_forecast, from_ms, to_ms)
    return {'forecast': data or _last_power_forecast}


def _forecast_accuracy(days: int) -> dict:
    """MAE/bias of the solar and consumption forecasts vs measured history over
    the last `days` days, plus the current adaptive-correction state. Bias is
    forecast − actual (positive = over-forecast). Blocking; run in executor."""
    now_ms  = int(time.time() * 1000)
    from_ms = now_ms - days * 86_400_000

    # Solar: stored 30-min forecast vs actual PV (only slots where either side
    # is meaningfully non-zero, so the night doesn't dilute the daytime error).
    fc_rows = store.load_solar_forecast(from_ms, now_ms)
    actuals = store.load_pv_avg_by_period_end(from_ms / 1000, now_ms / 1000)
    solar_pairs = [
        (r['pv_w'], actuals[r['ts_ms']])
        for r in fc_rows
        if r.get('pv_w') is not None and r['ts_ms'] in actuals
        and (r['pv_w'] >= 50 or actuals[r['ts_ms']] >= 50)
    ]
    solar = None
    if solar_pairs:
        fc_sum  = sum(f for f, a in solar_pairs)
        act_sum = sum(a for f, a in solar_pairs)
        solar = {
            'slots':      len(solar_pairs),
            'mae_w':      round(sum(abs(f - a) for f, a in solar_pairs) / len(solar_pairs)),
            'bias_w':     round((fc_sum - act_sum) / len(solar_pairs)),
            'actual_vs_forecast': round(act_sum / fc_sum, 3) if fc_sum > 0 else None,
        }

    # Consumption: stored 15-min forecast (first prediction per slot) vs actual
    # house_load slot averages.
    cons_fc  = store.load_consumption_forecast(from_ms, now_ms)
    load_act = store.load_power_avg_buckets(from_ms / 1000, now_ms / 1000)
    cons_pairs = [
        (r['w'], load_act[r['ts_ms']][0])
        for r in cons_fc
        if r.get('w') is not None and r['ts_ms'] in load_act
        and load_act[r['ts_ms']][0] is not None
    ]
    consumption = None
    if cons_pairs:
        consumption = {
            'slots':        len(cons_pairs),
            'mae_w':        round(sum(abs(f - a) for f, a in cons_pairs) / len(cons_pairs)),
            'bias_w':       round(sum(f - a for f, a in cons_pairs) / len(cons_pairs)),
            'actual_mean_w': round(sum(a for _, a in cons_pairs) / len(cons_pairs)),
        }

    return {
        'days':        days,
        'solar':       solar,
        'consumption': consumption,
        'calibration': {
            'solar':            _solar_cal.state(),
        },
    }


@app.get('/api/forecast/accuracy')
async def api_forecast_accuracy(days: int = 7):
    """How well the solar and consumption forecasts have matched reality lately,
    and what the adaptive corrections currently are. days is clamped to 1–60."""
    days = max(1, min(60, days))
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _forecast_accuracy, days)


class AutoModeRequest(BaseModel):
    enabled: bool


@app.get('/api/automode')
async def api_automode_get():
    loop = asyncio.get_running_loop()
    cmds = await loop.run_in_executor(None, store.load_auto_commands, time.time() - 86_400)
    return {
        'enabled':        _auto_controller.enabled,
        'last_action':    _auto_controller.last_action,
        'last_action_ts': _auto_controller.last_action_ts,
        'last_mode':      _auto_controller.last_mode,
        'ev_locked':      _auto_controller.ev_locked,
        'ev_lock_reason': _auto_controller.ev_lock_reason,
        'commands':       cmds,
    }


def _auto_plan_view(hours: float | None) -> dict:
    """Plan vs. actual for the auto-mode view, over [now − hours, now + hours] but never
    past the end of the plan (last confirmed price); hours=None = 6 h back + whole plan:
    the optimiser's stored plan (past slots = the last plan made before they ran),
    the controller's actual mode changes, measured battery SoC/power and import
    prices. Blocking; run in executor."""
    now_ms  = int(time.time() * 1000)
    from_ms = now_ms - int((hours or 6) * 3_600_000)
    ahead   = store.load_prices(now_ms - 3_600_000, now_ms + 48 * 3_600_000)
    plan_to = max(plan_end_ms(ahead, now_ms), now_ms)
    to_ms   = min(plan_to, now_ms + int(hours * 3_600_000)) if hours else plan_to
    # Commands from a day earlier, so the mode already active at from_ms is known.
    cmds = store.load_auto_commands(from_ms / 1000 - 86_400)
    first = next((i for i, c in enumerate(cmds) if c['ts'] * 1000 >= from_ms), len(cmds))
    cmds = cmds[max(0, first - 1):]
    prices = [{'ts': p['ts'], 'import': p['import']}
              for p in store.load_prices(from_ms - 3_600_000, to_ms - 1)]
    return {
        'now_ms':            now_ms,
        'from_ms':           from_ms,
        'to_ms':             to_ms,
        'plan_to_ms':        plan_to,
        'optimizer_enabled': optimizer_enabled(),
        'auto_enabled':      _auto_controller.enabled,
        'plan':              store.load_auto_plan(from_ms - 900_000, to_ms),
        'commands':          cmds,
        'battery':           store.load_battery_avg_buckets(from_ms / 1000, now_ms / 1000),
        'prices':            prices,
    }


@app.get('/api/automode/plan')
async def api_automode_plan(hours: float = 0):
    """Plan vs. actual for the auto-mode view; hours (each side of now) is clamped 1–48,
    0 = the whole plan. The future side ends where confirmed prices end."""
    hours = max(1.0, min(48.0, hours)) if hours > 0 else None
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _auto_plan_view, hours)


@app.post('/api/automode')
async def api_automode_set(body: AutoModeRequest):
    if body.enabled:
        _auto_controller.enable(_worker, _last_prices, _last_data)
    else:
        _auto_controller.disable(_worker)
    _push({
        'type':           'auto_mode',
        'enabled':        _auto_controller.enabled,
        'last_action':    _auto_controller.last_action,
        'last_action_ts': _auto_controller.last_action_ts,
        'last_mode':      _auto_controller.last_mode,
        'ev_locked':      _auto_controller.ev_locked,
        'ev_lock_reason': _auto_controller.ev_lock_reason,
    })
    return {'ok': True, 'enabled': _auto_controller.enabled}


def _connection_segments(from_ts: float, to_ts: float) -> dict:
    """Connected / not-connected periods over [from_ts, to_ts], derived from the stored
    polls: every saved poll means the inverter answered, and a gap longer than a few
    poll cycles means it didn't. Uses poll history rather than live events so the bar
    covers the past too. 'unknown' = before the oldest stored poll."""
    interval = _worker.poll_interval if _worker else _env_float('INVERTER_POLL_INTERVAL', 30.0)
    max_gap  = max(180.0, 4 * interval)
    now      = time.time()
    end      = min(to_ts, now)
    span     = store.poll_ts_range()
    if not span or end <= from_ts:
        return {'segments': [], 'oldest_ts': None, 'max_gap_s': max_gap}
    oldest = span[0]
    ts = store.load_poll_timestamps(from_ts - max_gap, end)

    segs: list[list] = []
    def add(a: float, b: float, state: str):
        a, b = max(a, from_ts), min(b, end)
        if b <= a:
            return
        if segs and segs[-1][2] == state:
            segs[-1][1] = b
        else:
            segs.append([a, b, state])

    cursor = from_ts
    if oldest > from_ts:
        add(from_ts, oldest, 'unknown')
        cursor = oldest
    prev = None
    for t in ts:
        if prev is None:
            if t - cursor > max_gap:
                add(cursor, t, 'down')
        elif t - prev > max_gap:
            add(cursor, prev, 'up')
            add(prev, t, 'down')
        else:
            prev = t
            continue
        cursor = t
        prev = t
    if prev is None:
        add(cursor, end, 'down')
    else:
        add(cursor, prev, 'up')
        if end - prev > max_gap:
            add(prev, end, 'down')
        else:
            add(prev, end, 'up')
    return {'segments': [{'from': a, 'to': b, 'state': s} for a, b, s in segs],
            'oldest_ts': oldest, 'max_gap_s': max_gap}


@app.get('/api/connection/history')
async def api_connection_history(from_ts: float, to_ts: float):
    to_ts = min(to_ts, from_ts + 7 * 86400)   # bound the scan
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _connection_segments, from_ts, to_ts)


@app.get('/api/history/series')
async def api_history_series(key: str, from_ms: int | None = None):
    """Full retained history for one numeric metric, downsampled for the browser.

    Powers the 'scroll all history' view in the per-metric chart modal — the
    WebSocket only pushes the last 24 h, so this on-demand call backfills the rest.
    """
    from_ts = (from_ms / 1000) if from_ms is not None else 0.0
    loop = asyncio.get_running_loop()
    points = await loop.run_in_executor(None, store.load_series, key, from_ts)
    return {'key': key, 'points': points}


@app.get('/api/download/db')
async def api_download_db():
    """Download a consistent snapshot of the full history DB (polls, prices,
    solar/consumption/power forecasts, daily_solar, auto_commands). The snapshot
    is taken via SQLite's online backup so it's safe while polling continues.
    Open it with any SQLite tool — handy for offline sanity checks."""
    ts  = datetime.now(_TZ_LOCAL).strftime('%Y%m%d-%H%M%S')
    tmp = Path(tempfile.gettempdir()) / f'lyset_history_{ts}.db'
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, store.backup_to, str(tmp))
    return FileResponse(
        str(tmp), media_type='application/octet-stream',
        filename=f'lyset_history_{ts}.db',
    )


# ── EV charger cloud polling (EVChargerWorker) ────────────────────────────────

@app.get('/api/ev/charger/state')
async def api_ev_charger_state():
    """Latest EV charger snapshot plus today's charged energy (derived from
    the day's min/max of the lifetime energy counter — the API doesn't serve
    a daily figure directly). None until the worker's first successful poll."""
    loop = asyncio.get_running_loop()
    now = time.time()
    day_start = datetime.now(_TZ_LOCAL).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    today = await loop.run_in_executor(None, store.load_ev_charger_history, day_start, now)
    kwh_vals = [r['total_energy_kwh'] for r in today if r['total_energy_kwh'] is not None]
    energy_today_kwh = round(max(kwh_vals) - min(kwh_vals), 3) if len(kwh_vals) >= 2 else None
    return {
        'configured': _ev_charger_worker is not None,
        'status_msg': _ev_charger_status,
        'status_ok':  _ev_charger_status_ok,
        'current':    _last_ev_charger_data or None,
        'energy_today_kwh': energy_today_kwh,
    }


@app.get('/api/ev/charger/history')
async def api_ev_charger_history(hours: int = 48):
    """Raw poll history (lifetime-counter samples). hours is clamped to 1-720 (30 d)."""
    hours = max(1, min(720, hours))
    now = time.time()
    loop = asyncio.get_running_loop()
    data = await loop.run_in_executor(None, store.load_ev_charger_history, now - hours * 3600, now)
    return {'history': data}


@app.get('/api/ev/charger/daily')
async def api_ev_charger_daily(days: int = 30):
    """kWh charged per local day (delta of the lifetime counter's last reading
    per day) for the EV Charger tab's bar chart. days clamped to 1-365."""
    days = max(1, min(365, days))
    loop = asyncio.get_running_loop()
    data = await loop.run_in_executor(None, store.load_ev_daily_energy, days)
    return {'daily': data}


@app.get('/api/ev/charger/power')
async def api_ev_charger_power(hours: int = 24, full: bool = False):
    """EV charging power (kW) over time, derived from the lifetime energy
    counter's rise between polls (the cloud gives no live power). Average per
    poll interval, anchored at interval end. hours clamped to 1-720 (30 d)
    unless full=1, which ignores hours and returns everything retained —
    powers the EV Power chart's background full-history backfill, same
    pattern as /api/history/series for the Modbus-polled metrics."""
    now = time.time()
    from_ts = 0.0 if full else now - max(1, min(720, hours)) * 3600
    loop = asyncio.get_running_loop()
    data = await loop.run_in_executor(None, store.load_ev_charge_power, from_ts, now)
    return {'power': data}


@app.get('/api/ev/charger/summary')
async def api_ev_charger_summary():
    """kWh charged today / this week / this month / this year + the lifetime
    counter, for the Dashboard's EV cards. Calendar periods, local time."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, store.load_ev_energy_summary)


@app.get('/api/prices')
async def api_prices(history_days: float = 1.0):
    """Prices from `history_days` back (default 1 — the live dashboard window;
    the Plan chart asks for its full history) to 7 days ahead."""
    now_ms = int(time.time() * 1000)
    back_ms = int(max(0.0, min(history_days, 3650.0)) * 86_400_000)
    loop   = asyncio.get_running_loop()
    data   = await loop.run_in_executor(
        None, store.load_prices, now_ms - back_ms, now_ms + 7 * 86_400_000
    )
    return {'prices': data if data else _last_prices, 'status': _price_status}


def _quantile(vals: list[float], q: float) -> Optional[float]:
    if not vals:
        return None
    if len(vals) == 1:
        return vals[0]
    # n=100 + linear interpolation between ranks — matches numpy's default
    # ('linear') percentile method without adding a numpy import to this file.
    return statistics.quantiles(vals, n=100, method='inclusive')[max(0, min(98, round(q * 100) - 1))]


@app.get('/api/prices/percentiles')
async def api_price_percentiles(days: int = 14):
    """25th/75th percentile import & export price over the trailing `days` days
    of REAL (settled, non-forecast) prices — reference bands for the price
    chart's percentile-based colouring (0-25th green, 25-75th yellow, 75-100th
    red), independent of whatever window the chart itself currently shows."""
    now_ms  = int(time.time() * 1000)
    from_ms = now_ms - days * 86_400_000
    loop    = asyncio.get_running_loop()
    prices  = await loop.run_in_executor(None, store.load_prices, from_ms, now_ms)
    imp_vals = [p['import'] for p in prices if p['import'] is not None and not p['forecast']]
    exp_vals = [p['export'] for p in prices if p['export'] is not None and not p['forecast']]
    return {
        'days':   days,
        'import': {'p25': _quantile(imp_vals, 0.25), 'p75': _quantile(imp_vals, 0.75), 'n': len(imp_vals)},
        'export': {'p25': _quantile(exp_vals, 0.25), 'p75': _quantile(exp_vals, 0.75), 'n': len(exp_vals)},
    }


# ── Savings (money saved vs. buying all household power from the grid) ─────────
# "Saved" over an interval = what buying ALL house load from the grid at the
# import price would cost, minus what we actually paid (import cost net of export
# earnings). This folds solar self-consumption, battery time-shift and arbitrage
# export into one DKK figure. Actual uses measured house_load + grid power; the
# prediction uses the persisted consumption model + power-forecast grid power
# (past forecast slots keep their earliest prediction, so past days compare).

def _step_lookup(pairs: list[tuple[int, float]], max_hold_ms: int):
    """Build a hold/step lookup over (ts_ms, value) pairs (must be sorted).

    Returns f(t_ms) = the value of the latest record at or before t, or None when
    t precedes all records or sits more than max_hold_ms past the last one (so a
    forecast that has run out isn't extrapolated indefinitely)."""
    ts   = [p[0] for p in pairs]
    vals = [p[1] for p in pairs]

    def at(t_ms: int):
        i = bisect.bisect_right(ts, t_ms) - 1
        if i < 0 or (t_ms - ts[i]) > max_hold_ms:
            return None
        return vals[i]
    return at


def _saving_increment(load_w, grid_w, imp, exp, hours) -> float:
    """DKK saved over `hours` given load & grid power (W; grid > 0 = import)."""
    load_kw = load_w / 1000.0
    grid_kw = grid_w / 1000.0
    imp_kw  = grid_kw if grid_kw > 0 else 0.0
    exp_kw  = -grid_kw if grid_kw < 0 else 0.0
    baseline = load_kw * imp * hours
    actual   = (imp_kw * imp - exp_kw * (exp or 0.0)) * hours
    return baseline - actual


def _savings_steps(start_s: int, end_s: int, step_s: int):
    """Yield (t_s, actual_dkk, pred_dkk) for each step in [start_s, end_s).

    actual_dkk/pred_dkk are the DKK saved during that step, or None when the
    respective source has no data there. Runs entirely off the history DB so it
    covers any past day, not just the browser's live 24 h window."""
    hours    = step_s / 3600.0
    start_ms = start_s * 1000
    end_ms   = end_s * 1000

    actual_map = store.load_power_avg_buckets(start_s, end_s, step_s)
    prices     = store.load_prices(start_ms - 3_600_000, end_ms + 3_600_000)
    imp_at = _step_lookup([(p['ts'], p['import']) for p in prices], 2 * 3_600_000)
    exp_at = _step_lookup([(p['ts'], p['export']) for p in prices], 2 * 3_600_000)

    cons = store.load_consumption_forecast(start_ms, end_ms)
    powf = store.load_power_forecast(start_ms, end_ms)
    load_at = _step_lookup([(r['ts_ms'], r['w'])      for r in cons if r['w']      is not None], 30 * 60_000)
    grid_at = _step_lookup([(r['ts_ms'], r['grid_w']) for r in powf if r['grid_w'] is not None], 45 * 60_000)

    t = start_s
    while t < end_s:
        t_ms = t * 1000
        imp  = imp_at(t_ms)
        if imp is None:
            yield t, None, None
            t += step_s
            continue
        exp = exp_at(t_ms)
        a   = actual_map.get(t_ms)
        act = (_saving_increment(a[0], a[1], imp, exp, hours)
               if a and a[0] is not None and a[1] is not None else None)
        pl, pg = load_at(t_ms), grid_at(t_ms)
        prd = (_saving_increment(pl, pg, imp, exp, hours)
               if pl is not None and pg is not None else None)
        yield t, act, prd
        t += step_s


@app.get('/api/savings/daily')
async def api_savings_daily(date: str | None = None):
    """Cumulative savings (DKK) across one local calendar day.

    `date` = YYYY-MM-DD (local); defaults to today. Returns the measured cumulative
    curve up to now (or the whole day, if past) and the predicted cumulative curve
    for the full day, at 5-min resolution."""
    now_local = datetime.now(_TZ_LOCAL)
    if date:
        try:
            day = datetime.strptime(date, '%Y-%m-%d').replace(tzinfo=_TZ_LOCAL)
        except ValueError:
            raise HTTPException(status_code=400, detail='date must be YYYY-MM-DD')
    else:
        day = now_local
    start = day.replace(hour=0, minute=0, second=0, microsecond=0)
    end   = start + timedelta(days=1)
    start_s, end_s = int(start.timestamp()), int(end.timestamp())
    now_s = time.time()

    def _build():
        actual, pred = [], []
        ca = cp = 0.0
        have_actual = False
        for t, act, prd in _savings_steps(start_s, end_s, 300):
            t_ms = t * 1000
            if prd is not None:
                cp += prd
            pred.append({'ts_ms': t_ms, 'y': round(cp, 4)})
            if t <= now_s:
                if act is not None:
                    ca += act
                    have_actual = True
                actual.append({'ts_ms': t_ms, 'y': round(ca, 4)})
        return actual, pred, ca, cp, have_actual

    loop = asyncio.get_running_loop()
    actual, pred, ca, cp, have_actual = await loop.run_in_executor(None, _build)
    return {
        'date': start.strftime('%Y-%m-%d'),
        'is_today': start.date() == now_local.date(),
        'actual': actual, 'predicted': pred,
        'actual_total': round(ca, 4) if have_actual else None,
        'predicted_total': round(cp, 4),
    }


def _bucket_plan(period: str, now_local: datetime):
    """Return (period_start, period_end, key_of, ordered_buckets) for a period.

    ordered_buckets is a list of {'key', 'label'} defining the bars in order;
    key_of(local_dt) maps a timestamp to one of those keys (or a key absent from
    the set, which the caller skips)."""
    _DAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']
    _MONS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
             'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
    midnight = now_local.replace(hour=0, minute=0, second=0, microsecond=0)

    if period == 'week':
        start = midnight - timedelta(days=midnight.weekday())
        end   = start + timedelta(days=7)
        buckets = [{'key': k, 'label': _DAYS[k]} for k in range(7)]
        return start, end, (lambda d: d.weekday()), buckets

    if period == 'month':
        start = midnight.replace(day=1)
        end   = (start.replace(year=start.year + 1, month=1) if start.month == 12
                 else start.replace(month=start.month + 1))
        buckets, cur = [], start - timedelta(days=start.weekday())  # Monday of week 1
        while cur < end:
            lab = cur if cur >= start else start          # first in-month day of the week
            buckets.append({'key': cur.date().isoformat(), 'label': f'{lab.day}/{lab.month}'})
            cur += timedelta(days=7)
        return start, end, (lambda d: (d - timedelta(days=d.weekday())).date().isoformat()), buckets

    # year
    start = midnight.replace(month=1, day=1)
    end   = start.replace(year=start.year + 1)
    buckets = [{'key': m, 'label': _MONS[m]} for m in range(now_local.month)]  # Jan..current
    return start, end, (lambda d: d.month - 1), buckets


@app.get('/api/savings/buckets')
async def api_savings_buckets(period: str = 'week'):
    """Per-bucket actual & predicted savings for the current calendar period.

    period=week → one bar per day (Mon–Sun); month → one bar per calendar week;
    year → one bar per month (Jan–current)."""
    if period not in ('week', 'month', 'year'):
        raise HTTPException(status_code=400, detail='period must be week|month|year')
    now_local = datetime.now(_TZ_LOCAL)
    start, end, key_of, buckets = _bucket_plan(period, now_local)
    # Nothing is measured or forecast beyond ~2 days out — cap the walk there.
    walk_end = min(end, now_local + timedelta(days=2))
    start_s, walk_end_s = int(start.timestamp()), int(walk_end.timestamp())

    def _build():
        acc = {b['key']: [0.0, 0.0, False] for b in buckets}   # [actual, pred, had_actual]
        for t, act, prd in _savings_steps(start_s, walk_end_s, 900):
            k = key_of(datetime.fromtimestamp(t, _TZ_LOCAL))
            slot = acc.get(k)
            if slot is None:
                continue
            if act is not None:
                slot[0] += act
                slot[2] = True
            if prd is not None:
                slot[1] += prd
        return acc

    loop = asyncio.get_running_loop()
    acc = await loop.run_in_executor(None, _build)
    out = [{'label': b['label'],
            'actual': round(acc[b['key']][0], 4) if acc[b['key']][2] else None,
            'predicted': round(acc[b['key']][1], 4)} for b in buckets]
    actual_total = round(sum(acc[b['key']][0] for b in buckets
                             if acc[b['key']][2]), 4)
    pred_total   = round(sum(acc[b['key']][1] for b in buckets), 4)
    return {'period': period, 'buckets': out,
            'actual_total': actual_total, 'predicted_total': pred_total}


def _ymd_between(d0, d1):
    """Calendar (years, months, days) from date d0 to date d1.

    Borrowing uses d0's own month length, which keeps every component
    non-negative (d0.day ≤ that length) and reads as the intuitive
    "N months M days" — e.g. 31 Jan → 1 Mar = (0, 1, 1)."""
    import calendar
    if d1 <= d0:
        return 0, 0, 0
    years  = d1.year - d0.year
    months = d1.month - d0.month
    days   = d1.day - d0.day
    if days < 0:
        months -= 1
        days += calendar.monthrange(d0.year, d0.month)[1]
    if months < 0:
        years -= 1
        months += 12
    return years, months, days


# Typical share of a year's PV yield per calendar month for a Danish roof
# (PVGIS-style, ~55° N). Only used for months with no measured yield yet.
_MONTH_PV_SHARE = [2.2, 4.1, 7.9, 11.4, 13.3, 13.0, 13.2, 11.6, 9.0, 6.3, 2.6, 1.6]
# Prior for the savings-vs-yield slope (DKK saved per kWh of PV), fitted on this
# site over 2026-08..12 (≈ 2.2 DKK + 1.27 DKK/kWh). With only one season of data
# (the server keeps ~60 days of polls) a free fit swung from 1.0 to 2.3 DKK/kWh
# and the payback with it; the prior holds the slope until the measured yields
# span enough range (its weight equals ~30 days spread ±8 kWh around their mean).
_SAVINGS_SLOPE_PRIOR  = 1.25
_SAVINGS_PRIOR_WEIGHT = 2000.0   # kWh², compared with Σ(yield − mean)²
_SAVINGS_MIN_SLOTS = 80        # of 96 quarter-hours: a day needs this many to count
_MONTH_MIN_DAYS    = 10        # days a calendar month needs before its own average is used
_savings_updated_at = 0.0


def _update_daily_savings(force: bool = False):
    """Store the measured savings of every complete past day the polls still cover
    and the daily_savings table lacks. Throttled to once an hour. Blocking."""
    global _savings_updated_at
    if not force and time.time() - _savings_updated_at < 3600:
        return
    _savings_updated_at = time.time()
    rng = store.poll_ts_range()
    if not rng:
        return
    have  = {r['date'] for r in store.load_daily_savings()}
    today = datetime.now(_TZ_LOCAL).date()
    first = datetime.fromtimestamp(rng[0], _TZ_LOCAL).date()
    days  = [first + timedelta(days=i) for i in range((today - first).days)]
    days  = [d for d in days if d.isoformat() not in have]
    if not days:
        return
    midnight = lambda d: int(datetime(d.year, d.month, d.day, tzinfo=_TZ_LOCAL).timestamp())
    from_s, to_s = midnight(days[0]), midnight(today)
    buckets = store.load_power_avg_buckets(from_s, to_s, 900)
    prices  = store.load_prices(from_s * 1000 - 3_600_000, to_s * 1000 + 3_600_000)
    imp_at  = _step_lookup([(p['ts'], p['import']) for p in prices], 2 * 3_600_000)
    exp_at  = _step_lookup([(p['ts'], p['export']) for p in prices], 2 * 3_600_000)
    acc: dict[str, list] = {}
    for ms, (load, grid) in buckets.items():
        d = datetime.fromtimestamp(ms / 1000, _TZ_LOCAL).date().isoformat()
        imp = imp_at(ms)
        if d in have or imp is None:
            continue
        a = acc.setdefault(d, [0.0, 0])
        a[0] += _saving_increment(load, grid, imp, exp_at(ms), 0.25)
        a[1] += 1
    rows = [(d, round(v, 3), n) for d, (v, n) in acc.items() if n >= _SAVINGS_MIN_SLOTS]
    store.save_daily_savings(rows)
    if rows:
        log.info('Savings: stored %d new day(s) of measured savings', len(rows))


def _seasonal_savings_model(today) -> dict:
    """Expected DKK saved per day for each calendar month.

    A month with >= _MONTH_MIN_DAYS measured days uses their average. Any other
    month is estimated from its expected PV yield through a straight-line fit of
    daily savings vs. daily yield over all days that have both (2026-08..12:
    ~2.2 DKK + 1.27 DKK per kWh, R² 0.62). Expected yield = the month's measured
    daily yield, or for months never measured, _MONTH_PV_SHARE scaled to the
    measured months. Blocking."""
    sav = {r['date']: r['saved_dkk'] for r in store.load_daily_savings()
           if r['slots'] >= _SAVINGS_MIN_SLOTS}
    sol = {r['date']: r['yield_kwh'] for r in store.load_daily_solar(days=4000)
           if r['yield_kwh'] is not None and r['date'] < today.isoformat()}
    dim = [31, 28.25, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]

    by_month: dict[int, list] = {}
    for d, y in sol.items():
        by_month.setdefault(int(d[5:7]), []).append(y)
    obs = {m: sum(v) / len(v) for m, v in by_month.items() if len(v) >= _MONTH_MIN_DAYS}
    yld = None
    if obs:
        scale = (sum(obs[m] * dim[m - 1] for m in obs)
                 / sum(_MONTH_PV_SHARE[m - 1] for m in obs))
        yld = [obs.get(m, scale * _MONTH_PV_SHARE[m - 1] / dim[m - 1]) for m in range(1, 13)]

    pairs = [(sol[d], v) for d, v in sav.items() if d in sol]
    fit = None
    if len(pairs) >= 7:
        my  = sum(y for y, _ in pairs) / len(pairs)
        ms  = sum(v for _, v in pairs) / len(pairs)
        sxx = sum((y - my) ** 2 for y, _ in pairs)
        sxy = sum((y - my) * (v - ms) for y, v in pairs)
        slope = max(0.0, (sxy + _SAVINGS_PRIOR_WEIGHT * _SAVINGS_SLOPE_PRIOR)
                         / (sxx + _SAVINGS_PRIOR_WEIGHT))
        fit = (ms - slope * my, slope)
    overall = sum(sav.values()) / len(sav) if sav else None

    per_day, source = [], []
    for m in range(1, 13):
        days_m = [(d, v) for d, v in sav.items() if int(d[5:7]) == m]
        if len(days_m) >= _MONTH_MIN_DAYS:
            v_m = sum(v for _, v in days_m) / len(days_m)
            ys  = [sol[d] for d, _ in days_m if d in sol]
            if fit and yld and ys:
                # A partly measured month (e.g. only its dark last third) is moved to
                # the whole month's expected yield along the fitted slope.
                v_m += fit[1] * (yld[m - 1] - sum(ys) / len(ys))
            per_day.append(v_m); source.append('measured')
        elif fit and yld:
            per_day.append(fit[0] + fit[1] * yld[m - 1]); source.append('estimated')
        else:
            per_day.append(overall); source.append('average')
    return {'per_day': per_day, 'source': source, 'yield': yld, 'fit': fit,
            'sav': sav, 'sol': sol}


@app.get('/api/roi')
async def api_roi():
    """Payback / ROI estimate for the PV system, season-adjusted.

    Saved so far = measured daily savings where stored, otherwise an estimate from
    that day's PV yield (or its month's typical saving). Break-even walks forward
    day by day with each calendar month's expected saving (_seasonal_savings_model),
    so a sunny summer or a dark winter no longer swings the projection — the old
    estimate extrapolated the average of whatever ~60 days of polls were stored."""
    settings = config.read_settings()
    cost_raw    = (settings.get('PV_SYSTEM_COST') or '').strip()
    install_raw = (settings.get('PV_INSTALL_DATE') or '').strip()
    try:
        cost = float(cost_raw)
    except ValueError:
        cost = None
    install_date = None
    if install_raw:
        try:
            install_date = datetime.strptime(install_raw, '%Y-%m-%d').date()
        except ValueError:
            install_date = None

    if not cost or cost <= 0 or install_date is None:
        return {'configured': False}

    today = datetime.now(_TZ_LOCAL).date()
    days_since_install = max((today - install_date).days, 0)

    def _model():
        _update_daily_savings()
        return _seasonal_savings_model(today)

    mdl = await asyncio.get_running_loop().run_in_executor(None, _model)
    per_day, sav, sol, fit = mdl['per_day'], mdl['sav'], mdl['sol'], mdl['fit']
    if any(v is None for v in per_day):
        return {'configured': True, 'cost': round(cost, 2), 'install_date': install_date.isoformat(),
                'days_since_install': days_since_install, 'status': 'never',
                'avg_daily': 0.0, 'annual_saving': 0.0, 'est_saved': 0.0, 'recouped_pct': 0.0,
                'measured_days': 0, 'monthly': [], 'break_even_date': None, 'ymd': None}

    # Saved since installation: measured, else from the day's yield, else the month.
    est_saved = 0.0
    for i in range(days_since_install):
        d = install_date + timedelta(days=i)
        k = d.isoformat()
        if k in sav:
            est_saved += sav[k]
        elif fit and k in sol:
            est_saved += fit[0] + fit[1] * sol[k]
        else:
            est_saved += per_day[d.month - 1]

    dim = [31, 28.25, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
    annual = sum(v * n for v, n in zip(per_day, dim))
    result = {
        'configured': True,
        'season_adjusted': True,
        'cost': round(cost, 2),
        'install_date': install_date.isoformat(),
        'days_since_install': days_since_install,
        'avg_daily': round(annual / 365.25, 4),
        'annual_saving': round(annual, 0),
        'est_saved': round(est_saved, 2),
        'recouped_pct': round(est_saved / cost * 100.0, 1),
        'measured_days': len(sav),
        'monthly': [{'month': m + 1, 'dkk_per_day': round(v, 2), 'source': s}
                    for m, (v, s) in enumerate(zip(per_day, mdl['source']))],
    }

    if est_saved >= cost:
        # Walk back to the day the running total crossed the cost.
        run, be = 0.0, today
        for i in range(days_since_install):
            d = install_date + timedelta(days=i)
            k = d.isoformat()
            run += (sav[k] if k in sav else
                    fit[0] + fit[1] * sol[k] if fit and k in sol else per_day[d.month - 1])
            if run >= cost:
                be = d
                break
        result.update(status='reached', break_even_date=be.isoformat(),
                      ymd=dict(zip(('years', 'months', 'days'), _ymd_between(be, today))))
        return result
    if annual <= 0:
        result.update(status='never', break_even_date=None, ymd=None)
        return result

    run, d = est_saved, today
    while run < cost and d < today + timedelta(days=365 * 60):
        run += per_day[d.month - 1]
        d += timedelta(days=1)
    if run < cost:
        result.update(status='never', break_even_date=None, ymd=None)
        return result
    result.update(status='projected', break_even_date=d.isoformat(),
                  ymd=dict(zip(('years', 'months', 'days'), _ymd_between(today, d))))
    return result


@app.delete('/api/history')
async def api_clear_history():
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, store.clear_history)
    global _last_data
    _last_data = {}
    _push({'type': 'history', 'points': []})
    log.info('History cleared by user request')
    return {'ok': True}


@app.get('/api/ha/snapshot')
async def api_ha_snapshot():
    """
    Flat JSON snapshot for Home Assistant REST sensor integration.
    Returns current inverter measurements + active prices + next-slot forecasts
    in a single call, suitable for HA json_attributes parsing.
    Poll every 30 s — Modbus data refreshes every 10 s, prices every 30 min.
    """
    now_ms = int(time.time() * 1000)

    # Active price slot: last record whose ts <= now_ms (list is sorted ascending)
    cur_price = None
    for p in reversed(_last_prices):
        if p['ts'] <= now_ms:
            cur_price = p
            break

    # Next Solcast period (period_end timestamps, so the first ts_ms strictly > now)
    next_solar = next((s for s in _last_solar_forecast if s['ts_ms'] > now_ms), None)

    # Next power forecast slot
    next_power = next((pf for pf in _last_power_forecast if pf['ts_ms'] > now_ms), None)

    # Active 15-min consumption forecast slot (slot_start ts_ms; last one <= now_ms)
    cur_consumption = None
    for cf in _last_consumption_forecast:
        if cf['ts_ms'] <= now_ms:
            cur_consumption = cf
        else:
            break

    pv_w = None
    if _last_data:
        pv_w = _last_data.get('pv_power')

    # Full-day arrays for ApexCharts data_generator (local calendar day)
    today_start = datetime.now(_TZ_LOCAL).replace(hour=0, minute=0, second=0, microsecond=0)
    today_start_ms = int(today_start.timestamp() * 1000)
    today_end_ms   = today_start_ms + 86_400_000

    solar_forecast_today = [
        {'ts_ms': s['ts_ms'], 'pv_w': s.get('pv_w'), 'p10_w': s.get('p10_w'), 'p90_w': s.get('p90_w')}
        for s in _last_solar_forecast
        if today_start_ms < s['ts_ms'] <= today_end_ms
    ]
    prices_today = [
        {'ts': p['ts'], 'import': p['import'], 'export': p['export'], 'resolution': p.get('resolution', '1h')}
        for p in _last_prices
        if today_start_ms <= p['ts'] < today_end_ms
    ]

    # kWh produced today — from inverter's own daily counter (resets at midnight)
    daily_yield_kwh = _last_data.get('daily_yield') if _last_data else None

    # Solcast estimate of total solar production for the full calendar day (sum of 30-min periods)
    solar_fc_kwh_today = None
    if _last_solar_forecast:
        total = sum(
            s['pv_w'] * 0.5 / 1000
            for s in _last_solar_forecast
            if today_start_ms < s['ts_ms'] <= today_end_ms
            if s.get('pv_w') is not None
        )
        solar_fc_kwh_today = round(total, 2)

    return {
        'ts_ms':     now_ms,
        'connected': _connected,

        # Real-time inverter measurements
        'pv_w':           pv_w,
        'grid_w':          _last_data.get('meter_active_power'),  # + import, − export
        'batt_w':          _last_data.get('batt_power'),           # + charging, − discharging
        'batt_soc':        _last_data.get('batt_soc'),
        'house_load_w':    _last_data.get('house_load'),
        'inverter_state':  _last_data.get('inverter_state'),

        # Daily energy totals
        'daily_yield_kwh':    daily_yield_kwh,    # actual kWh produced today (inverter counter)
        'solar_fc_kwh_today': solar_fc_kwh_today, # Solcast estimate of full-day yield

        # Active electricity prices (DKK/kWh)
        'import_price_dkk': cur_price['import'] if cur_price else None,
        'export_price_dkk': cur_price['export'] if cur_price else None,

        # Next Solcast solar period (mean + P10/P90 confidence)
        'solar_fc_w':     next_solar['pv_w']   if next_solar else None,
        'solar_fc_p10_w': next_solar['p10_w']  if next_solar else None,
        'solar_fc_p90_w': next_solar['p90_w']  if next_solar else None,
        'solar_fc_ts_ms': next_solar['ts_ms']  if next_solar else None,

        # Next power simulation slot
        'forecast_soc':    next_power['soc']    if next_power else None,
        'forecast_batt_w': next_power['batt_w'] if next_power else None,
        'forecast_grid_w': next_power['grid_w'] if next_power else None,
        'forecast_ts_ms':  next_power['ts_ms']  if next_power else None,

        # Active consumption forecast slot
        'consumption_fc_w': cur_consumption['w'] if cur_consumption else None,

        # Full-day arrays for ApexCharts cards (ts_ms = period_end for solar, slot_start for prices)
        'solar_forecast_today': solar_forecast_today,
        'prices_today':         prices_today,
    }


@app.post('/api/pymodbus-logs')
async def api_pymodbus_logs(body: dict):
    enabled = bool(body.get('enabled', False))
    level = logging.DEBUG if enabled else logging.WARNING
    logging.getLogger('pymodbus').setLevel(level)
    return {'enabled': enabled}


@app.get('/api/state')
async def api_state():
    return {
        'connected': _connected,
        'msg': _connection_msg,
        'data': _last_data,
        'log': _log_buffer[-100:],
        'price_status': _price_status,
        'price_status_ok': _price_status_ok,
    }


# ── WebSocket ─────────────────────────────────────────────────────────────────

def _soc_max_change(elapsed_s: float) -> float:
    return max(2.0, elapsed_s / 40.0)


def _clean_history_soc(history: list[tuple[float, dict]]) -> list[tuple[float, dict]]:
    """5-point sliding median on batt_soc — removes spikes up to 2 consecutive polls."""
    HALF = 2
    # Collect (list-index, soc) for rows that have batt_soc
    indexed = [(i, d['batt_soc']) for i, (_, d) in enumerate(history)
               if d.get('batt_soc') is not None]
    if len(indexed) < 3:
        return history
    socs = [s for _, s in indexed]
    n    = len(socs)
    replacements: dict[int, float] = {}
    for j, (orig_i, original) in enumerate(indexed):
        lo  = max(0, j - HALF)
        hi  = min(n, j + HALF + 1)
        med = round(statistics.median(socs[lo:hi]), 1)
        if abs(med - original) >= 0.5:
            replacements[orig_i] = med
    if not replacements:
        return history
    return [
        (ts, {**d, 'batt_soc': replacements[i]} if i in replacements else d)
        for i, (ts, d) in enumerate(history)
    ]


@app.websocket('/ws')
async def websocket_endpoint(ws: WebSocket):
    await ws.accept()
    try:
        # Send history before registering — large payload, keep it off the broadcaster path.
        loop = asyncio.get_running_loop()
        history = await loop.run_in_executor(None, store.load_last_24h)
        if history:
            history = _clean_history_soc(history)
            pts = [{'ts': int(ts * 1000), 'data': d} for ts, d in history]
            await ws.send_text(json.dumps({'type': 'history', 'points': pts}))

        # Send current state before registering — avoids a concurrent-send race
        # with _broadcaster which could silently prune this ws from _ws_clients.
        await ws.send_text(json.dumps({
            'type': 'connection', 'ok': _connected, 'msg': _connection_msg,
        }))
        if _last_data:
            await ws.send_text(json.dumps({'type': 'data', 'payload': _last_data}, default=str))
        if _last_prices:
            await ws.send_text(json.dumps({'type': 'prices', 'payload': _last_prices}))
        if _last_solar_forecast:
            await ws.send_text(json.dumps({'type': 'solar_forecast', 'payload': _last_solar_forecast}))
        if _last_consumption_forecast:
            await ws.send_text(json.dumps({'type': 'consumption_forecast', 'payload': _last_consumption_forecast}))
        if _last_power_forecast:
            await ws.send_text(json.dumps({'type': 'power_forecast', 'payload': _last_power_forecast}))
        # Send auto-mode state and command history
        auto_cmds = await loop.run_in_executor(None, store.load_auto_commands, time.time() - 86_400)
        if auto_cmds:
            await ws.send_text(json.dumps({'type': 'auto_history', 'commands': auto_cmds}))
        await ws.send_text(json.dumps({
            'type':           'auto_mode',
            'enabled':        _auto_controller.enabled,
            'last_action':    _auto_controller.last_action,
            'last_action_ts': _auto_controller.last_action_ts,
            'last_mode':      _auto_controller.last_mode,
            'ev_locked':      _auto_controller.ev_locked,
            'ev_lock_reason': _auto_controller.ev_lock_reason,
        }))
        _ws_clients.add(ws)
        try:
            while True:
                await ws.receive_text()
        finally:
            _ws_clients.discard(ws)
    except WebSocketDisconnect:
        pass
