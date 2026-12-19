"""
Runtime configuration backed by the project ``.env`` file.

The web UI's Settings dialog reads the schema below to render its form, shows
the values currently in effect (``.env`` → process env → built-in default), and
writes edits back to ``.env``. ``.env`` is gitignored, so a user can configure a
public checkout with their private keys without ever committing them.

A single schema (``SCHEMA``) is the source of truth for both the form layout and
the env-file round-trip. Add a field here and it appears in the dialog
automatically.
"""

from __future__ import annotations

import os
from pathlib import Path

# Repo root .env — two levels up from this file (lyset/config.py → repo/).
ENV_PATH = Path(__file__).resolve().parent.parent / '.env'


# ── Settings schema ───────────────────────────────────────────────────────────
# Each field: key, label, type ('text'|'number'|'password'|'bool'), default,
# placeholder, help. type 'password' is masked in the UI (reveal toggle) but the
# value is still sent/stored in clear — this is a LAN dashboard with no auth.

SCHEMA: list[dict] = [
    {
        'group': 'Inverter (Modbus TCP)',
        'note': 'Applied immediately — the poller reconnects on save.',
        'fields': [
            {'key': 'INVERTER_HOST', 'label': 'IP address', 'type': 'text',
             'default': '192.168.1.185', 'placeholder': '192.168.1.185',
             'help': 'LAN address of the inverter SDongle.'},
            {'key': 'INVERTER_PORT', 'label': 'Port', 'type': 'number',
             'default': '502', 'help': 'Modbus TCP port (usually 502).'},
            {'key': 'INVERTER_SLAVE_ID', 'label': 'Slave / unit ID', 'type': 'number',
             'default': '1', 'help': 'Modbus unit ID (usually 1).'},
            {'key': 'INVERTER_POLL_INTERVAL', 'label': 'Poll interval (s)', 'type': 'number',
             'default': '30', 'help': 'Seconds between inverter reads. The SDongle can crash if polled too often — keep ≥ 30.'},
        ],
    },
    {
        'group': 'Electricity prices (Strømligning)',
        'note': 'Applied immediately — the price worker restarts on save.',
        'fields': [
            {'key': 'STROMLIGNING_API_KEY', 'label': 'API key', 'type': 'password',
             'default': '', 'placeholder': 'required for prices',
             'help': 'Free key from stromligning.dk. Leave blank to disable price data.'},
            {'key': 'STROMLIGNING_POSTAL_CODE', 'label': 'Postal code', 'type': 'text',
             'default': '5500', 'help': 'Danish postal code — used to auto-detect your DSO/tariffs.'},
            {'key': 'STROMLIGNING_SUPPLIER_ID', 'label': 'Supplier ID', 'type': 'text',
             'default': '', 'placeholder': 'optional',
             'help': 'Override DSO auto-lookup. Only needed if the postal code maps to multiple DSOs.'},
            {'key': 'PRICE_TILLAEG_ORE', 'label': 'Tillæg (øre/kWh)', 'type': 'number',
             'default': '10.00',
             'help': 'Your supplier\'s markup on the raw spot price, from your contract.'},
            {'key': 'PRICE_TRANSPORT_ORE', 'label': 'Transportbetaling (øre/kWh)', 'type': 'number',
             'default': '28.93',
             'help': 'Net-company transport tariff, from your bill. (If your DSO uses '
             'time-differentiated tariffs, enter the rate you want the planner to assume.)'},
            {'key': 'PRICE_ELAFGIFT_ORE', 'label': 'Elafgift (øre/kWh)', 'type': 'number',
             'default': '1.00',
             'help': 'Electricity tax, from your bill (excl. VAT). 1 øre ≈ the reduced elvarme rate.'},
            {'key': 'PRICE_VAT_PCT', 'label': 'Moms / VAT (%)', 'type': 'number',
             'default': '25',
             'help': 'VAT applied to spot + all fees to get the real import price. Set to 0 '
             'if the øre/kWh figures above are already VAT-inclusive.'},
            {'key': 'PRICE_EXPORT_FEE', 'label': 'Export fee (DKK/kWh)', 'type': 'number',
             'default': '0.033375',
             'help': 'Feed-in/balance tariffs deducted from spot to get the export price.'},
            {'key': 'PRICE_POLL_INTERVAL', 'label': 'Price poll (s)', 'type': 'number',
             'default': '1800', 'help': 'Seconds between price refreshes (default 30 min).'},
        ],
    },
    {
        'group': 'Solar forecast (Solcast)',
        'note': 'Applied immediately — the Solcast worker restarts on save.',
        'fields': [
            {'key': 'SOLCAST_API_KEY', 'label': 'API key', 'type': 'password',
             'default': '', 'placeholder': 'required for solar forecast',
             'help': 'Free Hobbyist key from toolkit.solcast.com.au. Leave blank to disable.'},
            {'key': 'SOLCAST_RESOURCE_ID', 'label': 'Resource ID(s)', 'type': 'text',
             'default': '', 'placeholder': 'auto-discover if blank',
             'help': 'Rooftop site UUID(s), comma-separated. Their forecasts are summed.'},
            {'key': 'SOLCAST_FETCH_HOURS', 'label': 'Fetch hours', 'type': 'text',
             'default': '6,12,18',
             'help': 'Local hours to fetch (free tier: 10 calls/day). E.g. 6,12,18.'},
            {'key': 'SOLCAST_POLL_INTERVAL', 'label': 'Poll interval (s)', 'type': 'number',
             'default': '21600', 'help': 'Seconds between refreshes (default 6 h).'},
        ],
    },
    {
        'group': 'Consumption model',
        'note': 'Applied on next server restart.',
        'fields': [
            {'key': 'CONSUMPTION_HISTORY_PATH', 'label': 'MeterData.xlsx path', 'type': 'text',
             'default': '', 'placeholder': 'optional one-time seed',
             'help': 'Path to a grid-operator export used to seed the model once (when no model file exists).'},
        ],
    },
    {
        'group': 'PV system (payback / ROI)',
        'note': 'Drives the payback estimate card on the Plan tab. Applied immediately.',
        'fields': [
            {'key': 'PV_SYSTEM_COST', 'label': 'System cost (DKK)', 'type': 'number',
             'default': '', 'placeholder': 'e.g. 120000',
             'help': 'Total installed cost of your PV + battery system, in DKK.'},
            {'key': 'PV_INSTALL_DATE', 'label': 'Installation date', 'type': 'text',
             'default': '', 'placeholder': 'YYYY-MM-DD',
             'help': 'Commissioning date. Break-even is measured from here using your '
             'average daily savings so far.'},
        ],
    },
    {
        'group': 'EV charger (experimental)',
        'note': 'FusionSolar cloud login used by the EV charger polling worker. '
        'Applied immediately — the polling worker restarts on save.',
        'fields': [
            {'key': 'CONSUMPTION_EV_SLOT_W', 'label': 'EV slot threshold (W)', 'type': 'number',
             'default': '6000',
             'help': '15-min house-load averages above this are assumed to contain EV '
             'charging and are NOT learned into the consumption profile.'},
            {'key': 'FUSIONSOLAR_USERNAME', 'label': 'FusionSolar username', 'type': 'text',
             'default': '', 'placeholder': 'same login as the FusionSolar app',
             'help': 'The charger refuses direct Modbus, so this is the only working path: the '
             'same reverse-engineered login the FusionSolar web app uses. Read-only — never '
             'writes/changes anything. No official rate limit for this path, so polling is '
             'deliberately slow (see interval below); logging in this way may also share a '
             'session limit with your phone app.'},
            {'key': 'FUSIONSOLAR_PASSWORD', 'label': 'FusionSolar password', 'type': 'password',
             'default': '', 'placeholder': 'same login as the FusionSolar app',
             'help': 'Stored in clear in .env like the other API keys on this page (LAN-only dashboard, no auth).'},
            {'key': 'FUSIONSOLAR_SUBDOMAIN', 'label': 'FusionSolar subdomain', 'type': 'text',
             'default': 'region01eu5', 'placeholder': 'region01eu5',
             'help': 'The first part of the URL when you log into FusionSolar in a browser, '
             'e.g. "uni004eu5" from uni004eu5.fusionsolar.huawei.com.'},
            {'key': 'FUSIONSOLAR_EV_POLL_INTERVAL', 'label': 'Charger poll interval (s)', 'type': 'number',
             'default': '300',
             'help': 'Seconds between charger polls (floor 60s). Kept conservative — this cloud '
             'login has no documented rate limit and community reports describe occasional '
             'CAPTCHA challenges on unusual login patterns.'},
        ],
    },
    {
        'group': 'Log page',
        'note': 'Applies as soon as you save.',
        'fields': [
            {'key': 'CONN_HISTORY_ENABLED', 'label': 'Show connection history', 'type': 'bool',
             'default': '1', 'help': 'Bar at the top of the Log page showing when Lyset was and '
             'wasn\'t receiving data from the inverter. Built from the stored poll history, so it '
             'reaches back as far as that history goes.'},
            {'key': 'CONN_HISTORY_HOURS', 'label': 'Connection history span (hours)', 'type': 'number',
             'default': '12', 'min': 1, 'max': 48, 'step': 1,
             'help': 'Time span the bar shows when Lyset is opened — whole hours, 1 to 48. '
             'Drag the bar or use ‹ › to scroll back in time.'},
        ],
    },
    {
        'group': 'Auto controller',
        'note': 'Auto-start applies on next server restart; arbitrage applies immediately.',
        'fields': [
            {'key': 'AUTO_CONTROLLER_AUTOSTART', 'label': 'Auto-start controller', 'type': 'bool',
             'default': '1', 'help': 'Start the battery auto-controller when the server launches.'},
            {'key': 'GRID_CHARGE_ENABLED', 'label': 'Allow grid charging', 'type': 'bool',
             'default': '0', 'help': 'Let the planner charge the battery from the grid when power is '
             'cheap, to cover a later expensive period. OFF by default: replaying the logic over '
             'Aug–Oct 2026 it cost about 29 DKK more per 55 days than leaving it off (in every month), '
             'and made ~5× more mode changes — each one a burst of commands to the SDongle. '
             'Takes effect immediately.'},
            {'key': 'OPTIMIZER_ENABLED', 'label': 'Use the battery optimiser', 'type': 'bool',
             'default': '0', 'help': 'Plan the cheapest charge / hold / self-consumption schedule '
             'as far ahead as electricity prices are confirmed (never on price forecasts), using the '
             'solar and load forecasts and re-planned every 15 min, '
             'instead of the fixed grid-charge and hold rules. It may charge from the grid even when '
             '"Allow grid charging" is off. Replayed over Aug–Oct 2026 it saved about 30 DKK per 40 '
             'days vs the rules. Negative-price handling and the EV lock still take precedence. '
             'Takes effect immediately.'},
            {'key': 'OPTIMIZER_SWITCH_PENALTY_DKK', 'label': 'Optimiser mode-change penalty (DKK)',
             'type': 'number', 'default': '0.5', 'min': 0, 'max': 5,
             'help': 'Cost the optimiser counts per mode change. Higher = fewer commands to the '
             'SDongle, slightly smaller savings (replay: 0.2 → 3.1 changes/day, 0.5 → 1.7, '
             '1.0 → 0.8). Takes effect from the next 15-min slot.'},
            {'key': 'BATTERY_WEAR_DKK_KWH', 'label': 'Battery wear cost (DKK/kWh)',
             'type': 'number', 'default': '0.4', 'min': 0, 'max': 5,
             'help': 'Cost the optimiser counts per kWh discharged, on top of the ~14 % energy loss, '
             'so it only cycles the battery when the price gap is worth it. Higher = fewer cycles, '
             'smaller savings (replay Oct–Dec 2026: 0 → 3.1 kWh/day and 3.5 DKK/day saved, 0.4 → 2.1 kWh '
             'and 3.2 DKK, 0.7 → 1.6 kWh and 2.8 DKK). Takes effect from the next 15-min slot.'},
            {'key': 'ARBITRAGE_ENABLED', 'label': 'Allow discharge arbitrage', 'type': 'bool',
             'default': '1', 'help': 'Let the planner force-discharge the battery to the grid when '
             'the export price beats the cheapest upcoming import. Turn off to keep stored energy '
             'for self-consumption only. Takes effect immediately.'},
            {'key': 'ARBITRAGE_MIN_GAIN_PCT', 'label': 'Min. arbitrage gain (%)', 'type': 'number',
             'default': '5', 'help': 'Required predicted round-trip gain before the planner will '
             'discharge to the grid for arbitrage. Measured against the most expensive upcoming '
             'import the stored energy could otherwise offset, so the trade can never lose money to '
             'self-consumption. 0 = break-even allowed; higher = more conservative. Takes effect immediately.'},
            {'key': 'EV_GREEN_CHARGING', 'label': 'EV green charging (allow inverter export)', 'type': 'bool',
             'default': '0', 'help': 'Stops Lyset forcing the inverter to "zero-power grid connection" '
             '(Active Power Control mode 5). That zero-export mode is what makes Huawei refuse to enable '
             'the charger’s "PV/Green power preferred" mode ("output power limited to 0.0 kW") and '
             'starves it of visible surplus. With this ON the inverter is held unlimited (mode 0) so the '
             'charger can soak solar surplus. Trade-off: at NEGATIVE export prices, surplus the car isn’t '
             'absorbing leaks to the grid at a loss instead of being curtailed (Lyset still force-charges the '
             'battery to soak most of it). Takes effect immediately.'},
            {'key': 'EV_LOCK_ENABLED', 'label': 'Lock battery while EV charges', 'type': 'bool',
             'default': '1', 'help': 'Blocks the battery from discharging (charging from PV surplus still '
             'works) whenever Lyset detects the EV charger drawing power, so charging the car doesn\'t drain '
             'the house battery. Detection combines a fast house-load spike heuristic (Modbus, ~45s reaction) '
             'with the FusionSolar cloud EV status (5+ min interval, used to auto-release a false trigger '
             'from another large appliance) — see the threshold field below. Independent of EV green '
             'charging (below). Takes effect immediately.'},
            {'key': 'EV_LOCK_LOAD_THRESHOLD_W', 'label': 'EV lock load threshold (W)', 'type': 'number',
             'default': '9000', 'help': 'House load above this, sustained for ~45s, is treated as the EV '
             'charging. Set below your EV charger\'s lowest charging rate and above your other large '
             'household loads (oven, kettle, dryer).'},
        ],
    },
    {
        'group': 'NAS backup',
        'note': 'Backs up the history database to a network share over SMB on a schedule, then prunes '
        'old rows from the local database so it stays small. Disabled until all four connection fields '
        'below are filled in. Applied immediately — the backup worker restarts on save.',
        'fields': [
            {'key': 'NAS_HOST', 'label': 'NAS address', 'type': 'text',
             'default': '', 'placeholder': '192.168.1.77',
             'help': 'IP address or hostname of the NAS.'},
            {'key': 'NAS_SHARE', 'label': 'Share name', 'type': 'text',
             'default': '', 'placeholder': 'sharedNAS',
             'help': 'The SMB share name (not the full path) — e.g. "sharedNAS".'},
            {'key': 'NAS_REMOTE_DIR', 'label': 'Folder within share', 'type': 'text',
             'default': 'Lyset', 'help': 'Subfolder inside the share to store backups in. Created '
             'automatically if it doesn\'t exist.'},
            {'key': 'NAS_USERNAME', 'label': 'Username', 'type': 'text',
             'default': '', 'help': 'SMB login username.'},
            {'key': 'NAS_PASSWORD', 'label': 'Password', 'type': 'password',
             'default': '', 'help': 'Stored in clear in .env like the other API keys on this page '
             '(LAN-only dashboard, no auth).'},
            {'key': 'NAS_BACKUP_INTERVAL_S', 'label': 'Backup interval (s)', 'type': 'number',
             'default': '86400', 'help': 'Seconds between backups (default 24h, floor 1h). Each backup '
             'uploads a full, dated snapshot — nothing is ever deleted from the NAS side by Lyset.'},
            {'key': 'NAS_RETENTION_DAYS', 'label': 'Local retention (days)', 'type': 'number',
             'default': '60', 'help': 'Rows older than this are deleted from the LOCAL database after '
             'each successful backup upload (full history remains on the NAS). Note: the Plan tab\'s '
             'lifetime payback estimate reads raw local history back to your install date, so pruning '
             'reduces its accuracy for periods older than this window.'},
        ],
    },
]

