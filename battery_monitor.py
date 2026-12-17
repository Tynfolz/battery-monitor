# -*- coding: utf-8 -*-
"""
Battery Monitor — заряд периферии в одном окне.
  ⌨ VALOR APEX75PRO  — команда 0x4A по 2.4G (FF02, report 0x13), процент 0..100
  🖱 Attack Shark X11 — HID-репорт 0x03, байт[4] = процент
  🎮 DualShock 4 — BT-отчёт 0x11, байт[32] младший ниббл = 0..11
  🎧 Barracuda X 2.4 — протокол донгла (YS-Tech), регистр 0x21 = процент
  🔋 остальные — универсально: HID Battery Strength (usage 0x06:0x20),
     автообнаружение по report descriptor, входные или feature-отчёты
Обновление каждые 5 секунд.
"""
import binascii
import json
import os
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk

try:
    import ctypes
except ImportError:
    ctypes = None

try:
    import pystray
    from PIL import Image as _PILImage
except Exception:
    pystray = None
    _PILImage = None

import hid

REFRESH_SEC = 5
# при сборке PyInstaller ресурсы распаковываются во временную папку _MEIPASS
_BASE = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
ICON_PATH = os.path.join(_BASE, "battery_monitor.ico")
ICON_DIR = os.path.join(_BASE, "icons")
SETTINGS_DIR = os.path.join(
    os.environ.get("APPDATA") or os.path.expanduser("~"), "BatteryMonitor")
SETTINGS_PATH = os.path.join(SETTINGS_DIR, "settings.json")


def load_settings():
    """Настройки приложения (сейчас — список устройств без уведомлений)."""
    try:
        with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def save_settings(data):
    try:
        os.makedirs(SETTINGS_DIR, exist_ok=True)
        tmp = SETTINGS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, SETTINGS_PATH)
    except Exception:
        pass


def find(pred):
    for d in hid.enumerate():
        if pred(d):
            return d
    return None


# ---------------------------------------------------------------- keyboard
# VALOR APEX75PRO / AULA F99 Pro на донгле 3554:FA09:
#   заряд = команда 0x4A по 2.4G-каналу (FF02, report 0x13, 20 байт)
#   ответ: [процент, флаг]  (флаг & 0x10 = провод, иначе батарея)
_KB_VID, _KB_PID = 0x3554, 0xFA09
_KB_WLEN = 20


def _kb_packet(cmd, op, data, total, index):
    p = bytearray(_KB_WLEN)
    p[0] = 0x13
    p[1] = cmd
    p[2] = total
    p[3] = index
    p[4] = (op << 4) | len(data)
    p[5:5 + len(data)] = data
    p[19] = sum(p[:19]) & 0xFF
    return bytes(p)


def read_keyboard_battery():
    d = find(lambda x: x["vendor_id"] == _KB_VID
                       and x["product_id"] == _KB_PID
                       and x["usage_page"] == 0xFF02)
    if not d:
        return None
    dev = None
    chunks, total = {}, 0
    try:
        dev = hid.device()
        dev.open_path(d["path"])
        while dev.read(_KB_WLEN, 30):   # сливаем накопившиеся отчёты
            pass
        dev.write(_kb_packet(0x4A, 0, b"", 1, 0))
        deadline = time.monotonic() + 1.8
        while time.monotonic() < deadline:
            r = dev.read(_KB_WLEN, 300)
            if not r or len(r) < _KB_WLEN or r[0] != 0x13:
                continue
            if (r[1] & 0x7F) != (0x4A & 0x7F) or r[19] != (sum(r[:19]) & 0xFF):
                continue
            if r[1] & 0x80:
                return None
            total = r[2] or total
            chunks[r[3]] = bytes(r[5:5 + (r[4] & 0x0F)])
            if total and len(chunks) == total:
                break
    except Exception:
        return None
    finally:
        if dev is not None:
            try:
                dev.close()
            except Exception:
                pass
    if not chunks:
        return None
    data = b"".join(chunks[i] for i in sorted(chunks))
    if len(data) < 1 or not 0 <= data[0] <= 100:
        return None
    return data[0]


# ---------------------------------------------------------------- mouse
class MouseBattery(threading.Thread):
    """Слушает 000a-коллекцию мыши; репорт 0x03 байт[4] = заряд."""

    def __init__(self, callback):
        super().__init__(daemon=True)
        self.callback = callback
        self.value = None
        self.last_seen = 0.0

    def run(self):
        while True:
            d = find(lambda x: x["vendor_id"] == 0x1D57
                     and x["product_id"] == 0xFA60
                     and x["usage_page"] == 0x000A)
            dev = None
            if d:
                try:
                    dev = hid.device()
                    dev.open_path(d["path"])
                    dev.set_nonblocking(True)
                except Exception:
                    dev = None
            if dev is None:
                time.sleep(2)
                continue
            while True:
                try:
                    r = dev.read(128, 200)
                    if r:
                        b = bytes(r)
                        if len(b) >= 5 and b[0] == 0x03:
                            self.value = b[4]
                            self.last_seen = time.time()
                            self.callback(self.value)
                except Exception:
                    break  # устройство отвалилось — ждём нового
                time.sleep(0.2)


