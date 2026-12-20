"""
AutoController — periodic optimizer for solar/battery control.

Runs every 15 s while enabled and picks ONE action per tick, in priority order:

0. EXPORT LIMITATION (per-branch) — register 47415.
   Each branch sets Active Power Control once before returning. Set to mode 5
   ("zero-power grid connection" = FusionSolar's "Zero Export Limitation") when we
   must not export — a negative price (curtail PV surplus) or self-consumption (so
   the inverter covers the load from the battery and never exports). Lifted
   (mode 0) when we want the grid: arbitrage discharge and surplus PV export at a
   good price. Mode 5 is what the user verified by hand in FusionSolar.

1. NEGATIVE EXPORT (export < −0.01 DKK/kWh)
   Soak the PV surplus into the battery (via _absorb_surplus) with the export cap
   (mode 5) curtailing anything beyond the battery's rate, so nothing is sold at a
   negative price. Below 90% SoC this is native self-consumption (47086=2; instant,
   full-rate); near full it's the forced charge (47086=1, 47247, 47100=1), which
   can't discharge to grid. Battery full → force-idle.

2. GRID CHARGE (now at/near the cheapest of the next CHARGE_HORIZON_H h, a
   materially pricier slot ahead, SoC below threshold)
   Force-charge from grid (47086=1, 47075+47247=2500 W, 47100=1) to bank cheap
   energy for the expensive period.

3. HOLD FOR PEAK (deficit now, import < MAX_HOLD, a slot ≥ HOLD_DELTA pricier
   within HOLD_HORIZON_H h, SoC > MIN_SOC_HOLD)
   Force-idle (47086=1, 47100=0) with discharge capped at 0 W (47077=0 — the cap
   is what stops it): cover the cheap current load from grid and save the battery
   for the peak.  Gated on a deficit — during a surplus the
   battery should keep charging instead of idling.

4. EXPORT ARBITRAGE (export > cheapest future import + ARBIT_MARGIN within
   ARBIT_HORIZON_H h, SoC > MIN_SOC_ARBIT, import < MAX_HOLD)
   Discharge to grid (47086=1 forced mode, 47100=2 force discharge, 47249=2500 W
   re-asserted every tick): sell stored energy high, rebuy cheaper later. Grid
   charge blocked by 47087=0 so the battery can only discharge.

5. DEFAULT — self-consumption
   SURPLUS (PV > load): absorb the surplus (via _absorb_surplus) — native
   self-consumption (47086=2) below 90% SoC (the hardware charges from 100% of the
   surplus with no controller lag), falling back to a forced charge only near full
   (belt-and-braces; see NATIVE_SC_SOC_MAX); excess PV exports (cap lifted).
   DEFICIT (PV ≤ load): max self-consumption with zero export — mode 2
   covers the load natively (no fixed setpoint) AND Active Power Control mode 5
   ("zero export limitation") so the inverter drives the battery to cover the load
   and never exports. Grid charge held OFF (47087=0) and any forced command cleared
   (47100=0), read-back driven. The discharge ceiling (47077) is raised so it can
   cover the whole load, not a trickle. This is the combination the user confirmed
   by hand in FusionSolar.

WRITES ARE STATE-GATED — _apply() writes a register only when its value differs
from the last applied value, so steady state issues zero Modbus writes per tick.
Rewriting every register every tick floods the single-client SDongle, desyncs the
Modbus transaction IDs, and triggers cascading "device busy" (exception 6) errors
on reads too.  A full re-apply is forced every _RESYNC_EVERY ticks to recover
from external drift.

Register notes for this SDongle firmware:
  • 40525/40527 (PV output limit) — NOT writable (Illegal Data Address).
  • Charge/discharge POWER registers are U32 — write as two words (write_u32),
    never one (write_u16 → Illegal Data Address):
      47075 max charge power, 47077 max discharge power,
      47247 forcible CHARGE power (setpoint for 47100=1 charge),
      47249 forcible DISCHARGE power (setpoint for 47100=2 discharge). 47247 and
      47249 are DISTINCT — writing 47247 does NOT set the discharge rate; the
      discharge setpoint 47249 must be written or the inverter defaults to ~1634 W.
  • 47086 (working mode, U16) uses StorageWorkingModesC (verified against
      wlcrs/huawei-solar-lib): 0=adaptive, 1=fixed/forced charge-discharge,
      2=MAXIMISE SELF-CONSUMPTION, 3=TOU(LG), 4=FULLY FED TO GRID, 5=TOU(LUNA2000).
      NEVER write 4 here: this code originally did (using the enum of the read-only
      status register 37006, where 4 *is* self-consumption) and the inverter —
      correctly, per "fully fed to grid" — dumped the battery to grid at 2500 W at
      any SoC (observed at 9%, 30%, 98%) whenever the export cap was lifted.
  • Other forced control is U16: 47087 grid-charge enable,
      47100 forced command (0=stop,1=charge,2=discharge).

On disable → restore: 47100=0, 47087=0, 47086=2 (self-consumption).
"""
import asyncio
import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Optional

from . import optimizer

try:
    from zoneinfo import ZoneInfo
    _TZ_LOCAL = ZoneInfo('Europe/Copenhagen')
except Exception:  # pragma: no cover — fallback if tz database is unavailable
    _TZ_LOCAL = None

log = logging.getLogger(__name__)


def optimizer_enabled() -> bool:
    """Whether the DP optimiser (optimizer.py) decides charge/hold/self-consumption
    instead of the grid-charge and hold rules. Default OFF. When on it may charge
    from the grid regardless of GRID_CHARGE_ENABLED. Read live."""
    return os.getenv('OPTIMIZER_ENABLED', '0').strip().lower() in ('1', 'true', 'yes', 'on')


def optimizer_switch_penalty() -> float:
    """DKK charged per mode change in the optimiser's objective — higher = fewer
    commands to the SDongle, slightly less saving."""
    try:
        return max(0.0, float(os.getenv('OPTIMIZER_SWITCH_PENALTY_DKK', '0.5')))
    except ValueError:
        return 0.5


def battery_wear_dkk() -> float:
    """DKK the optimiser charges per kWh discharged, for the battery life it uses, so
    a cycle must beat losses AND wear. Replay 2026-10-27..12-18 (hold
    drain included): 0.2 -> 2.1 kWh/day and 2.76 DKK/day, 0.4 -> 1.8 and 2.65."""
    try:
        return max(0.0, float(os.getenv('BATTERY_WEAR_DKK_KWH', '0.4')))
    except ValueError:
        return 0.4


OPTIMIZER_HORIZON_H = 36   # upper bound; the plan also stops where confirmed prices end

# Control registers the poll reads back, for _apply's re-send-on-mismatch check.
# 47087 'charge from grid' is switched ON for a forced GRID charge: since the
# 2026-10-16 firmware a sleeping battery ignores a forced charge at night (5.5 h at
# 0 W on 2026-10-21) while the same command charged at 2500 W in daylight, when PV
# keeps the battery awake. Grid-charge cut-off SoC (47088) reads 100 %, so this
# doesn't cap the charge; every non-charging branch writes it back to 0.
_GRID_CHARGE_ON = 'AutoCtrl: charge from grid ON (wakes a sleeping battery)'

_PLAN_MODE_NAMES = {optimizer.SC: 'sc', optimizer.HOLD: 'hold', optimizer.CHARGE: 'charge'}

_READBACK_KEYS = {47086: 'batt_working_mode', 47087: 'grid_charge_enable', 47100: 'batt_forced_mode'}


def plan_end_ms(prices: list, now_ms: int) -> int:
    """Where the optimiser's plan ends: at the last confirmed (day-ahead) price, at most
    OPTIMIZER_HORIZON_H ahead. Forecast prices are never planned on — a guess about the
    day after must not decide what the battery does now. <= now_ms = nothing confirmed."""
    end = 0
    for p in sorted((p for p in prices if p.get('ts') is not None), key=lambda p: p['ts']):
        p_end = p['ts'] + (900_000 if p.get('resolution') == '15m' else 3_600_000)
        if p_end <= now_ms:
            continue
        if p.get('forecast'):
            break
        end = p_end
    return min(end, now_ms + OPTIMIZER_HORIZON_H * 3_600_000)


def optimizer_slots(start_ms: int, end_ms: int, solar_at: Callable, load_at: Callable,
                    price_at: Callable) -> list[dict]:
    """15-min planning slots [start_ms, end_ms) for optimizer.plan(), stopping at the
    first slot without a price. Shared by the controller and the plan simulation."""
    slots = []
    for t in range(start_ms, end_ms, 900_000):
        p = price_at(t)
        if p is None:
            break
        slots.append({'ts': t, 'pv_w': solar_at(t), 'load_w': load_at(t), 'ev_w': 0.0,
                      'import': p[0], 'export': p[1]})
    return slots


def grid_charge_enabled() -> bool:
    """Whether the planner may charge the battery from the grid (branch 2). Default
    OFF: a replay of the decision logic over 2026-08-17..10-13 (actual load, PV and
    prices, perfect foresight, 90 % round trip) cost 691 DKK with it vs 662 DKK
    without, in every month, and ~7 vs ~1.5 mode switches a day — each switch a burst
    of writes to the fragile SDongle. A schedule optimised with hindsight would have
    cost ~525 DKK, so grid charging CAN pay; this rule just doesn't capture it.
    Toggled from Settings → Auto controller; read live."""
    return os.getenv('GRID_CHARGE_ENABLED', '0').strip().lower() in ('1', 'true', 'yes', 'on')


def arbitrage_enabled() -> bool:
    """Whether the planner may use export/discharge arbitrage (sell stored energy
    high, rebuy cheaper). Toggled from Settings → Auto controller; default ON.
    Read live from the env each call so the Settings save (which reloads ``.env``
    into the process env) takes effect without a restart. Every other battery
    strategy — grid charge, hold, self-consumption — is unaffected."""
    return os.getenv('ARBITRAGE_ENABLED', '1').strip().lower() not in ('0', 'false', 'no', 'off', '')


def ev_green_charging() -> bool:
    """Whether to hold the inverter's Active Power Control at UNLIMITED (mode 0)
    instead of ever forcing zero-power grid connection (mode 5).

    Mode 5 ("zero export limitation") is what Huawei's EV charger reports as
    "inverter output power has been limited to 0.0 kW" and refuses to enable its
    "PV/Green power preferred" mode over — and it also curtails PV to local load,
    so the charger sees no surplus to soak. With this ON, _set_export_limit()
    never asserts mode 5, so Huawei's native green-charging can engage and route
    solar surplus to the car. Trade-off (user chose to accept it): at a negative
    export price, surplus the car isn't taking leaks to grid at a loss rather
    than being curtailed — but the battery force-charge in the negative-export
    branch still soaks most of it. Toggled from Settings → Auto controller;
    default OFF. Read live so a Settings save applies without a restart."""
    return os.getenv('EV_GREEN_CHARGING', '0').strip().lower() in ('1', 'true', 'yes', 'on')


