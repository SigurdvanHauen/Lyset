"""
Modbus TCP client for the Huawei SUN2000 inverter.

Runs as a background daemon thread and calls registered callbacks on each
successful poll.  All public write methods are thread-safe and enqueue their
request for execution on the next poll gap.
"""

import queue
import time
import logging
import threading
from dataclasses import dataclass
from typing import Optional, Callable

from pymodbus.client import ModbusTcpClient
from pymodbus.exceptions import ModbusException

from .register_map import REGISTERS, Register, INVERTER_STATES, BATTERY_STATUSES, BATTERY_WORKING_MODES, BATT_FORCED_MODES
from .sanitize import DataSanitizer

log = logging.getLogger(__name__)

# The SDongle is fragile under write traffic: a controller re-sending the same
# setting every tick (e.g. a read-back the inverter never confirms) can knock its
# whole network stack over, FusionSolar included. Automatic (AutoCtrl) writes of
# the SAME value to the SAME register are therefore sent at most once per window,
# whatever the caller asks for. A changed value always goes through, as do manual
# writes from the dashboard.
_AUTO_REPEAT_MIN_S = 300.0

# Since the dongle moved to Wi-Fi (2026-10-16) replies regularly take longer than
# the old 5 s. A reply that arrives after we gave up stays in the socket and is
# read as the answer to the NEXT request, so one timeout cascaded into a run of
# "No response received" errors — including the write that should have lifted a
# 0 W discharge cap, leaving the battery blocked for hours. So: wait longer, and
# after any I/O error open a fresh connection before retrying once.
_TIMEOUT_S = 10.0
_AUTO_PREFIX = 'AutoCtrl'


@dataclass
class _WriteRequest:
    address: int
    values: list
    description: str = ''


def _decode_register(raw_regs: list[int], reg: Register) -> Optional[float | str]:
    dt = reg.data_type
    try:
        if dt == 'STR':
            raw_bytes = b''.join(r.to_bytes(2, 'big') for r in raw_regs)
            return raw_bytes.decode('ascii', errors='replace').rstrip('\x00').strip()
        elif dt == 'U16':
            return raw_regs[0] / reg.gain
        elif dt == 'I16':
            val = raw_regs[0]
            if val >= 0x8000:
                val -= 0x10000
            return val / reg.gain
        elif dt == 'U32':
            val = (raw_regs[0] << 16) | raw_regs[1]
            return val / reg.gain
        elif dt == 'I32':
            val = (raw_regs[0] << 16) | raw_regs[1]
            if val >= 0x80000000:
                val -= 0x100000000
            return val / reg.gain
    except Exception as exc:
        log.debug('Decode failed for %s: %s', reg.key, exc)
    return None