# ---------------------------------------------------------------- gamepad
class GamepadBattery(threading.Thread):
    """DS4 по Bluetooth.

    Полные отчёты 0x11 включаются так же, как в DS4Windows: прочитать
    калибровку (feature 0x05) и послать output-пакет 0x11 с CRC32.
    Заряд в отчёте 0x11: байт[32], младший ниббл = уровень 0..11.
    Процент как в Steam: lvl*10+5, уровни 10 и 11 = 100%.
    """

    ENABLE_SECS = 2.5     # сколько держим output-поток при включении
    KICK_EVERY = 20.0     # пауза между попытками, если 0x11 не пошли
    IDLE_TIMEOUT = 2.0    # столько ждём 0x11 после калибровки
    POLL = 0.004          # 250 Гц, как у DS4Windows

    def __init__(self, callback):
        super().__init__(daemon=True)
        self.callback = callback
        self.value = None
        self.last_seen = 0.0
        self._last_cb = 0.0
        self._packets = None

    # -- служебное --------------------------------------------------
    @staticmethod
    def _packet(flags, color=(0, 0, 255)):
        """BT output 0x11 (78 байт) + CRC32 по первым 74."""
        pkt = bytearray(78)
        pkt[0] = 0x11
        pkt[1] = 0xC0
        pkt[3] = flags          # 0x01 rumble, 0x02 LED, 0x04 flash
        pkt[4] = 0x04
        pkt[8], pkt[9], pkt[10] = color
        crc = binascii.crc32(b"\xa2" + bytes(pkt[:74])) & 0xFFFFFFFF
        pkt[74:78] = crc.to_bytes(4, "little")
        return bytes(pkt)

    def _get_packets(self):
        if self._packets is None:
            # сначала без LED (подсветку не трогаем), потом с ней
            self._packets = (self._packet(0x01), self._packet(0x07))
        return self._packets

    @staticmethod
    def _find():
        return find(lambda x: x["vendor_id"] == 0x054C
                    and x["product_id"] == 0x09CC
                    and x["usage_page"] == 0x0001)

    def _writer(self, dev, pkt, stop):
        while not stop.is_set():
            try:
                dev.write(pkt)
            except Exception:
                return
            time.sleep(self.POLL)

    def _set_level(self, lvl):
        pct = 100 if lvl >= 10 else min(100, lvl * 10 + 5)
        changed = pct != self.value
        self.value = pct
        self.last_seen = time.time()
        if changed or time.time() - self._last_cb > 5:
            self._last_cb = time.time()
            self.callback(pct)

    # -- основной цикл ----------------------------------------------
    def run(self):
        while True:
            d = self._find()
            if not d:
                time.sleep(1)
                continue
            dev = None
            try:
                dev = hid.device()
                dev.open_path(d["path"])
                dev.set_nonblocking(True)
            except Exception:
                dev = None
            if dev is not None:
                try:
                    self._serve(dev)
                except Exception:
                    pass  # отвалился — ждём нового подключения
                try:
                    dev.close()
                except Exception:
                    pass
            time.sleep(1)

    def _serve(self, dev):
        # Без чтения калибровки DS4 не шлёт полные отчёты 0x11
        try:
            dev.get_feature_report(0x05, 64)
        except Exception:
            pass

        packets = self._get_packets()
        last_11 = 0.0
        last_kick = -1e9
        kick_at = 0.0
        stop = None
        attempt = 0
        next_presence = 0.0

        while True:
            now = time.time()
            if now >= next_presence:
                next_presence = now + 2.0
                if self._find() is None:
                    return

            if stop is not None and now - kick_at > self.ENABLE_SECS:
                stop.set()
                stop = None

            if (stop is None and now - last_11 > self.IDLE_TIMEOUT
                    and now - last_kick > self.KICK_EVERY):
                last_kick = now
                kick_at = now
                stop = threading.Event()
                threading.Thread(
                    target=self._writer,
                    args=(dev, packets[attempt % len(packets)], stop),
                    daemon=True).start()
                attempt += 1

            r = dev.read(600)
            if r and len(r) > 34:
                b = bytes(r)
                if b[0] == 0x11:
                    last_11 = now
                    self._set_level(b[32] & 0x0F)
            else:
                time.sleep(0.003)


# ---------------------------------------------------------------- headset
# ---------------------------------------------------------------- наушники
# Razer Barracuda X 2.4 (1532:0550, мост YS-Tech):
#   команда Airoha "50 41 …" → ответ "50 49 …"
#   в кадре: [0]=50 [1]=49, длина payload в [8..9] LE, payload начинается с [10]
#   заряд: семейство 0x08, регистр 0x21 → 0..100 в первом байте значения
#   перед чтением донгл переводится в remote-режим (0x0E:0xE1=1), после — обратно.