def ev_lock_enabled() -> bool:
    """Whether Lyset may automatically block the battery from discharging while
    it detects the EV charger drawing power (charging from PV surplus still
    works — only discharge is blocked). On by default. Independent of
    ev_green_charging() — that flag only affects the export-limit register
    (47415) via _set_export_limit; the lock's discharge-blocking (47077 cap,
    forced-idle override, skipping arbitrage) never reads it, and the lock's
    own branches always pass their own export decision explicitly. Toggled
    from Settings → Auto controller; read live so a Settings save applies
    without a restart."""
    return os.getenv('EV_LOCK_ENABLED', '1').strip().lower() in ('1', 'true', 'yes', 'on')


def battery_load_w(rec: dict) -> Optional[float]:
    """House load (W) the BATTERY is expected to cover for one consumption-forecast
    record. With the EV lock on, the grid serves EV charging (battery discharge is
    blocked), so the expected EV part ('ev_w') is not battery drain — counting it
    inflated the grid-charge shortfall (e.g. 9.5–14 kWh planned vs 0 kWh real on
    2026-10-04). Charts and grid forecasts keep using the full 'w'."""
    w = rec.get('w')
    if w is None or not ev_lock_enabled():
        return w
    return max(0.0, w - (rec.get('ev_w') or 0.0))


def ev_lock_load_threshold_w() -> float:
    """House-load level (W) above which a sustained draw is treated as 'the EV
    is probably charging' by the fast load-spike heuristic in _update_ev_lock().
    Default 9000 W — below this user's EV charging rate (10 kW+) but above
    their other large household loads. Settings → Auto controller; read live.
    """
    try:
        return max(0.0, float(os.getenv('EV_LOCK_LOAD_THRESHOLD_W', '9000')))
    except (TypeError, ValueError):
        return 9000.0


def arbitrage_min_gain() -> float:
    """Minimum predicted round-trip gain (as a fraction — 0.05 = 5 %) required
    before the planner will discharge the battery to the grid for arbitrage.

    The gain is measured against the OPPORTUNITY COST of the stored energy: the
    most expensive upcoming import that same energy could otherwise offset via
    self-consumption. Requiring export_now ≥ opportunity_cost × (1 + gain) means
    the trade can never lose money to self-consumption — because import always
    exceeds export for a given hour, dumping the pack into an evening peak and
    re-importing the house load at a higher price is exactly what this blocks.
    Settings → Auto controller; read live so a save applies without a restart."""
    try:
        pct = float(os.getenv('ARBITRAGE_MIN_GAIN_PCT', '5'))
    except (TypeError, ValueError):
        pct = 5.0
    return max(pct, 0.0) / 100.0

# ── Thresholds (also imported by server.py for the SoC simulation) ────────────
NEGATIVE_EXPORT_DKK   = 0.0     # export below 0 → curtail PV feed-in and force-charge
                                # (any negative export means we'd PAY to export — never
                                # do it; the −0.007 DKK case slipped a −0.01 dead-band)
EXPORT_RESUME_DKK     = 0.03    # ASYMMETRIC hysteresis (not a symmetric dead-band): we
                                # still curtail the instant export < 0 (never sell at a
                                # loss), but once curtailing we stay curtailed until the
                                # export price is clearly positive (> this). Stops the
                                # curtail decision — and the physical APC export-limit
                                # write — from chattering every slot when the export price
                                # hovers around 0 (the picket-fence export plan).
MIN_PV_W              = 300     # below this, don't bother writing a PV limit
CHEAP_IMPORT_DKK      = 0.50    # legacy constant — kept for _simulate_soc in server.py
GRID_CHARGE_TARGET_MAX = 98.0   # grid-charge target ceiling. The pack tops out at 99–100%
                                # unreliably, so a 100% target was never "reached" and the
                                # block stayed committed at full SoC — 301 flaps and ~22 kWh
                                # of import with a full pack over 2026-08/09.
GRID_CHARGE_RESTART_GAP = 5.0   # after a block, only start another once SoC is this far
                                # below the target — stops a 97↔98% restart chatter
GRID_CHARGE_W         = 2500    # W — grid charge rate
FORCE_CHARGE_SOC_MAX  = 95.0    # above this, force-idle instead of force-charge
NATIVE_SC_SOC_MAX     = 90.0    # below this SoC, charge a PV surplus with Huawei's native
                                # Maximum Self-Consumption (47086=2) — a sub-second hardware
                                # loop that soaks 100% of the surplus up to the battery's
                                # physical rate, with none of the 15 s force-charge lag or
                                # 100 W quantisation. The near-full "dump to grid" that this
                                # gate originally worked around turned out to be the 47086=4
                                # enum bug (4 = fully fed to grid, not self-consumption), so
                                # true mode 2 is probably safe at any SoC — but its near-full
                                # behaviour is unverified on this firmware, so the gate stays
                                # as belt-and-braces: above it, the forced-charge fallback.
MAX_FORCE_CHARGE_W    = 5000    # W — legacy; inverter clamps to rated max
BATT_MAX_CHARGE_W     = 2500    # W — LUNA2000-5kWh physical max charge rate (C/2)
BATT_MAX_DISCHARGE_W  = 2500    # W — full discharge rate; asserted on 47077 so native
                                # self-consumption isn't pinned to a low max-discharge limit

# Active Power Control (register 47415) — grid export limitation.
# Verified against wlcrs/huawei-solar-lib: ActivePowerControlMode enum.
EXPORT_LIMIT_MODE_UNLIMITED = 0   # normal: grid used freely (charge/arbitrage OK)
EXPORT_LIMIT_MODE_ZERO      = 5   # "zero-power grid connection" (no 47416 needed)
EXPORT_LIMIT_MODE_WATT      = 6   # "power-limited grid connection (W)": cap net
                                  # feed-in to the watts in 47416. With 47416=0 this
                                  # is FusionSolar's "Grid connection with limited
                                  # power" = 0 kW, the dynamic-curtailment path
                                  # IntelliCharge uses. Inverter curtails surplus PV
                                  # beyond the battery's charge rate and never exports.
EXPORT_LIMIT_FEED_W         = 0   # W — feed-in cap applied while limiting (0 = none)

# ── Look-ahead optimisation parameters ───────────────────────────────────────
ARBIT_MARGIN_DKK    = 0.10   # export must exceed future cheapest import by at least this
MIN_SOC_ARBIT       = 20.0   # minimum SoC before allowing arbitrage discharge
ARBIT_HORIZON_H     = 12     # hours ahead to find cheapest import for arbitrage
ARBIT_MIN_EXCESS_KWH = 0.30  # only discharge to grid when at least this much stored
                             # energy is surplus to upcoming self-consumption needs
CHARGE_MARGIN_DKK   = 0.15   # the deficit-period import must beat now's loss-adjusted cost by
                             # at least this before pre-charging is worth the round-trip
CHARGE_HORIZON_H    = 24     # hours ahead to look for price peaks that justify grid charging
CHARGE_EFF          = 0.93   # round-trip halves used to loss-adjust grid-charge economics
DISCHARGE_EFF       = 0.93   # (matches _simulate_soc); import_now/(chg·dis) = cost to store & retrieve.
                             # Measured 2026-10-20..12-19: 4.91 kWh in and 4.24 kWh out per
                             # 100 % SoC = 86 % round trip (was assumed 94 %) ...
USABLE_CAP_FACTOR   = 0.91   # ... which also means 100 % SoC stores ~4.56 of the rated 5 kWh
PLAN_MIN_SOC        = 15.0   # SoC floor for the planners (rules, optimiser, _simulate_soc):
                             # energy below it isn't usable to cover a deficit. 15 %, not
                             # 10, because the self-consumption branch now stops discharging
                             # here (AWAKE_MIN_SOC) — see there for why.
AWAKE_MIN_SOC       = PLAN_MIN_SOC  # deficit self-consumption force-idles the battery at/below
                             # this. Left to drain to the 4-5 % floor the LUNA2000 goes to
                             # sleep and ignores a forced grid charge until PV wakes it:
                             # 20 Oct-19 Dec 2026, every night charge started at 4-5 % SoC
                             # drew 0 W until ~08:00 (550 of 927 charge slots did nothing),
                             # every one started at >= 12 % charged at once at 2500 W.
                             # Only applies while a NIGHT grid charge is planned within
                             # AWAKE_LOOKAHEAD_H (see _night_charge_planned): otherwise the
                             # pack may drain to 5 % as before. A charge with PV present
                             # works even from 5 % — the sun wakes the battery.
AWAKE_RELEASE_SOC   = AWAKE_MIN_SOC + 2.0  # once idled, discharge again only above this
                             # (hysteresis — SoC hovering at the floor mustn't flip modes)
AWAKE_LOOKAHEAD_H   = 12     # a night charge this far ahead justifies keeping the pack awake
AWAKE_NIGHT_PV_W    = 50.0   # a planned charge slot with forecast PV below this is "night"
CHARGE_RESPONSE_W   = 200.0  # a forced charge drawing less than this is "not responding"
CHARGE_STALL_S      = 1800.0 # ... and after this long it is reported as stalled
GRID_CHARGE_MIN_KWH = 0.20   # ignore trivial shortfalls so a near-covered pack doesn't trickle-chatter
HOLD_DELTA_DKK      = 0.80   # hold battery if a future slot is at least this much more expensive
HOLD_HORIZON_H      = 6      # hours ahead to scan for an expensive upcoming slot
MAX_HOLD_IMPORT_DKK = 1.50   # only hold battery when current import is below this
MIN_SOC_HOLD        = 20.0   # minimum SoC required to bother holding
# Solar-aware hold suppression: don't hoard charge for a peak that the sun will
# refill the battery for anyway. If forecast PV energy before the peak is at least
# this multiple of the battery's capacity, skip the hold and discharge now —
# solar will top the pack back up before the expensive slot arrives.
HOLD_SOLAR_REFILL_FACTOR = 1.0

_EVAL_INTERVAL_S = 15
_SC_DEBOUNCE_TICKS = 3   # ticks (45 s) the surplus/deficit sign must persist before
                         # the default self-consumption branch switches sides

_SOC_STALE_AFTER_S = 600.0  # matches sanitize.py's own HOLD_MAX_S for batt_soc — that
                            # module already holds a dropped-out SoC register for up to
                            # 600s before a poll's 'batt_soc' goes absent, so by the time
                            # _decide() sees it missing the reading is ALREADY at least
                            # that old. Without a second cap here, this carry-forward
                            # reused it indefinitely — found via a 3+ hour real register
                            # dropout (2026-09-09) where the auto-controller would have
                            # kept deciding off a stale reading with no limit at all.

_EV_LOCK_SUSTAIN_TICKS  = 3     # ticks (45 s @ _EVAL_INTERVAL_S) the house-load spike
                                # heuristic must hold before engaging/releasing the EV
                                # lock — filters out short spikes (kettle, toaster) and
                                # read glitches.