# Flat key → field def, for validation/round-trip.
_FIELDS: dict[str, dict] = {f['key']: f for g in SCHEMA for f in g['fields']}


# ── .env round-trip ───────────────────────────────────────────────────────────

def _parse_env_file() -> dict[str, str]:
    """Return {KEY: value} for uncommented ``KEY=value`` lines in ``.env``."""
    out: dict[str, str] = {}
    if not ENV_PATH.exists():
        return out
    for raw in ENV_PATH.read_text(encoding='utf-8').splitlines():
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, _, val = line.partition('=')
        key = key.strip()
        val = val.strip()
        if (len(val) >= 2) and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        if key:
            out[key] = val
    return out


def read_settings() -> dict[str, str]:
    """Current value of every schema field: ``.env`` → process env → default."""
    env_file = _parse_env_file()
    values: dict[str, str] = {}
    for key, field in _FIELDS.items():
        if key in env_file:
            values[key] = env_file[key]
        else:
            values[key] = os.getenv(key, field.get('default', ''))
    return values


def schema_with_values() -> list[dict]:
    """SCHEMA with each field's current ``value`` filled in, for the API/UI."""
    values = read_settings()
    groups = []
    for g in SCHEMA:
        fields = [{**f, 'value': values.get(f['key'], f.get('default', ''))} for f in g['fields']]
        groups.append({'group': g['group'], 'note': g.get('note', ''), 'fields': fields})
    return groups