_HS_VID, _HS_PID = 0x1532, 0x0550
_HS_REPORT = 0x02
_HS_LEN = 64


def _crc16_xmodem(data):
    crc = 0
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else (crc << 1)
            crc &= 0xFFFF
    return crc


class _HsFrames:
    """Склеивает кадры 50 49 из кусков потока (кадр может быть разрезан между отчётами)."""

    def __init__(self):
        self.buf = b""

    def feed(self, data):
        self.buf += data
        out = []
        while True:
            start = self.buf.find(b"\x50\x49")
            if start < 0:
                self.buf = self.buf[-1:] if self.buf.endswith(b"\x50") else b""
                return out
            self.buf = self.buf[start:]
            if len(self.buf) < 10:
                return out
            end = 10 + (self.buf[8] | self.buf[9] << 8)
            if len(self.buf) < end:
                return out
            out.append(self.buf[:end])
            self.buf = self.buf[end:]


class _HsDongle:
    """Одно соединение с донглом: отправка команд и разбор ответов."""

    def __init__(self, path):
        self.frames = _HsFrames()
        self.hid = hid.device()
        self.hid.open_path(path)
        self.seq = 0

    def close(self):
        try:
            self.hid.close()
        except Exception:
            pass

    def _frames(self, timeout_ms):
        r = self.hid.read(_HS_LEN, max(1, int(timeout_ms)))
        if not r or r[0] != _HS_REPORT:
            return []
        return self.frames.feed(bytes(r[2:2 + r[1]]))

    def _send_command(self, payload):
        frame = bytearray(_HS_LEN)
        frame[0:3] = (_HS_REPORT, 0x80, len(payload))
        frame[5:5 + len(payload)] = payload
        crc = _crc16_xmodem(frame)  # crc считается при нулевых байтах 3-4
        frame[3], frame[4] = crc & 0xFF, crc >> 8
        for attempt in range(5):
            if attempt:
                time.sleep(0.05)
            self.hid.write(bytes(frame))
            status = self.hid.get_input_report(_HS_REPORT, _HS_LEN)
            if len(status) < 2 or status[1] not in (ord("O"), ord("F")):
                return False
            if status[1] == ord("O"):
                return True
        return False

    def _send(self, group, body, matches, timeout=1.5):
        self.seq = self.seq % 127 + 1
        seq = self.seq
        if not self._send_command(bytes([0x50, 0x41, group, seq, *body])):
            return None
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for f in self._frames((deadline - time.monotonic()) * 1000):
                if len(f) >= 12 and matches(f, seq):
                    return f
        return None

    def _remote_mode(self, on):
        return self._send(0x0E, [0x02, 0xE1, int(on)],
                          lambda f, seq: f[10] == 0x0E and f[11] == 0x80 | seq)

    def battery(self):
        """(процент, в_зарядке) или None, если наушники молчат."""
        r = self._remote_mode(True)
        if r is None or r[12] != 0:
            return None
        try:
            pct = self._send(0x08, [0x03, 0x21, 0x00, 0x00],
                             lambda f, seq: f[2] == 0x08 and f[10] == 0x21 and f[11] == 0x01)
            cable = self._send(0x08, [0x03, 0x2A, 0x00, 0x00],
                               lambda f, seq: f[2] == 0x08 and f[10] == 0x2A and f[11] == 0x01)
        finally:
            self._remote_mode(False)
        if pct is None or len(pct) < 14 or pct[12] < 1 or pct[13] > 100:
            return None
        charging = cable is not None and len(cable) > 13 and cable[13] == 0x01
        return pct[13], charging


class HeadsetListener(threading.Thread):
    """Раз в POLL секунд читает реальный заряд наушников по протоколу донгла."""

    POLL = 30.0
    RETRY = 5.0

    def __init__(self, callback):
        super().__init__(daemon=True)
        self.callback = callback

    @staticmethod
    def _path():
        return next((d["path"] for d in hid.enumerate()
                     if d["vendor_id"] == _HS_VID
                     and d["product_id"] == _HS_PID
                     and d["usage_page"] == 0xFF00), None)

    def run(self):
        while True:
            path = self._path()
            if path is None:
                time.sleep(self.RETRY)
                continue
            dev = None
            try:
                dev = _HsDongle(path)
                res = dev.battery()
            except Exception:
                res = None
            finally:
                if dev is not None:
                    dev.close()
            if res is None:
                time.sleep(self.RETRY)
            else:
                pct, charging = res
                self.callback(pct, "в зарядке" if charging else "от батареи")
                time.sleep(self.POLL)