_FORCED_PERIOD_MIN      = 30    # duration sent with every forced charge/discharge (47083, with
                                # 47246=0 'duration' mode). Firmware after Huawei's 2026-10-16
                                # update had 47083=0, so each 'force CHARGE' was accepted and ended
                                # at once. Renewed every 15-min slot while forcing; if Lyset stops,
                                # the inverter falls back by itself within 30 min.
FULL_SOC                = optimizer.FULL_SOC  # at/above this an optimiser CHARGE is executed as HOLD: its
                                # (98, not 99: the pack tops out at 98.7-99.2 %, so at 99 a
                                # full pack kept getting 15-min forced-charge blocks —
                                # dozens a night on 2026-11-13/14 and 12-15.)
                                # physics can't add energy to a full pack, so CHARGE there
                                # means "keep it full". Run as a real charge it alternated
                                # charge / self-consumption every slot (2026-10-21: 6 flips in
                                # 20 min at 99-100 %) — and drew the same zig-zag in the plan.
_EV_LOCK_MIN_HOLD_S     = 300.0 # a lock state change sticks this long (= the cloud poll interval).
                                # Without it the cloud signal (counter rose in the last ~5 min,
                                # so it lags the car stopping) and the load check (low load →
                                # release) disagreed and flipped the lock every 15 s — 289 times
                                # in the log, each flip rewriting 47086/47100/47415.
_EV_LOCK_RELEASE_FACTOR = 0.6   # release threshold = load threshold × this (hysteresis
                                # so the lock doesn't chatter right at the edge).

# Private aliases for internal use
_NEGATIVE_EXPORT_DKK  = NEGATIVE_EXPORT_DKK
_EXPORT_RESUME_DKK    = EXPORT_RESUME_DKK
_MIN_PV_W             = MIN_PV_W
_GRID_CHARGE_W        = GRID_CHARGE_W
_GRID_CHARGE_TARGET_MAX  = GRID_CHARGE_TARGET_MAX
_GRID_CHARGE_RESTART_GAP = GRID_CHARGE_RESTART_GAP
_FORCE_CHARGE_SOC_MAX = FORCE_CHARGE_SOC_MAX
_NATIVE_SC_SOC_MAX    = NATIVE_SC_SOC_MAX
_MAX_FORCE_CHARGE_W   = MAX_FORCE_CHARGE_W
_BATT_MAX_CHARGE_W    = BATT_MAX_CHARGE_W
_BATT_MAX_DISCHARGE_W = BATT_MAX_DISCHARGE_W
_EXPORT_LIMIT_MODE_UNLIMITED = EXPORT_LIMIT_MODE_UNLIMITED
_EXPORT_LIMIT_MODE_ZERO      = EXPORT_LIMIT_MODE_ZERO
_EXPORT_LIMIT_MODE_WATT      = EXPORT_LIMIT_MODE_WATT
_EXPORT_LIMIT_FEED_W         = EXPORT_LIMIT_FEED_W
_ARBIT_MARGIN_DKK     = ARBIT_MARGIN_DKK
_MIN_SOC_ARBIT        = MIN_SOC_ARBIT
_ARBIT_HORIZON_H      = ARBIT_HORIZON_H
_ARBIT_MIN_EXCESS_KWH = ARBIT_MIN_EXCESS_KWH
_CHARGE_MARGIN_DKK    = CHARGE_MARGIN_DKK
_CHARGE_HORIZON_H     = CHARGE_HORIZON_H
_CHARGE_EFF           = CHARGE_EFF
_DISCHARGE_EFF        = DISCHARGE_EFF
_PLAN_MIN_SOC         = PLAN_MIN_SOC
_GRID_CHARGE_MIN_KWH  = GRID_CHARGE_MIN_KWH
_HOLD_DELTA_DKK       = HOLD_DELTA_DKK
_HOLD_HORIZON_H       = HOLD_HORIZON_H
_MAX_HOLD_IMPORT_DKK  = MAX_HOLD_IMPORT_DKK
_MIN_SOC_HOLD         = MIN_SOC_HOLD
_HOLD_SOLAR_REFILL_FACTOR = HOLD_SOLAR_REFILL_FACTOR


def plan_grid_charge_shortfall(
    slots: list,
    start_soc: float,
    cap_kwh: float,
    min_soc: float,
    import_now: float,
    margin: float,
    charge_eff: float = CHARGE_EFF,
    discharge_eff: float = DISCHARGE_EFF,
) -> tuple:
    """Decide how much cheap energy is worth banking NOW against a coming expensive deficit.

    Forward-simulates the pack over `slots` (ascending 15-min dicts with keys 'ts',
    'import' DKK/kWh, 'solar_w', 'load_w') under plain self-consumption: a solar surplus
    recharges the pack (free), a deficit discharges it. Returns
    ``(shortfall_kwh, first_dear_ts)`` where:

      • ``shortfall_kwh`` — stored energy the house would be forced to import while the
        price is ABOVE the loss-adjusted cost of charging now
        (``import_now / (chg·dis) + margin``) because the battery ran dry. This is exactly
        the energy worth pre-charging now: banked cheap, it displaces those pricey imports.
      • ``first_dear_ts`` — ts of the first such expensive slot the pack couldn't cover
        (None if there is no shortfall), so the caller can wait for the cheapest slot
        *before* the energy is needed instead of charging at the first opportunity.

    Because solar refill is modelled, a deficit the midday sun will cover for free
    produces no shortfall — that is the case we must NOT grid-charge for. Shared verbatim
    by AutoController._decide and server._simulate_soc so the plan matches the live control.
    """
    SLOT_H  = 0.25
    rt      = (charge_eff * discharge_eff) or 1.0
    thresh  = import_now / rt + margin
    usable  = max(0.0, (start_soc - min_soc) / 100.0 * cap_kwh)
    cap_use = max(0.0, (100.0 - min_soc) / 100.0 * cap_kwh)
    shortfall  = 0.0
    first_dear = None
    for s in slots:
        solar_w = s.get('solar_w') or 0.0
        load_w  = s.get('load_w')  or 0.0
        imp     = s.get('import')
        net_kwh = (solar_w - load_w) / 1000.0 * SLOT_H
        if net_kwh >= 0:
            usable = min(cap_use, usable + net_kwh * charge_eff)   # surplus recharges free
        else:
            draw = -net_kwh / discharge_eff                        # stored-side kWh to cover it
            if usable >= draw:
                usable -= draw
            else:
                short  = draw - usable
                usable = 0.0
                if imp is not None and imp > thresh:               # dry during an expensive slot
                    shortfall += short
                    if first_dear is None:
                        first_dear = s['ts']
    return shortfall, first_dear


@dataclass
class _Cmd:
    mode:   str   # 'export_unlimited' | 'export_limited' | 'grid_charge' |
                  # 'arbit_discharge'  | 'hold_battery'
    detail: str   # human-readable summary for the log / UI