class ModbusWorker(threading.Thread):
    """
    Background daemon thread that polls the SUN2000 and fires callbacks.

    Callbacks (all optional, called from the worker thread):
        on_data(dict)               – fresh snapshot after every successful poll
        on_connection(bool, str)    – True/False + status message
        on_write_result(bool, str)  – write success/failure
        on_error(str)               – non-fatal poll error
    """

    def __init__(
        self,
        host: str = '192.168.1.185',
        port: int = 502,
        slave_id: int = 1,
        poll_interval: float = 30.0,
        on_data: Optional[Callable] = None,
        on_connection: Optional[Callable] = None,
        on_write_result: Optional[Callable] = None,
        on_error: Optional[Callable] = None,
    ):
        super().__init__(daemon=True)
        self.host = host
        self.port = port
        self.slave_id = slave_id
        self.poll_interval = poll_interval
        self._on_data = on_data or (lambda d: None)
        self._on_connection = on_connection or (lambda ok, msg: None)
        self._on_write_result = on_write_result or (lambda ok, msg: None)
        self._on_error = on_error or (lambda msg: None)
        self._running = False
        self._client: Optional[ModbusTcpClient] = None
        self._write_queue: queue.Queue = queue.Queue()
        self._last_auto_write: dict[int, tuple[tuple, float]] = {}  # addr → (values, ts)
        self._suppressed = 0
        # Cleans every poll at the source (ranges, enums, spike confirmation,
        # hold-last-good) so all consumers — controller, dashboard, DB, model —
        # see the same validated data. Only touched from the worker thread.
        self._sanitizer = DataSanitizer()

    # ── Public control ────────────────────────────────────────────────────────

    def stop(self):
        self._running = False

    # ── Public write API (thread-safe) ────────────────────────────────────────

    def write_u16(self, address: int, value: int, description: str = ''):
        self._write_queue.put(_WriteRequest(address, [int(value)], description))

    def write_u32(self, address: int, value: int, description: str = ''):
        v = int(value) & 0xFFFFFFFF
        self._write_queue.put(_WriteRequest(address, [v >> 16, v & 0xFFFF], description))

    def write_i32(self, address: int, value: int, description: str = ''):
        if value < 0:
            value += 0x100000000
        self.write_u32(address, value, description)

    def _temp_read(self, address: int, count: int) -> Optional[list[int]]:
        """Open a short-lived connection for an on-demand register read."""
        client = self._client
        own = False
        if client is None:
            client = ModbusTcpClient(host=self.host, port=self.port, timeout=_TIMEOUT_S, retries=0)
            if not client.connect():
                return None
            own = True
        try:
            r = client.read_holding_registers(address, count=count, device_id=self.slave_id)
            return r.registers if not r.isError() else None
        except Exception:
            return None
        finally:
            if own:
                try:
                    client.close()
                except Exception:
                    pass

    def read_u16_now(self, address: int) -> Optional[int]:
        regs = self._temp_read(address, 1)
        return regs[0] if regs else None

    def read_u32_now(self, address: int) -> Optional[int]:
        regs = self._temp_read(address, 2)
        return ((regs[0] << 16) | regs[1]) if regs else None

    # ── Internal helpers ──────────────────────────────────────────────────────

    def _process_writes(self):
        while not self._write_queue.empty():
            req: _WriteRequest = self._write_queue.get_nowait()
            if req.description.startswith(_AUTO_PREFIX):
                vals, now = tuple(req.values), time.time()
                last = self._last_auto_write.get(req.address)
                if last and last[0] == vals and now - last[1] < _AUTO_REPEAT_MIN_S:
                    self._suppressed += 1
                    if self._suppressed % 20 == 1:
                        log.warning('Write guard: suppressed repeat of %s (%d repeats '
                                    'suppressed so far) — inverter may not be accepting it',
                                    req.description, self._suppressed)
                    continue
                if req.address in (47086, 47100) and (not last or last[0] != vals):
                    # Leaving/entering forced mode resets the inverter's forcible
                    # charge/discharge power, so the next one is a real re-send.
                    self._last_auto_write.pop(47247, None)
                    self._last_auto_write.pop(47249, None)
                self._last_auto_write[req.address] = (vals, now)
            for attempt in range(2):
                try:
                    result = self._client.write_registers(
                        req.address, req.values, device_id=self.slave_id
                    )
                    if result.isError():
                        msg = f'{req.description}: Modbus error {result}'
                        log.warning(msg)
                        self._write_failed(req)
                        self._on_write_result(False, msg)
                    else:
                        msg = f'{req.description}: OK'
                        log.info(msg)
                        self._on_write_result(True, msg)
                    break
                except Exception as exc:
                    if attempt == 0:
                        log.debug('Retrying write %s on a fresh connection after: %s',
                                  req.description, exc)
                        self._open_tcp()
                        continue
                    msg = f'{req.description}: {exc}'
                    log.error(msg)
                    self._write_failed(req)
                    self._on_write_result(False, msg)

    def _write_failed(self, req: '_WriteRequest'):
        """Let a failed discharge-limit write (47077) be re-sent on the next poll instead
        of after _AUTO_REPEAT_MIN_S: a stale 0 W leaves the battery unable to help."""
        if req.address == 47077:
            self._last_auto_write.pop(req.address, None)

    def _open_tcp(self) -> bool:
        """Open a fresh TCP connection. No callbacks — state management is in _run_loop."""
        if self._client:
            try:
                self._client.close()
            except Exception:
                pass
            self._client = None
        try:
            self._client = ModbusTcpClient(host=self.host, port=self.port, timeout=_TIMEOUT_S, retries=0)
            return self._client.connect()
        except Exception as exc:
            log.debug('TCP connect error: %s', exc)
            return False

    def _read_registers_batch(self, regs: list[Register]) -> dict:
        if not regs:
            return {}

        sorted_regs = sorted(regs, key=lambda r: r.address)

        MAX_GAP = 10
        MAX_BATCH = 100

        batches: list[tuple[int, int]] = []
        batch_start = sorted_regs[0].address
        batch_end = batch_start + sorted_regs[0].count

        for reg in sorted_regs[1:]:
            if (reg.address - batch_end <= MAX_GAP
                    and (reg.address + reg.count - batch_start) <= MAX_BATCH):
                batch_end = max(batch_end, reg.address + reg.count)
            else:
                batches.append((batch_start, batch_end - batch_start))
                batch_start = reg.address
                batch_end = batch_start + reg.count
        batches.append((batch_start, batch_end - batch_start))

        raw: dict[int, int] = {}
        for start, length in batches:
            for attempt in range(2):
                try:
                    result = self._client.read_holding_registers(
                        address=start, count=length, device_id=self.slave_id,
                    )
                    if result.isError():
                        log.warning('Modbus error reading %d+%d: %s', start, length, result)
                        break  # device rejected request — retry won't help
                    for i, val in enumerate(result.registers):
                        raw[start + i] = val
                    break  # success
                except Exception as exc:
                    if attempt == 0:
                        log.debug('Retrying batch %d+%d on a fresh connection after: %s',
                                  start, length, exc)
                        self._open_tcp()
                    else:
                        # TCP failures will surface on the next cycle when _open_tcp() fails.
                        log.warning('Batch error at %d+%d: %s', start, length, exc)

        data: dict = {}
        for reg in regs:
            reg_raw = [raw.get(reg.address + i, 0) for i in range(reg.count)]
            if all(v == 0 for v in reg_raw) and reg.address not in raw:
                continue
            val = _decode_register(reg_raw, reg)
            if val is not None:
                data[reg.key] = val

        return data

    def _poll(self) -> Optional[dict]:
        try:
            # Device-info registers (model, serial, rated power) are static —
            # skip them in the regular poll to avoid the 5-second timeout on
            # inverters that don't expose them via the SDongle proxy.
            inv_regs = [r for r in REGISTERS if r.address < 37000 and r.group != 'Device']
            ext_regs = [r for r in REGISTERS if r.address >= 37000]

            data: dict = {}
            data.update(self._read_registers_batch(inv_regs))
            data.update(self._read_registers_batch(ext_regs))

            if 'pv1_voltage' in data and 'pv1_current' in data:
                data['pv1_power'] = round(data['pv1_voltage'] * data['pv1_current'], 1)
            if 'pv2_voltage' in data and 'pv2_current' in data:
                data['pv2_power'] = round(data['pv2_voltage'] * data['pv2_current'], 1)

            # Flip meter sign so positive = importing from grid (matches user convention
            # and D06 Excel data); raw register convention is positive = export.
            if 'meter_active_power' in data:
                data['meter_active_power'] = -data['meter_active_power']

            # In sleep mode (37000 = 4, battery at its SoC floor) the battery is
            # genuinely idle, so 0 W is the true value. 37001 then either doesn't
            # answer or (since the Wi-Fi dongle, 2026-10-17) returns an out-of-range
            # value the sanitizer drops — either way house_load went blank all night.
            if data.get('batt_status') == 4:
                data['batt_power'] = 0.0

            # house_load = solar_out + grid_import - battery_charge. All three
            # components must be present: assuming a missing batt_power is 0 (the
            # old behaviour) shifts the load by up to ±2500 W whenever the battery
            # batch fails mid-charge. When skipped, the sanitizer substitutes the
            # last good house_load while fresh.
            if ('active_power' in data and 'meter_active_power' in data
                    and 'batt_power' in data):
                data['house_load'] = round(
                    data['active_power'] + data['meter_active_power']
                    - data['batt_power'], 1
                )

            # Validate everything (physical ranges, enum codes, spike
            # confirmation, hold-last-good) BEFORE labels are derived, so a
            # garbage status code can't be presented as a real state. See
            # sanitize.py for the policy and the incidents behind it.
            data = self._sanitizer.apply(data)

            # Total PV for the controller and dashboard. 32064 ('active_power') is the
            # inverter's DC input power — ~0 W at night even while the battery
            # discharges, which the house_load balance above relies on — and its batch
            # answers reliably. The per-string registers (32016-32019) time out on
            # about every other poll over Wi-Fi, which made PV read 0 W and flapped the
            # controller between surplus and deficit 100+ times a day.
            if 'active_power' in data:
                data['pv_power'] = max(0.0, data['active_power'])
            elif 'pv1_power' in data or 'pv2_power' in data:
                data['pv_power'] = round(data.get('pv1_power', 0.0) + data.get('pv2_power', 0.0), 1)

            if 'inverter_state' in data:
                code = int(data['inverter_state'])
                data['inverter_state_label'] = INVERTER_STATES.get(code, f'Unknown (0x{code:04X})')
            if 'batt_status' in data:
                code = int(data['batt_status'])
                data['batt_status_label'] = BATTERY_STATUSES.get(code, f'Unknown ({code})')
            if 'batt_working_mode' in data:
                code = int(data['batt_working_mode'])
                data['batt_working_mode_label'] = BATTERY_WORKING_MODES.get(code, f'Unknown ({code})')
            if 'batt_forced_mode' in data:
                code = int(data['batt_forced_mode'])
                data['batt_forced_label'] = BATT_FORCED_MODES.get(code, f'Unknown ({code})')

            data['_timestamp'] = time.time()
            return data

        except Exception as exc:
            log.error('Poll error: %s', exc)
            self._on_error(str(exc))
            return None

    # ── Thread main ───────────────────────────────────────────────────────────

    def run(self):
        try:
            self._run_loop()
        except Exception as exc:
            log.critical('Worker crashed: %s', exc, exc_info=True)
            self._on_connection(False, f'Worker crashed: {exc}')

    def _run_loop(self):
        self._running = True
        reported_ok = False  # tracks last UI state so we only emit on changes

        while self._running:
            # Open a fresh TCP connection every cycle. The SUN2000 drops idle
            # connections after ~30 s, causing silent hangs on a half-open socket.
            # Reconnecting each poll is the only reliable pattern for this inverter.
            if not self._open_tcp():
                if reported_ok:
                    msg = (f'TCP connect failed — {self.host}:{self.port}. '
                           f'Check that no other Modbus client (e.g. HA huawei_solar) '
                           f'holds the connection.')
                    log.warning(msg)
                    self._on_connection(False, msg)
                    reported_ok = False
                for _ in range(100):
                    if not self._running:
                        break
                    time.sleep(0.1)
                continue

            if not reported_ok:
                log.info('Connected to %s:%s slave=%s', self.host, self.port, self.slave_id)
                self._on_connection(True, f'Connected to {self.host}:{self.port}')
                reported_ok = True

            self._process_writes()
            data = self._poll()

            # Close immediately after each poll — releases the inverter's single
            # Modbus slot and prevents stale half-open sockets next cycle.
            if self._client:
                try:
                    self._client.close()
                except Exception:
                    pass
                self._client = None

            if data:
                self._on_data(data)

            deadline = time.time() + self.poll_interval
            while self._running and time.time() < deadline:
                time.sleep(0.1)

        self._on_connection(False, 'Disconnected')