# ---------------------------------------------------------------- generic HID
# Универсальный режим: если устройство отдаёт заряд стандартным полем HID
# (Generic Device Controls → Battery Strength, Usage Page 0x06 / Usage 0x20),
# приложение найдёт его само — без записи модели в код.
_BATT_USAGES = {
    (0x06, 0x20),   # Battery Strength
    (0x85, 0x65),   # Battery System → Absolute State of Charge
    (0x85, 0x66),   # Battery System → Relative State of Charge
}

# устройства, у которых заряд читается своим протоколом — их не трогаем
_KNOWN_IDS = {
    (0x3554, 0xFA09),   # клавиатура
    (0x1D57, 0xFA60),   # мышь
    (0x054C, 0x09CC),   # DualShock 4
    (0x1532, 0x0550),   # наушники
}


def _parse_descriptor(desc):
    """Разбирает HID report descriptor.

    Возвращает (fields, lengths):
      fields  — поля вводов/feature-отчётов с битовым смещением и usage;
      lengths — размер отчёта в байтах: {(report_id, kind): bytes}.
    """
    page = rid = rsize = rcount = 0
    lmin = lmax = 0
    usages = []
    umin = umax = None
    stack = []
    offs = {}
    lengths = {}
    fields = []
    i, n = 0, len(desc)

    while i < n:
        p = desc[i]
        if p == 0xFE:                      # long item — пропускаем
            if i + 2 >= n:
                break
            i += 3 + desc[i + 1]
            continue
        size = (0, 1, 2, 4)[p & 3]
        typ = (p >> 2) & 3
        tag = p >> 4
        raw = bytes(desc[i + 1:i + 1 + size])
        val = int.from_bytes(raw, "little")
        i += 1 + size

        if typ == 1:                       # global
            if tag == 0x0:
                page = val
            elif tag == 0x1:
                lmin = int.from_bytes(raw, "little", signed=True)
            elif tag == 0x2:
                lmax = int.from_bytes(raw, "little", signed=True)
            elif tag == 0x7:
                rsize = val
            elif tag == 0x8:
                rid = val
            elif tag == 0x9:
                rcount = val
            elif tag == 0xA:
                stack.append((page, rid, rsize, rcount, lmin, lmax))
            elif tag == 0xB and stack:
                page, rid, rsize, rcount, lmin, lmax = stack.pop()
            continue

        if typ == 2:                       # local
            if tag == 0x0:
                if size == 4:
                    usages.append((val >> 16, val & 0xFFFF))
                else:
                    usages.append((page, val))
            elif tag == 0x1:
                umin = val
            elif tag == 0x2:
                umax = val
            continue

        # main: input / output / feature / collection
        kind = {0x8: "in", 0x9: "out", 0xB: "feat"}.get(tag)
        if kind:
            key = (rid, kind)
            start = offs.get(key, 0)
            constant = bool(val & 0x01)
            variable = bool(val & 0x02)
            for k in range(rcount):
                if constant or not variable:
                    continue               # константы и массивы нам не нужны
                if len(usages) > 1:
                    u = usages[k] if k < len(usages) else usages[-1]
                elif usages:
                    u = usages[0]
                elif umin is not None:
                    u = (page, umin + k)
                else:
                    u = (page, 0)
                fields.append({
                    "kind": kind, "rid": rid,
                    "off": start + k * rsize, "size": rsize,
                    "usage": u, "lmin": lmin, "lmax": lmax,
                })
            end = start + rcount * rsize
            offs[key] = end
            lengths[key] = max(lengths.get(key, 0), (end + 7) // 8)

        # локальные элементы действуют только до следующего main item
        usages = []
        umin = umax = None

    return fields, lengths


def _battery_fields(fields):
    return [f for f in fields if f["usage"] in _BATT_USAGES]


def _field_value(buf, f):
    """Выдёргивает значение поля из отчёта (с учётом report id и битов)."""
    buf = bytes(buf)
    if f["rid"]:
        if not buf or buf[0] != f["rid"]:
            return None
        buf = buf[1:]
    off = f["off"]
    byte = off // 8
    shift = off % 8
    need = byte + (shift + f["size"] + 7) // 8
    if len(buf) < need:
        return None
    chunk = int.from_bytes(buf[byte:need], "little")
    return (chunk >> shift) & ((1 << f["size"]) - 1)


def _field_percent(f, raw):
    lo, hi = f["lmin"], f["lmax"]
    if hi > lo and lo <= raw <= hi:
        pct = (raw - lo) * 100.0 / (hi - lo)
        return max(0, min(100, int(round(pct))))
    if 0 <= raw <= 100:
        return raw
    if hi <= lo and 0 <= raw <= 255:
        return max(0, min(100, int(round(raw * 100.0 / 255.0))))
    return None


class GenericBattery(threading.Thread):
    """Ищет любые HID-устройства со стандартным полем заряда.

    По умолчанию HID-устройства не обязаны отдавать заряд, но те, что отдают,
    почти всегда используют Battery Strength (0x06/0x20) — либо во входном,
    либо в feature-отчёте. Такие устройства добавляются в окно автоматически.
    """

    SCAN = 5.0          # период поиска/опроса
    READ_WINDOW = 0.35  # сколько слушаем входные отчёты за один заход

    def __init__(self, on_found, on_lost, on_value):
        super().__init__(daemon=True)
        self.on_found = on_found
        self.on_lost = on_lost
        self.on_value = on_value
        self._rows = set()
        self.present = set()

    @staticmethod
    def _uid(pair, group):
        serial = next((d.get("serial_number") or "" for d in group
                       if d.get("serial_number")), "")
        name = next((d.get("product_string") or "" for d in group
                     if d.get("product_string")), "")
        return "%04X:%04X:%s" % (pair[0], pair[1], serial or name or "hid")

    @staticmethod
    def _describe(pair, group):
        name = next((d.get("product_string") or "" for d in group
                     if d.get("product_string")), "")
        if not name:
            name = "HID %04X:%04X" % pair
        pages = {(d["usage_page"], d.get("usage")) for d in group}
        if (0x01, 0x06) in pages:
            kind = "kb"
        elif (0x01, 0x02) in pages:
            kind = "ms"
        elif (0x01, 0x05) in pages:
            kind = "gp"
        else:
            kind = "bat"
        return name, kind

    def _read(self, dev, fields, lengths):
        inputs = [f for f in fields if f["kind"] == "in"]
        if inputs:
            try:
                dev.set_nonblocking(True)
            except Exception:
                pass
            deadline = time.monotonic() + self.READ_WINDOW
            last = None
            while time.monotonic() < deadline:
                try:
                    r = dev.read(64, 50)
                except Exception:
                    break
                if not r:
                    continue
                for f in inputs:
                    v = _field_value(r, f)
                    if v is None:
                        continue
                    pct = _field_percent(f, v)
                    if pct is not None:
                        last = pct
            if last is not None:
                return last

        for f in fields:
            if f["kind"] != "feat":
                continue
            rid = f["rid"]
            size = lengths.get((rid, "feat"), 0) + 1
            try:
                r = dev.get_feature_report(rid, max(2, size))
            except Exception:
                continue
            v = _field_value(r, f)
            if v is None:
                continue
            pct = _field_percent(f, v)
            if pct is not None:
                return pct
        return None

    def run(self):
        while True:
            seen = set()
            try:
                devs = hid.enumerate()
            except Exception:
                devs = []
            groups = {}
            for d in devs:
                pair = (d["vendor_id"], d["product_id"])
                if pair in _KNOWN_IDS:
                    continue
                groups.setdefault(pair, []).append(d)

            for pair, group in groups.items():
                uid = self._uid(pair, group)
                if uid in seen:
                    continue
                dev = None
                try:
                    dev = hid.device()
                    dev.open_path(group[0]["path"])
                    fields, lengths = _parse_descriptor(
                        dev.get_report_descriptor())
                    bat = _battery_fields(fields)
                    if not bat:
                        dev.close()
                        dev = None
                        continue
                except Exception:
                    if dev is not None:
                        try:
                            dev.close()
                        except Exception:
                            pass
                    continue

                try:
                    if uid not in self._rows:
                        name, kind = self._describe(pair, group)
                        self._rows.add(uid)
                        self.present.add(uid)
                        self.on_found(uid, name, kind)
                    pct = self._read(dev, bat, lengths)
                    if pct is not None:
                        self.on_value(uid, pct)
                    seen.add(uid)
                finally:
                    try:
                        dev.close()
                    except Exception:
                        pass

            for uid in list(self._rows - seen):
                self._rows.discard(uid)
                self.present.discard(uid)
                self.on_lost(uid)

            time.sleep(self.SCAN)


# ---------------------------------------------------------------- GUI
# как понять, что устройство ещё подключено (для скрытия строк)
PRESENT = {
    "kb": lambda x: x["vendor_id"] == 0x3554
                    and x["product_id"] == 0xFA09,
    "ms": lambda x: x["vendor_id"] == 0x1D57
                    and x["product_id"] == 0xFA60
                    and x["usage_page"] == 0x000A,
    "gp": lambda x: x["vendor_id"] == 0x054C
                    and x["product_id"] == 0x09CC,
    "hs": lambda x: x["vendor_id"] == 0x1532
                    and x["product_id"] == 0x0550,
}

BG = "#0c100c"          # почти чёрный, чуть светлее
GREEN = "#39ff6a"       # неоновый зелёный
GREEN_DIM = "#1f9e46"
TEXT = "#baf7c4"        # бледно-зелёный текст
AMBER = "#ffb347"
RED = "#ff5555"

LOW_LEVELS = (15, 10)   # пороги предупреждений
TOAST_MS = 4000         # сколько висит плашка


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Заряд периферии")
        self.resizable(False, False)
        self.configure(bg=BG)
        self.rows = {}
        self.row_frames = {}
        self._icons = {}
        self._names = {}
        self._kinds = {}
        self._warned = {}
        self._last_pct = {}
        self._toasts = []
        self._tray = None
        self._bells = {}
        self._settings = load_settings()
        muted = self._settings.get("muted")
        self._muted = set(m for m in muted if isinstance(m, str)) \
            if isinstance(muted, list) else set()
        self._style()
        try:
            self.iconbitmap(ICON_PATH)
        except Exception:
            pass
        self._build()
        self._dark_titlebar()
        self.protocol("WM_DELETE_WINDOW", self._hide_to_tray)
        self.bind("<Unmap>", self._on_unmap)
        self._init_tray()
        self._mouse = MouseBattery(self._set_mouse)
        self._mouse.start()
        self._gamepad = GamepadBattery(self._set_gamepad)
        self._gamepad.start()
        self._headset = HeadsetListener(self._set_headset)
        self._headset.start()
        self._generic = GenericBattery(
            self._generic_found, self._generic_lost, self._generic_value)
        self._generic.start()
        self._poll_keyboard()
        self.update_idletasks()
        self._check_presence()
        self.after(REFRESH_SEC * 1000, self._tick)

    # -- трей -----------------------------------------------------------
    def _init_tray(self):
        if pystray is None or _PILImage is None:
            self._tray = None
            return
        try:
            image = _PILImage.open(ICON_PATH).convert("RGBA")
        except Exception:
            image = _PILImage.new("RGBA", (64, 64), (12, 16, 12, 255))
        menu = pystray.Menu(
            pystray.MenuItem("Открыть", self._tray_restore, default=True),
            pystray.MenuItem("Выход", self._tray_quit),
        )
        tray = pystray.Icon("battery_monitor", image,
                            "Заряд периферии", menu)
        self._tray = tray
        threading.Thread(target=tray.run, daemon=True).start()

    def _tray_restore(self, icon=None, item=None):
        self.after(0, self._restore)

    def _tray_quit(self, icon=None, item=None):
        self.after(0, self._quit)

    def _restore(self):
        try:
            self.deiconify()
            self.state("normal")
            self.lift()
            self.focus_force()
        except tk.TclError:
            pass

    def _hide_to_tray(self):
        if self._tray is None:
            self.iconify()
        else:
            self.withdraw()

    def _on_unmap(self, event):
        if event.widget is not self:
            return
        if self._tray is not None and self.state() == "iconic":
            self.after(0, self._hide_to_tray)

    def _quit(self):
        tray = self._tray
        self._tray = None
        if tray is not None:
            try:
                tray.stop()
            except Exception:
                pass
        for win in list(self._toasts):
            self._close_toast(win)
        try:
            self.destroy()
        except tk.TclError:
            pass

    def _dark_titlebar(self):
        """Чёрно-зелёная рамка окна через DWM (Win10 20H1+)."""
        if not ctypes:
            return
        try:
            self.update_idletasks()
            hwnd = ctypes.windll.user32.GetParent(self.winfo_id())
            if not hwnd:
                return
            color = ctypes.c_int(0x000C100C)  # COLORREF = 0x00BBGGRR
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, 35, ctypes.byref(color), ctypes.sizeof(color))
        except Exception:
            pass

    def _style(self):
        st = ttk.Style(self)
        try:
            st.theme_use("clam")
        except tk.TclError:
            pass
        st.configure(".", background=BG, foreground=TEXT,
                     bordercolor=GREEN_DIM, lightcolor=BG, darkcolor=BG,
                     focuscolor=GREEN)
        st.configure("TFrame", background=BG)
        st.configure("TLabel", background=BG, foreground=TEXT)
        st.configure("Hdr.TLabel", background=BG, foreground=GREEN,
                     font=("Segoe UI", 13, "bold"))
        st.configure("Pct.TLabel", background=BG, foreground=GREEN)
        st.configure("Green.Horizontal.TProgressbar",
                     troughcolor="#151b15", background=GREEN,
                     bordercolor=GREEN_DIM, lightcolor=GREEN,
                     darkcolor=GREEN, borderwidth=1)

    def _build(self):
        header = ttk.Label(self, text="🔋 Заряд устройств",
                           style="Hdr.TLabel")
        header.pack(anchor="w", padx=14, pady=(12, 6))
        for key, icon, name in (
                ("kb", "⌨", "VALOR APEX75PRO"),
                ("ms", "🖱", "Attack Shark X11"),
                ("gp", "🎮", "Wireless Controller"),
                ("hs", "🎧", "Razer Barracuda X 2.4")):
            self._make_row(key, key, icon, name)

        self._spacer = ttk.Frame(self, height=10)
        self._spacer.pack(fill="x")

    def _icon(self, kind):
        if kind in self._icons:
            return self._icons[kind]
        try:
            photo = tk.PhotoImage(file=os.path.join(ICON_DIR, kind + ".png"))
        except Exception:
            photo = None
        self._icons[kind] = photo
        return photo

    def _make_row(self, key, icon_kind, icon_text, name, before=None):
        row = ttk.Frame(self)
        if before is None:
            row.pack(fill="x", padx=14, pady=3)
        else:
            row.pack(fill="x", padx=14, pady=3, before=before)
        photo = self._icon(icon_kind)
        if photo is not None:
            ttk.Label(row, image=photo).pack(side="left", padx=(0, 10))
        else:
            ttk.Label(row, text=icon_text,
                      font=("Segoe UI Emoji", 14)).pack(side="left", padx=(0, 10))
        self._names[key] = name
        self._kinds[key] = icon_kind
        if len(name) > 22:
            name = name[:21] + "…"
        ttk.Label(row, text=name, width=22, anchor="w",
                  font=("Segoe UI", 10)).pack(side="left")
        bar = ttk.Progressbar(row, length=124, maximum=100,
                              style="Green.Horizontal.TProgressbar")
        bar.pack(side="left", padx=6)
        lbl = ttk.Label(row, text="…", width=7, anchor="w",
                        style="Pct.TLabel", font=("Segoe UI", 11, "bold"))
        lbl.pack(side="left")
        bell = tk.Label(row, bg=BG, cursor="hand2")
        bell.pack(side="left", padx=(2, 0))
        bell.bind("<Button-1>", lambda e, k=key: self._toggle_mute(k))
        self._bells[key] = bell
        self._render_bell(key)
        self.rows[key] = (bar, lbl)
        self.row_frames[key] = row
        return row

    # -- уведомления по устройствам -------------------------------------
    def _render_bell(self, key):
        bell = self._bells.get(key)
        if bell is None:
            return
        off = key in self._muted
        photo = self._icon("bell_off" if off else "bell_on")
        if photo is not None:
            bell.configure(image=photo, text="")
            bell._img = photo
        else:
            bell.configure(text="🔕" if off else "🔔",
                           fg=GREEN_DIM if off else GREEN,
                           font=("Segoe UI Emoji", 11))

    def _toggle_mute(self, key):
        if key in self._muted:
            self._muted.discard(key)
            # при включении уведомлений заново проверяем текущий заряд
            self._warned.pop(key, None)
            self._last_pct.pop(key, None)
        else:
            self._muted.add(key)
            self._drop_toasts(key)
        self._render_bell(key)
        self._settings["muted"] = sorted(self._muted)
        save_settings(self._settings)

    def _drop_toasts(self, key):
        for win in [w for w in self._toasts
                    if getattr(w, "_bm_key", None) == key]:
            self._close_toast(win)

    # -- универсальные устройства (найдены по стандартному HID-полю) -----
    def _generic_found(self, uid, name, kind):
        self.after(0, self._add_generic_row, uid, name, kind)

    def _generic_lost(self, uid):
        self.after(0, self._hide_generic_row, uid)

    def _generic_value(self, uid, pct):
        self.after(0, self._set, uid, pct)

    def _add_generic_row(self, uid, name, kind):
        if uid in self.rows:
            frame = self.row_frames[uid]
            if not frame.winfo_ismapped():
                frame.pack(fill="x", padx=14, pady=3, before=self._spacer)
            return
        self._make_row(uid, kind, "🔋", name, before=self._spacer)

    def _hide_generic_row(self, uid):
        frame = self.row_frames.get(uid)
        if frame is not None and frame.winfo_ismapped():
            frame.pack_forget()

    def _set(self, key, pct):
        if key not in self.rows:
            return
        bar, lbl = self.rows[key]
        if pct is None:
            lbl.config(text="нет связи")
            bar["value"] = 0
            return
        pct = max(0, min(100, pct))
        bar["value"] = pct
        lbl.config(text="%d%%" % pct)
        color = GREEN if pct > 30 else ("#ffb347" if pct > 15 else "#ff5555")
        try:
            lbl.configure(foreground=color)
        except tk.TclError:
            pass
        self._check_low(key, pct)

    def _check_low(self, key, pct):
        """Плашка в правом нижнем углу при переходе через 15% и 10%."""
        last = self._last_pct.get(key)
        self._last_pct[key] = pct
        warned = self._warned.setdefault(key, set())
        if pct > 20:
            warned.clear()

        if last is None:
            if pct <= 10:
                warned.update((10, 15))
                self._notify_low(key, pct, 10)
            elif pct <= 15:
                warned.add(15)
                self._notify_low(key, pct, 15)
            return

        for level in sorted(LOW_LEVELS):
            if last > level >= pct:
                if level not in warned:
                    warned.update(x for x in LOW_LEVELS if x >= level)
                    self._notify_low(key, pct, level)
                break

    def _notify_low(self, key, pct, level):
        if key in self._muted:
            return
        if threading.current_thread() is threading.main_thread():
            self._show_toast(key, pct, level)
        else:
            self.after(0, self._show_toast, key, pct, level)

    def _show_toast(self, key, pct, level):
        if key not in self._names:
            return
        name = self._names[key]
        if len(name) > 28:
            name = name[:27] + "…"
        accent = RED if level <= 10 else AMBER
        photo = self._icon(self._kinds.get(key, "bat"))

        win = tk.Toplevel(self)
        win.withdraw()
        win.overrideredirect(True)
        win._bm_key = key
        try:
            win.attributes("-topmost", True)
            win.attributes("-alpha", 0.97)
        except tk.TclError:
            pass
        win.configure(bg=accent)

        box = tk.Frame(win, bg=BG)
        box.pack(padx=1, pady=1)
        row = tk.Frame(box, bg=BG)
        row.pack(padx=12, pady=10)

        if photo is not None:
            tk.Label(row, image=photo, bg=BG).pack(side="left", padx=(0, 10))
        text = tk.Frame(row, bg=BG)
        text.pack(side="left")
        tk.Label(text, text=name, bg=BG, fg=TEXT, anchor="w",
                 font=("Segoe UI", 10, "bold")).pack(anchor="w")
        caption = "критический заряд" if level <= 10 else "низкий заряд"
        tk.Label(text, text="%s · %d%%" % (caption, pct), bg=BG, fg=accent,
                 anchor="w", font=("Segoe UI", 9)).pack(anchor="w")
        close = tk.Label(row, text="✕", bg=BG, fg=GREEN_DIM,
                         font=("Segoe UI", 9))
        close.pack(side="right", padx=(12, 0))
        close.bind("<Button-1>", lambda e: self._close_toast(win))
        win.bind("<Button-1>", lambda e: self._close_toast(win))

        self._toasts.append(win)
        win.update_idletasks()
        self._place_toasts()
        win.deiconify()
        win.after(TOAST_MS, lambda: self._close_toast(win))

    def _place_toasts(self):
        left, top, right, bottom = self._workarea()
        margin, gap = 18, 10
        y = bottom - margin
        for win in reversed(self._toasts):
            try:
                if not win.winfo_exists():
                    continue
                win.update_idletasks()
                w = win.winfo_reqwidth()
                h = win.winfo_reqheight()
                y -= h
                win.geometry("+%d+%d" % (right - margin - w, y))
                y -= gap
            except tk.TclError:
                continue

    def _close_toast(self, win):
        try:
            if win in self._toasts:
                self._toasts.remove(win)
            win.destroy()
        except tk.TclError:
            pass
        self._place_toasts()

    def _workarea(self):
        """Рабочая область экрана без панели задач."""
        if ctypes:
            try:
                class _R(ctypes.Structure):
                    _fields_ = [("left", ctypes.c_long),
                                ("top", ctypes.c_long),
                                ("right", ctypes.c_long),
                                ("bottom", ctypes.c_long)]
                r = _R()
                if ctypes.windll.user32.SystemParametersInfoW(
                        0x0030, 0, ctypes.byref(r), 0):
                    return r.left, r.top, r.right, r.bottom
            except Exception:
                pass
        return 0, 0, self.winfo_screenwidth(), self.winfo_screenheight()

    def _set_mouse(self, pct):
        self._set("ms", pct)

    def _set_gamepad(self, pct):
        self._set("gp", pct)

    def _set_headset(self, pct, raw):
        self._set("hs", pct)

    def _poll_keyboard(self):
        def job():
            pct = read_keyboard_battery()
            if pct is not None:
                self._set("kb", pct)
        threading.Thread(target=job, daemon=True).start()

    def _check_presence(self):
        """Строка устройства исчезает, когда его отключили."""
        devs = hid.enumerate()
        keys = list(PRESENT)
        for i, key in enumerate(keys):
            frame = self.row_frames[key]
            present = any(PRESENT[key](x) for x in devs)
            mapped = frame.winfo_ismapped()
            if present and not mapped:
                nxt = next((self.row_frames[k] for k in keys[i + 1:]
                            if self.row_frames[k].winfo_ismapped()), self._spacer)
                frame.pack(fill="x", padx=14, pady=3, before=nxt)
            elif not present and mapped:
                frame.pack_forget()

    def _tick(self):
        self._poll_keyboard()
        self._check_presence()
        # мышь: если молчит >60 сек — помечаем
        now = time.time()
        if self._mouse.last_seen and now - self._mouse.last_seen > 60:
            self._set("ms", self._mouse.value)
            self.rows["ms"][1].config(text="💤 спит")
        # геймпад молчит, пока его не трогают
        if self._gamepad.last_seen and now - self._gamepad.last_seen > 120:
            self._set("gp", self._gamepad.value)
            self.rows["gp"][1].config(text="💤 спит")
        self.after(REFRESH_SEC * 1000, self._tick)


def main():
    app = App()
    app.mainloop()


if __name__ == "__main__":
    main()