class AutoController:
    """
    Manages periodic decisions about inverter output limits and battery charging.
    Disabled by default — call enable() to start controlling the system.
    """

    # Force a full re-apply of all registers every Nth tick, so the controller
    # recovers if the inverter state drifts (e.g. manual change, reconnect). The
    # read-back-gated writes self-heal every tick on their own; this blind
    # re-assert only matters for registers that don't read back (e.g. 47247 forced
    # charge power), so it can be infrequent — keeping it low just floods the
    # single-client SDongle with redundant writes.
    _RESYNC_EVERY = 60  # ticks (60 × 15 s = 15 min)

    def __init__(self):
        self.enabled:         bool            = False
        self.last_action:     str             = '—'
        self.last_action_ts:  Optional[float] = None
        self.last_mode:       Optional[str]   = None  # last decision mode (e.g. 'export_limited')
        self._on_command:     Optional[Callable[[str, str, bool], None]] = None
        self._on_plan:        Optional[Callable[[list[dict]], None]] = None  # optimiser plan sink
        self._grid_charging:  bool            = False  # grid-charge commitment state
        self._gc_floor_price: Optional[float] = None   # cheapest import banked this charge
                                                       # episode; blocks re-charging at a
                                                       # dearer slot (reset by a PV surplus)
        self._export_curtailed: bool          = False  # zero-export hysteresis state
        self._opt_slot: Optional[int]         = None   # slot start the optimiser last planned
        self._opt_mode: int                   = optimizer.SC
        self._opt_plan: list[int]             = []
        self._last_soc:       Optional[float] = None   # last real SoC read (37760
                                                       # drops out on ~10% of polls)
        self._last_soc_ts:    Optional[float] = None   # time.time() of that reading —
                                                       # bounds how long it may be reused
        self._sc_surplus:     bool            = False  # debounced branch-5 state
        self._sc_streak:      int             = 0      # ticks disagreeing with it
        self._awake_idle:     bool            = False  # deficit branch idling at AWAKE_MIN_SOC
        self._chg_since:      Optional[float] = None   # time.time() a forced charge last drew power
        self._chg_warned:     bool            = False  # stall already logged this charge
        self._applied:        dict[int, int]  = {}     # addr → last value written
        self._tick:           int             = 0
        self._solar_fc:       list[dict]      = []     # latest Solcast forecast
        self._load_fc:        list[dict]      = []     # latest consumption forecast
        self.ev_locked:       bool            = False  # battery discharge currently blocked
        self.ev_lock_reason:  str             = ''      # human-readable reason for the UI
        self._ev_load_streak_on:  int             = 0   # consecutive ticks load > threshold
        self._ev_load_streak_off: int             = 0   # consecutive ticks load < release threshold
        self._ev_lock_changed_ts: float           = 0.0  # time.time() of the last lock state change
        self._readback: dict                      = {}   # this tick's poll, for _apply's read-back check
        self._applied_ts: dict[int, float]        = {}   # addr → time.time() it was last written
        self._forced_slot: Optional[int]          = None # 15-min slot the forced period was last renewed
        self._ev_cloud_charging:  Optional[bool]  = None  # latest FusionSolar cross-check signal

    def set_plan_callback(self, cb: Callable[[list[dict]], None]):
        """Called with [{ts_ms, mode ('sc'|'hold'|'charge'), soc}, ...] each time the
        optimiser re-plans (once per 15-min slot), first row = the current slot."""
        self._on_plan = cb

    def set_command_callback(self, cb: Callable[[str, str, bool], None]):
        self._on_command = cb

    def set_ev_charger_status(self, charging: Optional[bool]):
        """Latest 'is the EV charger drawing power' signal derived from the
        FusionSolar cloud poll (server._on_ev_charger_data — compares the
        charger's cumulative energy counter across polls). None means no
        charger configured or not enough data yet to tell. Cross-checked
        against the fast load-spike heuristic in _update_ev_lock(): used only
        to confirm an immediate lock or release an early false-positive, never
        as the sole trigger, since it updates at best every few minutes."""
        self._ev_cloud_charging = charging

    def _update_ev_lock(self, house_load: float) -> bool:
        """
        Decide whether the battery should be locked against discharge because
        the EV charger looks like it's drawing power. Combines two signals:

          • Fast load-spike heuristic (this tick's Modbus read): house_load
            above ev_lock_load_threshold_w() for _EV_LOCK_SUSTAIN_TICKS
            consecutive ticks (45 s) engages the lock; below threshold ×
            _EV_LOCK_RELEASE_FACTOR for the same span releases it. Reacts in
            under a minute but can't distinguish the EV from any other big
            load (oven, kettle, dryer).
          • FusionSolar cloud EV status (set_ev_charger_status(), polled
            every 5+ min): an explicit 'not charging' reading releases the
            lock immediately even if the load is still high — the spike
            wasn't the EV after all. An explicit 'charging' reading engages
            the lock immediately as a belt-and-braces confirmation. Absent/
            unconfigured (None) never engages or releases on its own — pure
            fallback to the heuristic.

        Updates self.ev_locked / self.ev_lock_reason and returns the new state.
        """
        threshold = ev_lock_load_threshold_w()
        release_threshold = threshold * _EV_LOCK_RELEASE_FACTOR

        if house_load > threshold:
            self._ev_load_streak_on += 1
            self._ev_load_streak_off = 0
        elif house_load < release_threshold:
            self._ev_load_streak_off += 1
            self._ev_load_streak_on = 0
        else:
            self._ev_load_streak_on = 0
            self._ev_load_streak_off = 0

        cloud_charging = self._ev_cloud_charging
        was_locked = self.ev_locked
        if time.time() - self._ev_lock_changed_ts < _EV_LOCK_MIN_HOLD_S:
            return self.ev_locked

        if not self.ev_locked:
            if self._ev_load_streak_on >= _EV_LOCK_SUSTAIN_TICKS:
                self.ev_locked = True
                self.ev_lock_reason = f'load {house_load:.0f} W sustained > {threshold:.0f} W'
            elif cloud_charging is True:
                self.ev_locked = True
                self.ev_lock_reason = 'FusionSolar reports EV charger active'
        else:
            # The cloud's "not charging" lags a session start by up to 5 min, so it
            # must not release the lock while the load is still EV-sized (2026-10-21:
            # released at 11 kW and the battery discharged 2.4 kW into the car).
            if cloud_charging is False and house_load <= threshold:
                self.ev_locked = False
                self.ev_lock_reason = ''
            elif self._ev_load_streak_off >= _EV_LOCK_SUSTAIN_TICKS:
                self.ev_locked = False
                self.ev_lock_reason = ''

        if self.ev_locked != was_locked:
            self._ev_lock_changed_ts = time.time()
        return self.ev_locked

    def set_solar_forecast(self, fc: list[dict]):
        """Latest Solcast forecast ([{ts_ms, pv_w}, ...], 30-min period_end UTC).
        Used by the hold branch to tell whether the sun will refill the battery
        before an upcoming price peak."""
        self._solar_fc = fc or []

    def set_consumption_forecast(self, fc: list[dict]):
        """Latest house-consumption forecast ([{ts_ms, w, ev_w}, ...], 15-min slots).
        Used by the grid-charge plan and the arbitrage reserve — both battery-energy
        decisions — so each record's 'w' is replaced by battery_load_w() here."""
        self._load_fc = [{**r, 'w': battery_load_w(r)} for r in (fc or [])]

    @staticmethod
    def _price_at(prices: list, ts_ms: int) -> Optional[float]:
        """Import price (DKK/kWh) of the slot covering ts_ms — the latest price
        record at or before it. Prices aren't assumed sorted."""
        best = None
        for p in prices:
            t = p.get('ts')
            if t is not None and t <= ts_ms and (best is None or t > best['ts']):
                best = p
        return best.get('import') if best else None

    def _solar_at(self, ts_ms: int) -> float:
        """Forecast PV (W) nearest ts_ms (nearest-slot, robust to start/end
        stamping). 0 when no forecast."""
        best, best_d = 0.0, None
        for r in self._solar_fc:
            t = r.get('ts_ms')
            if t is None:
                continue
            d = abs(t - ts_ms)
            if best_d is None or d < best_d:
                best_d, best = d, (r.get('pv_w') or 0.0)
        return best

    def _load_at(self, ts_ms: int) -> float:
        """Forecast house load (W) nearest ts_ms (nearest 15-min slot). 0 when no
        forecast — mirrors _solar_at so the grid-charge sim can pair PV against load."""
        best, best_d = 0.0, None
        for r in self._load_fc:
            t = r.get('ts_ms')
            w = r.get('w')
            if t is None or w is None:
                continue
            d = abs(t - ts_ms)
            if best_d is None or d < best_d:
                best_d, best = d, w
        return best

    def _optimizer_mode(self, now_ms: int, batt_soc: float, prices: list, data: dict) -> int:
        """Mode for the current 15-min slot from optimizer.plan(), re-planned once per
        slot (prev mode = what we're doing now, so switches are penalised)."""
        slot = now_ms // 900_000 * 900_000
        if slot == self._opt_slot:
            return self._opt_mode
        def price_at(t):
            best = None
            for p in prices:
                if p.get('ts') is not None and p['ts'] <= t and (best is None or p['ts'] > best['ts']):
                    best = p
            return (best['import'], best.get('export') or 0.0) if best else None
        slots = optimizer_slots(slot, plan_end_ms(prices, slot),
                                lambda t: self._solar_at((t // 1_800_000 + 1) * 1_800_000),
                                self._load_at, price_at)
        cap = data.get('batt_rated_capacity') or 5.0
        modes, socs = optimizer.plan(batt_soc, self._opt_mode, slots, cap * USABLE_CAP_FACTOR,
                                     optimizer_switch_penalty(),
                                     _PLAN_MIN_SOC, min(_GRID_CHARGE_W / 1000.0, cap * 0.5),
                                     _CHARGE_EFF, _DISCHARGE_EFF,
                                     return_soc=True, wear=battery_wear_dkk()) if self._load_fc else ([], [])
        self._opt_slot, self._opt_plan = slot, modes
        self._opt_mode = modes[0] if modes else optimizer.SC
        if self._on_plan and modes:
            # Persisted so the auto-mode view can show plan vs. what actually ran. A
            # CHARGE at a full pack is executed as HOLD (see _decide), so log it as such.
            rows, before = [], batt_soc
            for sl, m, s in zip(slots, modes, socs):
                if m == optimizer.CHARGE and before >= FULL_SOC:
                    m = optimizer.HOLD
                rows.append({'ts_ms': sl['ts'], 'mode': _PLAN_MODE_NAMES[m], 'soc': round(s, 1)})
                before = s
            try:
                self._on_plan(rows)
            except Exception as exc:   # a logging failure must never stop control
                log.warning('AutoCtrl: saving the plan failed — %s', exc)
        return self._opt_mode

    def _reserve_energy_kwh(self, from_ms: int, to_ms: int, export_now: float,
                            prices: list) -> float:
        """
        Energy (kWh) the battery should keep for upcoming self-consumption that is
        worth MORE than exporting now — the opportunity cost of a discharge-to-grid.

        For each future consumption slot in (from_ms, to_ms] whose IMPORT price
        exceeds export_now, the battery's best use is to cover that slot's net
        deficit (load − forecast solar) rather than export now and rebuy then. Sum
        those deficits. Slots cheaper than export_now are NOT reserved: their load
        is better covered by rebuying cheap (or exporting now and letting solar
        refill the pack), which is exactly the arbitrage we want to allow.

        Conservative simplifications: per-slot deficits are summed without modelling
        inter-slot solar recharge (over-reserves slightly, never under-reserves),
        and the window is the arbitrage horizon, so a price peak further out than
        ARBIT_HORIZON_H is left to solar to cover (true in summer; in winter the
        rebuy-floor check still guards the trade).
        """
        if not self._load_fc:
            return 0.0
        reserve = 0.0
        for r in self._load_fc:
            ts = r.get('ts_ms')
            w  = r.get('w')
            if ts is None or w is None or ts <= from_ms or ts > to_ms:
                continue
            imp = self._price_at(prices, ts)
            if imp is None or imp <= export_now:
                continue
            deficit_w = max(0.0, w - self._solar_at(ts))
            reserve += deficit_w / 1000.0 * 0.25   # 15-min slot → kWh
        return reserve

    def _expected_solar_kwh(self, from_ms: int, to_ms: int) -> float:
        """Forecast PV energy (kWh) over (from_ms, to_ms] from the latest solar
        forecast (30-min period_end records)."""
        if to_ms <= from_ms:
            return 0.0
        total = 0.0
        for r in self._solar_fc:
            ts = r.get('ts_ms')
            if ts is None or ts <= from_ms or ts > to_ms:
                continue
            total += (r.get('pv_w') or 0.0) / 1000.0 * 0.5  # 30-min slot → kWh
        return total

    def _expected_load_kwh(self, from_ms: int, to_ms: int) -> float:
        """Forecast house consumption (kWh) over (from_ms, to_ms] from the latest
        consumption forecast (15-min records)."""
        if to_ms <= from_ms:
            return 0.0
        total = 0.0
        for r in self._load_fc:
            ts = r.get('ts_ms')
            w  = r.get('w')
            if ts is None or w is None or ts <= from_ms or ts > to_ms:
                continue
            total += w / 1000.0 * 0.25   # 15-min slot → kWh
        return total

    # ── State-gated register writes ───────────────────────────────────────────

    def _night_charge_planned(self, now_ms: int) -> bool:
        """Whether a grid charge is planned at night (forecast PV < AWAKE_NIGHT_PV_W)
        within AWAKE_LOOKAHEAD_H — the case where a sleeping battery would ignore it.
        Optimiser: read from its current plan. Rule-based grid charging has no
        schedule to look at, so with it on this is always True (keep the pack awake);
        with neither on, nothing will grid-charge and the pack may drain fully."""
        if not optimizer_enabled():
            return grid_charge_enabled()
        if self._opt_slot is None:
            return False
        end_ms = now_ms + AWAKE_LOOKAHEAD_H * 3_600_000
        for i, m in enumerate(self._opt_plan):
            t = self._opt_slot + i * 900_000
            if t > end_ms:
                break
            if (m == optimizer.CHARGE and t + 900_000 > now_ms
                    and self._solar_at((t // 1_800_000 + 1) * 1_800_000) < AWAKE_NIGHT_PV_W):
                return True
        return False

    def _charge_stall_note(self, batt_w: float, batt_soc: float) -> str:
        """Call on every tick a forced grid charge is commanded, BEFORE setting
        _grid_charging. Returns '' while the battery responds, or a note for the
        command detail once it has drawn < CHARGE_RESPONSE_W for CHARGE_STALL_S (a
        sleeping battery — see AWAKE_MIN_SOC). Logged as a warning once per stall."""
        now = time.time()
        if not self._grid_charging or self._chg_since is None:
            self._chg_since, self._chg_warned = now, False   # a new charge block
        if batt_w >= CHARGE_RESPONSE_W or batt_soc >= FULL_SOC:
            self._chg_since, self._chg_warned = now, False
            return ''
        stalled_s = now - self._chg_since
        if stalled_s < CHARGE_STALL_S:
            return ''
        if not self._chg_warned:
            self._chg_warned = True
            log.warning('AutoCtrl: forced grid charge NOT responding — battery at %.0f W for '
                        '%.0f min at SoC %.0f%% (asleep?)', batt_w, stalled_s / 60, batt_soc)
        return (f' — NOT CHARGING: battery {batt_w:.0f} W for {stalled_s / 60:.0f} min '
                f'(battery asleep?)')

    def _forced(self, cmd: int, label: str) -> list[tuple]:
        """_apply() registers that start a forced charge (1) or discharge (2): duration
        mode, a _FORCED_PERIOD_MIN period, then the command. Re-sent once per 15-min
        slot so the period never runs out while the plan keeps forcing."""
        slot = int(time.time() // 900)
        if slot != self._forced_slot:
            self._forced_slot = slot
            self._applied.pop(47083, None)
            self._applied.pop(47100, None)
        return [(16, 47246, 0, 'AutoCtrl: forced setting mode=duration'),
                (16, 47083, _FORCED_PERIOD_MIN, f'AutoCtrl: forced period {_FORCED_PERIOD_MIN} min'),
                (16, 47100, cmd, label)]

    def _apply(self, worker, regs: list[tuple]):
        """
        Write only the registers whose value changed since the last applied state.

        `regs` is an ordered list of (width, address, value, description) tuples
        (width is 16 or 32).  Order is preserved for changed registers so that
        sequencing constraints (e.g. set forced mode before issuing the forced
        command, clear the command before leaving forced mode) still hold.
        """
        for width, addr, val, desc in regs:
            # Read-back check: the inverter can drop a forced command (reconnect,
            # firmware restart) while our cache says it was sent — observed
            # 2026-10-16: mode "charging", 47100 read back 0, battery idle. A
            # mismatch forces a re-send (the worker's write guard caps it at once per
            # 5 min). Only a poll taken after our last write can show a drop (polls
            # ~46 s apart, ticks 15 s). Checked for every register before any write,
            # so a mode mismatch can't clear a power setpoint sent earlier in this call.
            rb_key = _READBACK_KEYS.get(addr)
            rb = self._readback.get(rb_key) if rb_key else None
            # +30 s: a poll already running when the write was queued ends after it
            # but read the registers before the write went out.
            fresh = (self._readback.get('_timestamp') or 0) > self._applied_ts.get(addr, 0.0) + 30.0
            if rb is not None and fresh and int(round(rb)) != val:
                self._applied.pop(addr, None)
                if addr in (47086, 47100):
                    self._applied.pop(47247, None)   # forcible charge/discharge power and the
                    self._applied.pop(47249, None)   # period reset with the mode — re-send them
                    self._applied.pop(47083, None)
        for width, addr, val, desc in regs:
            if self._applied.get(addr) == val:
                continue
            if width == 32:
                worker.write_u32(addr, val, desc)
            else:
                worker.write_u16(addr, val, desc)
            self._applied[addr] = val
            self._applied_ts[addr] = time.time()

    def _set_export_limit(self, worker, zero_export: bool, data: dict):
        """
        Grid export limitation via Active Power Control (register 47415).

        zero_export=True  → mode 5 ("zero-power grid connection" = FusionSolar's
          "Zero Export Limitation"). The inverter covers the load from PV + battery
          and never exports: it refuses to discharge the battery to grid and curtails
          any PV surplus beyond what the battery + load absorb. The user verified this
          mode does exactly the right thing on this firmware by setting it manually in
          FusionSolar — so we set the same register here. (Earlier we used mode 6 +
          47416=0 on the assumption mode 5 might not be honoured; it is, and mode 5 is
          simpler — no feed-in cap register needed.)
        zero_export=False → mode 0 ("unlimited"): normal operation. Required so
          grid charge and arbitrage discharge can use the grid, and so surplus PV
          can export at a good price.

        DRIVEN OFF THE LIVE READ-BACK (47415 is polled) WHEN IT READS BACK, else
        the optimistic _applied cache. When the inverter reports its mode we compare
        and re-issue the write every tick until it confirms, then stop — self-healing
        without flooding. But on firmware where 47415 does NOT read back
        (active_power_mode polls as None, logged 'apc=?'), `None != target` is always
        true, so the old code re-wrote it EVERY tick forever — flooding the
        single-client SDongle. In that case fall back to the optimistic _apply cache:
        write once, then re-assert only on the periodic resync.
        """
        # EV green charging: never force zero-export — Huawei's charger refuses
        # "PV power preferred" while the inverter is at mode 5 ("output power
        # limited to 0.0 kW") and can't see surplus to soak. Hold mode 0 so the
        # feature works; the negative-export branch still force-charges the
        # battery, it just doesn't curtail the residual (accepted trade-off).
        if zero_export and ev_green_charging():
            zero_export = False

        # Record the commanded state so the negative-export decision can apply
        # hysteresis (every branch calls this exactly once per tick, so it always
        # reflects reality).
        self._export_curtailed = zero_export

        target = _EXPORT_LIMIT_MODE_ZERO if zero_export else _EXPORT_LIMIT_MODE_UNLIMITED
        label  = 'zero export limitation' if zero_export else 'unlimited'
        desc   = f'AutoCtrl: active power ctrl mode={target} ({label})'

        cur_mode = data.get('active_power_mode')
        cur_mode = int(round(cur_mode)) if cur_mode is not None else None

        if cur_mode is None:
            # 47415 doesn't read back — write once and let the resync re-assert,
            # never blindly every tick.
            self._apply(worker, [(16, 47415, target, desc)])
        else:
            if cur_mode != target:
                worker.write_u16(47415, target, desc)
            # Keep the cache coherent so a resync clear won't needlessly re-write a
            # register the inverter already confirms is correct.
            self._applied[47415] = target

    def _charge_from_surplus(self, worker, surplus_w: float, batt_soc: float,
                             grid_w=None, batt_w=None) -> str:
        """
        Force-charge the battery from the PV surplus (never from grid), or idle it
        when full / when there is no surplus. Returns a human-readable detail string.

        This is the near-full replacement for native self-consumption during a
        SURPLUS. In forced-charge mode (47086=1, 47100=1) the battery physically
        cannot discharge to grid. (The "mode 4 dumps a near-full battery to grid"
        this originally guarded against — observed SoC 97 %, batt −2500 W to grid,
        at a negative price — was really the 47086=4 fully-fed-to-grid enum bug;
        kept because mode 2's near-full behaviour is unverified.) Forcing a charge
        preserves the stored energy for
        the evening import peak / a high export price, while still letting the battery
        soak up surplus it has room for. Excess PV beyond the battery's max charge
        rate exports normally, or is curtailed by the export-limit overlay when the
        export price is negative.

        Charge power is sized from METER FEEDBACK, not the computed pv−load surplus:
        the surplus actually reaching the grid tie is (current battery charge) −
        (current net import) = ``batt_w − grid_w`` (grid_w > 0 = importing). The raw
        PV/load reads glitch badly on this SDongle — adjacent polls swung PV
        1.6↔6.2 kW — and an open-loop pv−load surplus let a single glitched spike
        command a 2500 W force-charge that then stuck, pulling ~1957 W from the grid
        at 1.21 DKK/kWh while the real surplus was ~540 W. The battery + meter
        readings are physical and can't be inflated by a bad PV read, so sizing off
        them can never command more charge than the real surplus. It's also a
        deadbeat loop — grid settles to ≈0 in one tick regardless of the current
        setpoint. Falls back to the computed surplus only when a meter read is
        missing. Quantised to 100 W to damp jitter.

        47247 (forcible charge power) does NOT read back, so a dropped write can't be
        detected; the state-gated cache would then mark a stale HIGH setpoint as
        applied and leave the battery stuck importing (the failure above). So the
        setpoint is re-asserted EVERY tick, bypassing the cache — the same
        self-healing pattern used for 47249 in the arbitrage branch — rather than
        gated through _apply.
        """
        if grid_w is not None and batt_w is not None:
            real_surplus = batt_w - grid_w   # batt_w > 0 charging, grid_w > 0 importing
        else:
            real_surplus = surplus_w
        if batt_soc < _FORCE_CHARGE_SOC_MAX and real_surplus > 100:
            charge_w = min(int(round(real_surplus / 100.0)) * 100, _BATT_MAX_CHARGE_W)
            charge_w = max(charge_w, 0)
            self._apply(worker, [
                (16, 47087, 0, 'AutoCtrl: grid charge OFF'),
                (16, 47086, 1, 'AutoCtrl: mode=forced'),
            ])
            worker.write_u32(47247, charge_w, f'AutoCtrl: forced charge power {charge_w} W')
            self._applied[47247] = charge_w
            self._apply(worker, [
                *self._forced(1, 'AutoCtrl: force CHARGE'),
            ])
            return f'charging {charge_w} W from surplus'
        self._apply(worker, [
            (16, 47087, 0, 'AutoCtrl: grid charge OFF'),
            (16, 47086, 1, 'AutoCtrl: mode=forced'),
            (16, 47100, 0, 'AutoCtrl: force IDLE'),
        ])
        reason = 'full' if batt_soc >= _FORCE_CHARGE_SOC_MAX else 'no surplus'
        return f'idle ({reason})'

    def _absorb_surplus(self, worker, surplus_w: float, batt_soc: float, data: dict,
                        zero_export: bool, grid_w=None, batt_w=None) -> str:
        """
        Store a PV surplus in the battery, choosing HOW based on SoC.

        Below _NATIVE_SC_SOC_MAX: hand off to Huawei's native Maximum
        Self-Consumption (47086=2). It's a sub-second hardware control loop, so it
        charges from 100% of the instantaneous surplus up to the battery's physical
        rate with none of the forced-charge path's 15 s deadbeat lag or 100 W
        quantisation — this is the "free-running on the surplus" behaviour. The
        forced command is cleared, so the battery physically can't be commanded to
        discharge here either.

        At/above _NATIVE_SC_SOC_MAX: fall back to the meter-fed forced charge, which
        cannot discharge to grid — belt-and-braces while mode 2's near-full
        behaviour is unverified (see NATIVE_SC_SOC_MAX).

        The export-limit overlay is the caller's policy: zero_export=True curtails
        excess PV (negative price), False lets it export (good price).
        """
        self._set_export_limit(worker, zero_export, data)
        if batt_soc < _NATIVE_SC_SOC_MAX:
            # Native self-consumption — identical register writes to the deficit
            # path; the hardware decides charge vs. discharge from the live
            # PV/load balance.
            self._set_self_consumption(worker, data)
            return (f'self-consumption (mode 2, charges from surplus up to '
                    f'{_BATT_MAX_CHARGE_W} W)')
        return self._charge_from_surplus(worker, surplus_w, batt_soc, grid_w, batt_w)

    def _set_self_consumption(self, worker, data: dict):
        """
        Put the battery in true max self-consumption: cover the house load from the
        battery natively (no fixed power setpoint), targeting grid ≈ 0. Grid charge
        is held OFF (no import to charge) and any forced command is cleared (so a
        stuck force-discharge can't dump the battery to grid — the real cause of the
        earlier −2500 W "dump").

        DRIVEN OFF THE LIVE READ-BACK (47086/47087/47100 are polled), NOT the
        optimistic _applied cache. The SDongle drops writes intermittently; the cache
        would mark a failed write done and leave a stale state active — exactly what
        let self-consumption keep grid-charging at +2200 W into a 3.6 DKK peak (the
        grid-charge-disable write had dropped). Comparing against the polled value we
        re-issue only what's wrong, every tick, until the inverter confirms — at most
        a few writes, self-healing, no flooding.

        47087=0 grid charge OFF (no import to charge), 47100=0 clear any forced
        command, 47086=2 max self-consumption (StorageWorkingModesC — NOT 4, which
        is "fully fed to grid" and dumps the battery to grid at any SoC when the
        export cap is lifted; see the module docstring's register notes).
        """
        # Keep the optimistic _apply cache (used by the forced branches, which share
        # these registers) coherent with the intended state, so a later forced branch
        # never skips a write believing the register is still forced.
        # 47247 (forcible CHARGE power) and 47249 (forcible DISCHARGE power) are
        # cleared from cache so that re-entering a forced charge/discharge always
        # sends a fresh write — the inverter resets both to internal defaults
        # (~1634 W discharge observed) when leaving forced mode, and without this the
        # cache would suppress the 2500 W re-write, capping the rate.
        self._applied[47087] = 0
        self._applied[47100] = 0
        self._applied[47086] = 2
        self._applied.pop(47247, None)
        self._applied.pop(47249, None)

        gce = data.get('grid_charge_enable')
        if gce is not None and int(round(gce)) != 0:
            worker.write_u16(47087, 0, 'AutoCtrl: grid charge OFF')
        fm = data.get('batt_forced_mode')
        if fm is not None and int(round(fm)) != 0:
            worker.write_u16(47100, 0, 'AutoCtrl: clear forced command')
        wm = data.get('batt_working_mode')
        if wm is not None and int(round(wm)) != 2:
            worker.write_u16(47086, 2, 'AutoCtrl: mode=max self-consumption')

    def _ensure_power_limits(self, worker, data: dict, block_discharge: bool = False):
        """
        Keep the battery's max charge / max discharge power (47075 / 47077) at the
        full rate — or the discharge limit at 0 W while `block_discharge`. These are GLOBAL limits that cap the battery in every mode — a low
        max-discharge-power pins native self-consumption to a trickle (observed:
        −400 W discharge while the deficit was 600 W, ~215 W imported). The forced
        branches used to set them only when forcing; asserting them here makes them
        right in self-consumption too.

        The 0 W limit is what makes a hold hold: forced mode with no command
        (47086=1, 47100=0, "force IDLE") does NOT stop discharge — the inverter then
        self-consumes. 2026-10-20..12-19 the battery followed the house load through
        nearly every hold, and fed the EV at 2.5 kW through the EV lock, until empty.
        With 47077=0 (Aug-Oct) it stayed at 0 W against an 11 kW load and still charged.

        Read-back driven where the SDongle exposes the registers (re-issue only when
        the polled value is wrong); optimistic fallback (state-gated _apply) when they
        don't read back, so they're still set at least once per resync.
        """
        for addr, key, target in (
            (47075, 'max_charge_power',    _BATT_MAX_CHARGE_W),
            (47077, 'max_discharge_power', 0 if block_discharge else _BATT_MAX_DISCHARGE_W),
        ):
            cur = data.get(key)
            if cur is None:
                self._apply(worker, [(32, addr, target, f'AutoCtrl: {key}={target} W')])
            elif int(round(cur)) != target:
                worker.write_u32(addr, target, f'AutoCtrl: {key}={target} W')
                self._applied[addr] = target

    # ── Public control ────────────────────────────────────────────────────────

    def enable(self, worker, prices: list, last_data: dict):
        self.enabled = True
        self._applied.clear()  # force a full re-apply on the first decision
        log.info('AutoCtrl: enabled')
        if worker and worker.is_alive() and prices and last_data:
            cmd = self._decide(worker, prices, last_data)
            if cmd:
                self._record(cmd)

    def disable(self, worker):
        self.enabled = False
        self._grid_charging = False
        self._sc_surplus = False
        self._sc_streak = 0
        self.ev_locked = False
        self.ev_lock_reason = ''
        self._ev_load_streak_on = 0
        self._ev_load_streak_off = 0
        self._applied.clear()
        log.info('AutoCtrl: disabled — restoring defaults')
        if worker and worker.is_alive():
            self._restore_defaults(worker)

    # ── Async evaluation loop ─────────────────────────────────────────────────

    async def run(self, get_worker, get_prices, get_last_data):
        await asyncio.sleep(15)  # let startup settle before first tick
        while True:
            await asyncio.sleep(_EVAL_INTERVAL_S)
            if not self.enabled:
                continue
            try:
                worker    = get_worker()
                prices    = get_prices()
                last_data = get_last_data()
                if worker and worker.is_alive() and prices and last_data:
                    cmd = self._decide(worker, prices, last_data)
                    if cmd:
                        self._record(cmd)
            except Exception as exc:
                log.error('AutoController error: %s', exc)

    # ── Internal ──────────────────────────────────────────────────────────────

    def _restore_defaults(self, worker):
        worker.write_u16(47100, 0, 'AutoCtrl OFF: stop forced mode')
        worker.write_u16(47087, 0, 'AutoCtrl OFF: disable grid charge')
        worker.write_u16(47086, 2, 'AutoCtrl OFF: mode=max self-consumption')
        worker.write_u16(47415, _EXPORT_LIMIT_MODE_UNLIMITED,
                         'AutoCtrl OFF: export limit unlimited')
        worker.write_u32(47077, _BATT_MAX_DISCHARGE_W, 'AutoCtrl OFF: allow full discharge')

    def _record(self, cmd: _Cmd):
        # Compare BEFORE overwriting last_mode below. `changed` tells the caller
        # whether this is a real state transition — the command-history table/
        # chart is a STEPPED series ("each command is the start of an interval",
        # per openAutoChart()'s own framing), so re-persisting the same mode
        # every 15 s tick forever was pure write amplification: 99%+ of rows in
        # the live DB turned out to be a mode repeating its immediately-preceding
        # value. The live dashboard numbers (last_action) still update every
        # tick regardless — only the DB write / history-chart point is gated.
        changed = cmd.mode != self.last_mode
        self.last_action    = cmd.detail
        self.last_mode      = cmd.mode
        self.last_action_ts = time.time()
        log.info('AutoCtrl: %s', cmd.detail)
        if self._on_command:
            self._on_command(cmd.mode, cmd.detail, changed)

    def _decide(self, worker, prices: list, data: dict) -> Optional[_Cmd]:
        """Pick and apply this tick's mode, then set the power limits to match it."""
        cmd = self._decide_mode(worker, prices, data)
        if cmd:
            # Discharge is blocked while holding and whenever the EV lock is on. Checked
            # against the read-back every tick, so a lost "back to 2500 W" write (which
            # left the battery stuck at 0 W on 2026-10-16) is re-sent until it lands.
            self._ensure_power_limits(worker, data,
                                      block_discharge=cmd.mode == 'hold_battery' or self.ev_locked)
        return cmd

    def _decide_mode(self, worker, prices: list, data: dict) -> Optional[_Cmd]:
        self._readback = data
        now_ms = int(time.time() * 1000)

        cur_price = None
        for p in reversed(prices):
            if p['ts'] <= now_ms:
                cur_price = p
                break
        if cur_price is None:
            return None

        export_dkk = cur_price.get('export') or 0.0
        import_dkk = cur_price.get('import') or 0.0
        pv_w       = data.get('pv_power') or 0.0
        # house_load is validated and hold-filled at the read layer (sanitize.py):
        # negative skew samples are dropped and a fresh last-good value is
        # substituted. If it is STILL absent (no good reading for 90 s), skip the
        # tick — the old `or 0` fallback turned "unknown" into "load 0 W", which
        # manufactured a fake PV surplus and flipped the self-consumption branch.
        house_load = data.get('house_load')
        if house_load is None:
            log.info('AutoCtrl: no house_load reading — skipping tick')
            return None
        house_load = max(0.0, house_load)
        # SoC register 37760 sits in its own read batch and drops out on ~10% of
        # polls. A literal default here (the old `or 50.0`) fed fake data into real
        # decisions — arbitrage discharge fired at an actual SoC of 5% and grid
        # charge at an actual 100% (both refused by the BMS, but wrong branches).
        # Carry the last real reading instead — but only while it's fresh enough to
        # trust (_SOC_STALE_AFTER_S). Before the first one, or once it's gone stale,
        # skip the tick rather than deciding off a reading that could by now be
        # hours old (a real multi-hour register dropout on 2026-09-09 showed this
        # carry-forward previously had no expiry at all).
        batt_soc = data.get('batt_soc')
        if batt_soc is None:
            stale = (self._last_soc is None or self._last_soc_ts is None
                     or (time.time() - self._last_soc_ts) > _SOC_STALE_AFTER_S)
            if stale:
                log.info('AutoCtrl: no SoC reading (%s) — skipping tick',
                         'never had one' if self._last_soc is None
                         else f'last one is {time.time() - self._last_soc_ts:.0f}s old')
                return None
            batt_soc = self._last_soc
        else:
            self._last_soc = batt_soc
            self._last_soc_ts = time.time()
        grid_w     = data.get('meter_active_power') or 0.0  # +import / -export
        batt_w     = data.get('batt_power') or 0.0           # +charge / -discharge

        # EV discharge lock — evaluated every tick so the state (and dashboard badge)
        # stay current even on ticks where it doesn't change which branch fires below.
        if ev_lock_enabled():
            ev_lock_active = self._update_ev_lock(house_load)
        else:
            if self.ev_locked or self._ev_load_streak_on or self._ev_load_streak_off:
                self.ev_locked = False
                self.ev_lock_reason = ''
                self._ev_load_streak_on = 0
                self._ev_load_streak_off = 0
            ev_lock_active = False

        # Active price slot in Danish local time — lets us verify the controller is
        # matching the correct hour (now_ms and price ts are both UTC epoch ms).
        try:
            slot_dt = datetime.fromtimestamp(cur_price['ts'] / 1000, _TZ_LOCAL)
            slot_lbl = slot_dt.strftime('%a %H:%M')
        except Exception:
            slot_lbl = '?'

        # Live Active Power Control read-back (47415 mode + 47416 feed cap) — confirms
        # whether the inverter actually accepted the export-limit write (mode 6,
        # feed 0 W = limiting). apc=6/feed=0 while still exporting → firmware ignores
        # it; apc unchanged → write rejected.
        apc_mode = data.get('active_power_mode')
        apc_lbl  = f'{int(apc_mode)}' if apc_mode is not None else '?'
        feed_w   = data.get('max_feed_grid_w')
        feed_lbl = f'{feed_w:.0f}' if feed_w is not None else '?'
        # Max discharge limit read-back — if this is low (e.g. 400 W) it caps native
        # self-consumption no matter what; '?' means the SDongle won't read it back.
        dis_lim  = data.get('max_discharge_power')
        dis_lbl  = f'{dis_lim:.0f}' if dis_lim is not None else '?'

        log.info(
            'AutoCtrl: slot=%s  import=%.3f  export=%.3f  PV=%.0fW  grid=%+.0fW  load=%.0fW  SoC=%.1f%%  batt=%+.0fW  apc=%s  feed=%sW  disLim=%sW  evLock=%s',
            slot_lbl, import_dkk, export_dkk, pv_w, grid_w, house_load, batt_soc, batt_w, apc_lbl, feed_lbl, dis_lbl,
            f'{self.ev_lock_reason}' if ev_lock_active else 'off',
        )

        # Periodically clear the applied-state cache so the next _apply() re-asserts
        # every register, recovering from any external drift in the inverter state.
        self._tick += 1
        if self._tick % self._RESYNC_EVERY == 0:
            self._applied.clear()

        # Grid export limitation (47415) is decided PER BRANCH below, each calling
        # _set_export_limit exactly once before returning — so at most one export
        # write per tick (no flooding) and each regime controls its own policy:
        # cap feed-in to 0 W when we must not export (negative price, or a
        # self-consumption deficit where nothing should be sold), lift it when we
        # want to export (arbitrage, surplus PV at a good price).

        # Future price slots sorted ascending
        future_prices = sorted(
            (p for p in prices if p['ts'] > now_ms),
            key=lambda p: p['ts'],
        )

        def _window(hours: int) -> list:
            cutoff = now_ms + hours * 3_600_000
            return [p for p in future_prices if p['ts'] <= cutoff]

        surplus_w = pv_w - house_load  # + = solar exceeds load
        # A PV surplus marks a fresh cheap/solar episode: clear the grid-charge price
        # floor so tomorrow's charging isn't blocked by today's cheapest banked price.
        if surplus_w > 0:
            self._gc_floor_price = None

        # ── 1. Negative export → force-charge from the SURPLUS only ───────────
        # At a negative export price we must not feed the grid. The export-limit
        # overlay above curtails surplus PV beyond the battery, and here we force a
        # charge so the battery soaks up what it can and can never discharge to grid.
        # Charge power tracks the surplus (never imports); full / no surplus → idle.
        # Asymmetric hysteresis: curtail the instant export < 0, but once curtailing
        # keep curtailing until the price is clearly positive (> RESUME) so a price
        # hovering around 0 can't flip the export limit every slot.
        neg_thresh = _EXPORT_RESUME_DKK if self._export_curtailed else _NEGATIVE_EXPORT_DKK
        if export_dkk < neg_thresh:
            self._grid_charging = False
            # zero_export=True: self-consumption charges from the surplus, the export cap
            # curtails anything beyond the battery's rate so nothing is sold at a negative price.
            batt_detail = self._absorb_surplus(worker, surplus_w, batt_soc, data, True,
                                               grid_w, batt_w)
            detail = (f'Negative export {export_dkk:.3f} DKK — battery {batt_detail} '
                      f'(SoC {batt_soc:.0f}%, PV {pv_w:.0f} W, load {house_load:.0f} W)')
            return _Cmd(mode='export_limited', detail=detail)

        # ── 2a. Optimiser (Settings → Auto controller) ────────────────────────
        # Replaces the grid-charge and hold rules below with a DP plan over the
        # forecast horizon (optimizer.py). Planned once per 15-min slot so the mode
        # is stable within a slot; negative export (above) and the EV lock still win.
        use_rules = not optimizer_enabled()
        if not use_rules:
            mode = self._optimizer_mode(now_ms, batt_soc, prices, data)
            if mode == optimizer.CHARGE and batt_soc >= FULL_SOC:
                mode = optimizer.HOLD
            if mode == optimizer.CHARGE and not ev_lock_active:
                stall = self._charge_stall_note(batt_w, batt_soc)
                self._grid_charging = True
                self._set_export_limit(worker, False, data)
                self._apply(worker, [
                    (16, 47087, 1,              _GRID_CHARGE_ON),
                    (16, 47086, 1,              'AutoCtrl: mode=forced'),
                    (32, 47247, _GRID_CHARGE_W, f'AutoCtrl: forced charge power {_GRID_CHARGE_W} W'),
                    *self._forced(1, 'AutoCtrl: force CHARGE'),
                ])
                return _Cmd(mode='grid_charge', detail=(
                    f'Optimiser: charging {_GRID_CHARGE_W} W now at {import_dkk:.3f} DKK '
                    f'(SoC {batt_soc:.0f}%) — cheapest plan over the forecast horizon{stall}'))
            self._grid_charging = False
            if mode == optimizer.HOLD:
                self._set_export_limit(worker, False, data)
                self._apply(worker, [
                    (16, 47087, 0, 'AutoCtrl: grid charge OFF'),
                    (16, 47086, 1, 'AutoCtrl: mode=forced'),
                    (16, 47100, 0, 'AutoCtrl: force IDLE'),
                ])
                return _Cmd(mode='hold_battery', detail=(
                    f'Optimiser: holding battery at {batt_soc:.0f}% (now {import_dkk:.3f} DKK) — '
                    f'stored energy is worth more later'))

        # ── 2. Grid charge: bank cheap energy to cover a coming expensive deficit ──
        # Forward-simulate the pack over the charge horizon under self-consumption
        # (plan_grid_charge_shortfall). If the house would run the battery dry during
        # slots priced above the loss-adjusted cost of charging NOW, pre-charge that
        # shortfall — cheap energy banked against the expensive evening/overnight import,
        # sized to just meet the house until solar surplus returns, up to 100 % SoC.
        # Solar refill is modelled, so a deficit the midday sun covers for free yields no
        # shortfall (that is the case we must NOT import for). Forced charge so
        # self-consumption can't discharge it back out before the peak.
        charge_window = _window(_CHARGE_HORIZON_H)
        cap_kwh = data.get('batt_rated_capacity') or 5.0
        if not use_rules:
            pass
        elif not grid_charge_enabled():
            self._grid_charging = False
        elif charge_window and batt_soc < _GRID_CHARGE_TARGET_MAX and cap_kwh > 0:
            step   = 15 * 60 * 1000
            end_ms = now_ms + _CHARGE_HORIZON_H * 3_600_000
            gc_slots = [
                {'ts': t, 'import': self._price_at(prices, t),
                 'solar_w': self._solar_at(t), 'load_w': self._load_at(t)}
                for t in range((now_ms // step + 1) * step, end_ms + 1, step)
            ]
            shortfall_kwh, first_dear_ts = plan_grid_charge_shortfall(
                gc_slots, batt_soc, cap_kwh, _PLAN_MIN_SOC, import_dkk, _CHARGE_MARGIN_DKK,
                _CHARGE_EFF, _DISCHARGE_EFF,
            )
            target_soc = min(_GRID_CHARGE_TARGET_MAX, batt_soc + shortfall_kwh / cap_kwh * 100.0)
            # Charge at the cheapest slot BEFORE the energy is needed: only fire when now
            # is within margin of the cheapest import up to the first uncovered slot, so a
            # cheaper pre-peak slot later isn't pre-empted by importing now.
            pre = [p['import'] for p in charge_window
                   if p.get('import') is not None
                   and (first_dear_ts is None or p['ts'] < first_dear_ts)]
            price_ok = (not pre) or import_dkk <= min(pre) + _CHARGE_MARGIN_DKK
            # Charge as ONE block, not a picket fence. `want` says the pack still needs
            # banking; then either we're mid-block (commitment — finish it, ignoring a
            # small price bump) or we may START one — but only at a cheap slot (price_ok)
            # that isn't dearer than the cheapest we've already banked this episode
            # (_gc_floor_price + margin). The floor stops the plan re-buying at the
            # evening peak every time the pack discharges a few %; it resets on a PV
            # surplus above. Without it, an overnight deficit larger than the pack pins
            # the target to 100 % and the pack sawtooths against every discharge.
            want = shortfall_kwh > _GRID_CHARGE_MIN_KWH and batt_soc < target_soc
            not_dearer = self._gc_floor_price is None or \
                import_dkk <= self._gc_floor_price + _CHARGE_MARGIN_DKK
            room = batt_soc < _GRID_CHARGE_TARGET_MAX - _GRID_CHARGE_RESTART_GAP
            if want and (self._grid_charging or (price_ok and not_dearer and room)):
                stall = self._charge_stall_note(batt_w, batt_soc)
                self._grid_charging = True
                self._gc_floor_price = (import_dkk if self._gc_floor_price is None
                                        else min(self._gc_floor_price, import_dkk))
                self._set_export_limit(worker, False, data)   # grid used freely
                self._apply(worker, [
                    (16, 47087, 1,              _GRID_CHARGE_ON),
                    (16, 47086, 1,              'AutoCtrl: mode=forced'),
                    (32, 47247, _GRID_CHARGE_W, f'AutoCtrl: forced charge power {_GRID_CHARGE_W} W'),
                    *self._forced(1, 'AutoCtrl: force CHARGE'),
                ])
                detail = (f'Grid charging {_GRID_CHARGE_W} W to {target_soc:.0f}% — '
                          f'{shortfall_kwh:.1f} kWh deficit ahead priced over '
                          f'{import_dkk:.3f} DKK (SoC {batt_soc:.0f}%){stall}')
                return _Cmd(mode='grid_charge', detail=detail)
            self._grid_charging = False
            if want and not (price_ok and not_dearer):
                log.info('AutoCtrl: grid-charge deferred — %.1f kWh deficit ahead but now '
                         '%.3f DKK not cheap enough (min-ahead %.3f, floor %s, SoC %.0f%%)',
                         shortfall_kwh, import_dkk, (min(pre) if pre else 0.0),
                         f'{self._gc_floor_price:.3f}' if self._gc_floor_price else 'none',
                         batt_soc)

        # ── 3. Hold battery for an upcoming peak (deficit only) ───────────────
        # When the house draws from the battery (no surplus) and a much more
        # expensive slot is coming, force-idle so the cheap current load is met by
        # grid import and the battery is saved for the peak. Gated on a deficit —
        # during a surplus the battery should keep charging via self-consumption instead.
        hold_window = _window(_HOLD_HORIZON_H)
        if (use_rules
                and surplus_w < 0
                and hold_window
                and import_dkk < _MAX_HOLD_IMPORT_DKK
                and batt_soc > _MIN_SOC_HOLD):
            peak_p       = max(hold_window, key=lambda p: p['import'])
            max_upcoming = peak_p['import']
            # Solar-aware suppression: if enough PV is forecast before the peak to
            # recharge the pack, don't hoard — discharge now and let the sun refill
            # the battery before the expensive slot. (Refilled charge is free; the
            # cheap import we'd otherwise pay overnight is pure loss.)
            cap_kwh   = data.get('batt_rated_capacity') or 5.0
            solar_kwh = self._expected_solar_kwh(now_ms, peak_p['ts'])
            solar_will_refill = solar_kwh >= cap_kwh * _HOLD_SOLAR_REFILL_FACTOR
            if max_upcoming > import_dkk + _HOLD_DELTA_DKK and not solar_will_refill:
                self._grid_charging = False
                self._set_export_limit(worker, False, data)   # battery idle, no export
                self._apply(worker, [
                    (16, 47087, 0, 'AutoCtrl: grid charge OFF'),
                    (16, 47086, 1, 'AutoCtrl: mode=forced'),
                    (16, 47100, 0, 'AutoCtrl: force IDLE'),
                ])
                detail = (f'Holding battery: peak {max_upcoming:.3f} DKK in ≤{_HOLD_HORIZON_H}h '
                          f'(now {import_dkk:.3f} DKK, SoC {batt_soc:.0f}%, '
                          f'solar before peak {solar_kwh:.1f}/{cap_kwh:.1f} kWh)')
                return _Cmd(mode='hold_battery', detail=detail)
            if max_upcoming > import_dkk + _HOLD_DELTA_DKK and solar_will_refill:
                log.info(
                    'AutoCtrl: hold suppressed — %.1f kWh PV forecast before peak '
                    '%.3f DKK refills the %.1f kWh pack; discharging instead',
                    solar_kwh, max_upcoming, cap_kwh,
                )

        # ── 4. Export arbitrage: sell stored energy high — the BUSINESS CASE ──
        # A discharge to grid only makes sense if it beats the best alternative use
        # of that same stored kWh: self-consuming it at the most expensive upcoming
        # slot (which would otherwise be imported). So the bar is the OPPORTUNITY
        # COST — the max import price over the look-ahead window — not the cheapest
        # future import. Because import > export for a given hour, comparing against
        # the cheapest rebuy (the old gate) let the pack dump into an evening peak
        # and then re-import the house load at an even higher price — a guaranteed
        # loss (observed 2026-07-01: sold ~3 kWh at ~1.6 while the 21–22h load
        # imported at ~2.65). Requiring export_now ≥ opportunity_cost × (1 + gain)
        # makes the round trip provably non-losing; the gain % is user-set.
        #
        # The reserve/excess check is kept as a secondary SoC guard. With the new
        # bar there is by construction no upcoming slot pricier than export_now, so
        # the reserve is ~0 and this just prevents deep-cycling for a marginal gain.
        arbit_window = _window(_ARBIT_HORIZON_H)
        if not ev_lock_active and arbitrage_enabled() and arbit_window and batt_soc > _MIN_SOC_ARBIT:
            opportunity_cost   = max(p['import'] for p in arbit_window)  # best self-consumption value
            min_gain           = arbitrage_min_gain()
            threshold          = opportunity_cost * (1.0 + min_gain)
            gain_pct           = (export_dkk / opportunity_cost - 1.0) * 100.0 if opportunity_cost > 0 else -100.0
            profitable         = export_dkk >= threshold
            cap_kwh       = data.get('batt_rated_capacity') or 5.0
            available_kwh = max(0.0, (batt_soc - _MIN_SOC_ARBIT) / 100.0 * cap_kwh)
            reserve_kwh   = (self._reserve_energy_kwh(
                now_ms, now_ms + _ARBIT_HORIZON_H * 3_600_000, export_dkk, prices)
                if self._load_fc else 0.0)
            excess_kwh    = available_kwh - reserve_kwh
            do_export     = profitable and excess_kwh > _ARBIT_MIN_EXCESS_KWH
            gate_lbl      = (f'gain {gain_pct:+.0f}% vs need {min_gain * 100:.0f}%, '
                             f'excess {excess_kwh:.1f} kWh')
            if do_export:
                self._grid_charging = False
                self._set_export_limit(worker, False, data)   # MUST export to grid
                # Write 47249 (forcible DISCHARGE power) unconditionally every tick,
                # bypassing the _apply cache. THIS is the discharge setpoint. The
                # earlier code wrote 47247 — the forcible CHARGE power — so the
                # discharge rate was never set and the inverter fell back to its
                # internal default (~1634 W), which is exactly the cap we kept hitting.
                # 47247 and 47249 are distinct registers (verified against
                # wlcrs/huawei-solar-lib: STORAGE_FORCIBLE_CHARGE_POWER=47247,
                # STORAGE_FORCIBLE_DISCHARGE_POWER=47249). The inverter resets 47249 to
                # its ~1634 W default when leaving forced mode, so re-assert every tick.
                worker.write_u32(47249, _BATT_MAX_DISCHARGE_W,
                                 f'AutoCtrl: forcible discharge power {_BATT_MAX_DISCHARGE_W} W')
                self._applied[47249] = _BATT_MAX_DISCHARGE_W
                self._apply(worker, [
                    (16, 47087, 0, 'AutoCtrl: grid charge OFF'),
                    (16, 47086, 1, 'AutoCtrl: mode=forced'),
                    *self._forced(2, 'AutoCtrl: force DISCHARGE'),
                ])
                detail = (f'Arb. discharge: export {export_dkk:.3f} DKK ≥ '
                          f'opportunity cost {opportunity_cost:.3f} DKK ×{1 + min_gain:.2f}, '
                          f'{gate_lbl} (SoC {batt_soc:.0f}%)')
                return _Cmd(mode='arbit_discharge', detail=detail)

        # ── 5. Default: self-consumption ──────────────────────────────────────
        # SURPLUS (PV meaningfully exceeds load): absorb the surplus into the
        # battery (native self-consumption below 90% SoC, meter-fed forced charge
        # near full); excess PV exports at the (non-negative) price, so the export
        # cap is lifted. Gated on real PV (> MIN_PV_W) so a glitched house_load
        # can't fake a surplus and trigger a grid charge.
        #
        # DEFICIT (PV ≤ load): max self-consumption with zero export — mode 2
        # covers the load natively (no fixed setpoint), plus Active Power Control
        # mode 5 ("zero export limitation", set via _set_export_limit) so the
        # inverter drives the battery to cover the load and never exports. The
        # raised discharge ceiling (47077, via _ensure_power_limits) lets it cover
        # the whole load, not a trickle.
        self._grid_charging = False
        # Debounced surplus/deficit selection: house_load glitches (0 W and ~5 kW in
        # adjacent polls) flapped this branch every few ticks, rewriting 47086/47100/
        # 47415 each time — and with the old 47086=4 (fully-fed-to-grid) enum bug a
        # single glitched flip to the surplus side lifted the export cap and let the
        # inverter dump the battery to grid (observed −2500 W batt, −4080 W grid at
        # 12:37 on 2026-07-01, and again at 28–30% SoC on 2026-07-03 07:10). Only
        # switch sides after the new side has won _SC_DEBOUNCE_TICKS consecutive
        # ticks; a held surplus branch is safe during a real deficit because the
        # meter-fed charge sizing goes negative and idles the battery.
        # ±100 W hysteresis band: with PV ≈ load the sign flipped every few minutes
        # (12 times in an hour on 2026-10-21), each flip rewriting the export limit.
        band = -100 if self._sc_surplus else 100
        want_surplus = surplus_w > band and pv_w > _MIN_PV_W
        if want_surplus != self._sc_surplus:
            self._sc_streak += 1
            if self._sc_streak >= _SC_DEBOUNCE_TICKS:
                self._sc_surplus = want_surplus
                self._sc_streak = 0
        else:
            self._sc_streak = 0
        if self._sc_surplus:
            # zero_export=False: excess PV beyond the charge rate exports at the good price.
            batt_detail = self._absorb_surplus(worker, surplus_w, batt_soc, data, False,
                                               grid_w, batt_w)
            detail = (f'Self-consumption: battery {batt_detail} '
                      f'(PV {pv_w:.0f} W, load {house_load:.0f} W, '
                      f'surplus {surplus_w:+.0f} W, SoC {batt_soc:.1f}%)')
            return _Cmd(mode='export_unlimited', detail=detail)
        if ev_lock_active:
            # Deficit while the EV lock is active: normal self-consumption would
            # discharge the battery to cover it (exactly what the lock exists to
            # prevent), so force-idle instead and let the grid cover the load. No
            # export risk during a deficit, so the cap is left unlimited.
            self._set_export_limit(worker, False, data)
            self._apply(worker, [
                (16, 47087, 0, 'AutoCtrl: grid charge OFF'),
                (16, 47086, 1, 'AutoCtrl: mode=forced'),
                (16, 47100, 0, 'AutoCtrl: force IDLE (EV lock)'),
            ])
            detail = (f'EV lock: battery idle, grid covers load ({self.ev_lock_reason}) '
                      f'(PV {pv_w:.0f} W, load {house_load:.0f} W, '
                      f'deficit {surplus_w:+.0f} W, SoC {batt_soc:.1f}%)')
            return _Cmd(mode='ev_locked', detail=detail)
        # Keep the battery awake for a planned night charge: stop discharging at
        # AWAKE_MIN_SOC instead of letting native self-consumption drain it to the 4-5 %
        # floor, where it falls asleep and the night's grid charge then does nothing
        # (see AWAKE_MIN_SOC). Without a night charge ahead it drains fully as before.
        # Forced idle, so the grid covers the load; zero-export stays on (nothing to
        # export in a deficit, and it saves a 47415 rewrite when discharge resumes).
        floor = AWAKE_RELEASE_SOC if self._awake_idle else AWAKE_MIN_SOC
        self._awake_idle = batt_soc <= floor and self._night_charge_planned(now_ms)
        if self._awake_idle:
            self._set_export_limit(worker, True, data)
            self._apply(worker, [
                (16, 47087, 0, 'AutoCtrl: grid charge OFF'),
                (16, 47086, 1, 'AutoCtrl: mode=forced'),
                (16, 47100, 0, 'AutoCtrl: force IDLE (keep battery awake)'),
            ])
            detail = (f'Self-consumption: battery idle at {batt_soc:.1f}% floor (≤{floor:.0f}%) '
                      f'so it stays awake for the planned night grid charge; grid covers load '
                      f'(PV {pv_w:.0f} W, load {house_load:.0f} W, deficit {surplus_w:+.0f} W)')
            return _Cmd(mode='hold_battery', detail=detail)
        self._set_export_limit(worker, True, data)        # mode 5: zero export limitation
        self._set_self_consumption(worker, data)
        who ='battery covers load' if batt_soc > 6.0 else 'battery empty, grid covers load'
        detail = (f'Self-consumption: zero-export, {who} (mode 2 + APC 5) '
                  f'(PV {pv_w:.0f} W, load {house_load:.0f} W, '
                  f'deficit {surplus_w:+.0f} W, SoC {batt_soc:.1f}%)')
        return _Cmd(mode='sc_discharge', detail=detail)