def _format_value(val: str) -> str:
    """Quote a value if it contains characters dotenv would mis-parse."""
    if val == '' or (val == val.strip() and '#' not in val and not val[:1].isspace()):
        return val
    return '"' + val.replace('"', '\\"') + '"'


def _bounded(key: str, val: str) -> str:
    """Clamp a number field that declares min/max (and round it when step is 1);
    an unparsable value falls back to the field's default."""
    f = _FIELDS[key]
    if f.get('type') != 'number' or ('min' not in f and 'max' not in f):
        return val
    try:
        x = float(val)
    except ValueError:
        return f.get('default', '')
    x = max(f.get('min', x), min(f.get('max', x), x))
    return str(int(round(x))) if f.get('step') == 1 else str(x)


def write_settings(updates: dict[str, str]) -> list[str]:
    """
    Merge ``updates`` into ``.env``, preserving comments, blank lines, ordering,
    and any keys we don't manage. Returns the list of keys actually written.

    Only keys present in the schema are accepted; unknown keys are ignored.
    """
    updates = {k: _bounded(k, '' if v is None else str(v)) for k, v in updates.items() if k in _FIELDS}
    if not updates:
        return []

    existing = ENV_PATH.read_text(encoding='utf-8').splitlines() if ENV_PATH.exists() else []
    remaining = dict(updates)
    out_lines: list[str] = []

    for raw in existing:
        stripped = raw.strip()
        if stripped and not stripped.startswith('#') and '=' in stripped:
            key = stripped.partition('=')[0].strip()
            if key in remaining:
                out_lines.append(f'{key}={_format_value(remaining.pop(key))}')
                continue
        out_lines.append(raw)

    # Append any keys that weren't already in the file.
    if remaining:
        if out_lines and out_lines[-1].strip() != '':
            out_lines.append('')
        out_lines.append('# Added by Settings dialog')
        for key, val in remaining.items():
            out_lines.append(f'{key}={_format_value(val)}')

    ENV_PATH.write_text('\n'.join(out_lines) + '\n', encoding='utf-8')
    return list(updates.keys())
