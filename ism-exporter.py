#!/usr/bin/env python3
"""
ism-exporter: tail-читает сервисные логи декодера ISM (rtl_433 внутри OpenWebRX+,
см. METEO-6) и поддерживает prometheus-node-exporter textfile-коллектор .prom файл
с показаниями "опорного" датчика температуры - самого стабильно принимаемого за
последнее окно. Формат .prom совместим с meteo-exporter.sh: aprs-beacon.py читает
те же метрики meteo_* и шлёт их погодным маячком (METEO-2).

Вход: ISM_DECODE_DIR (по умолчанию /var/lib/openwebrx/decodes), куда OpenWebRX+
пишет файлы вида ISM-261118-183005-433920.txt - по одной записи на строку.
Записи - это str() от dict (IsmParser пишет repr, не JSON), поэтому каждая строка
парсится сначала как JSON, затем как python-literal.

Опорный датчик: записи группируются по (model, id) и в пределах окна ISM_WINDOW_S
ранжируются по числу декодов (freshness как tie-break). Сдох датчик - счётчик
за окно обнулился, следующий по стабильности занимает его место сам; свежесть
meteo_last_reading_timestamp_seconds определяет сам aprs-beacon (STALE_AFTER_S).

Свой датчик (Chatthen-RTH13): rtl_433 его протокол не знает, поэтому в стеке
openwebrx rtl_433 запущен через обёртку с flex-декодером (см. rth13_decode).
Датчик передаёт при изменении температуры на 0,5 °C, а когда она почти не меняется -
раз в час (замер 2026-12-14: десять передач подряд, паузы между соседними ~62 мин);
паузы от ~1 мин
до часа, по числу декодов за окно он всегда проигрывал бы соседским. Поэтому
свой датчик берётся по свежести: последнее показание не старше ISM_OWN_MAX_AGE_S
(по умолчанию 2 ч), старше - соседи, как раньше. Вместе с показанием пишется
meteo_reading_max_age_seconds - сколько aprs-beacon может считать его свежим
(для соседских - те же 300 с, что были зашиты в маяке).

Давления у ISM-датчиков почти никогда нет, влажность - примерно у половины:
эти метрики пишутся только когда источник их действительно даёт, а aprs-beacon.py
(METEO-6-патч) пропускает отсутствующие поля в APRS-пакете.

Запуск - вечный цикл в одном процессе (см. Dockerfile.ism-exporter): свежесть
выхлопа должна переживать паузы между передачами датчиков.
"""

import ast
import glob
import json
import os
import sys
import time
from collections import namedtuple

DECODE_DIR = os.environ.get("ISM_DECODE_DIR", "/var/lib/openwebrx/decodes")
TEXTFILE_DIR = os.environ.get(
    "METEO_TEXTFILE_DIR", "/var/lib/prometheus/node-exporter"
)
PROM_FILE = os.environ.get("ISM_PROM_FILE") or os.path.join(
    TEXTFILE_DIR, "meteo.prom"
)
WINDOW_S = float(os.environ.get("ISM_WINDOW_S", "1800"))
INTERVAL_S = float(os.environ.get("ISM_INTERVAL_S", "5"))
# «Свои» передатчики (см. docstring): приоритет по свежести, а не по числу декодов.
OWN_MODELS = set(
    filter(None, (m.strip() for m in os.environ.get("ISM_OWN_MODELS", "Chatthen-RTH13").split(",")))
)
OWN_MAX_AGE_S = float(os.environ.get("ISM_OWN_MAX_AGE_S", "7200"))
# Остальным - столько же, сколько aprs-beacon считал свежим сам (STALE_AFTER_S):
# пишем в .prom явно, чтобы свежесть любого источника проверялась одним выражением
# time() - meteo_last_reading_timestamp_seconds > meteo_reading_max_age_seconds.
NEIGHBOUR_MAX_AGE_S = float(os.environ.get("ISM_NEIGHBOUR_MAX_AGE_S", "300"))
# Файл при первом взгляде (старт процесса, новый файл, усечение) читается с последних
# TAIL_BYTES, а не с нуля. OpenWebRX+ старые ISM-*.txt не убирает, и на taranai к
# 2026-12-20 накопилось 93 МБ: рестарт под mem_limit 64m убивал экспортер OOM-ом каждые
# 2 с (прошлый процесс выжил лишь потому, что стартовал 28.11 при 4,6 МБ). 1 МиБ - больше
# пяти часов декодов при нынешнем темпе (~8 МБ за двое суток) при окне 30 минут.
TAIL_BYTES = int(os.environ.get("ISM_TAIL_BYTES", str(1 << 20)))
MAX_READ_BYTES = 4 << 20  # догоняем выросший файл кусками, не файлом целиком

Selection = namedtuple("Selection", "key row max_age_s own")  # результат Sensors.select()


def log(msg):
    print(f"ism-exporter: {msg}", file=sys.stderr, flush=True)


def parse_line(line):
    """Одна строка лога -> dict или None (мусор/неполная запись в момент записи).
    Запись flex-декодера своего датчика превращается в обычную запись датчика
    (temperature_C/humidity/id) - или в None, если кадр не прошёл проверку."""
    line = line.strip()
    if not line:
        return None
    for loader in (json.loads, ast.literal_eval):
        try:
            rec = loader(line)
        except (ValueError, SyntaxError):
            continue
        if isinstance(rec, dict) and "model" in rec:
            return rth13_decode(rec) if rec["model"] == RTH13_RAW_MODEL else rec
    return None


def sensor_key(rec):
    """Идентичность передатчика: пара model+id, с fallback на channel/частоту."""
    ident = rec.get("id", rec.get("channel", rec.get("freq", "?")))
    return (str(rec["model"]), str(ident))


def sensor_reading(rec):
    """(temp_c, humidity, pressure_pa) - каждое None, если этого поля нет.
    Часть протоколов rtl_433 отдаёт только Фаренгейт (inFactory-TH и др.),
    конвертируем в Celsius."""
    temp = rec.get("temperature_C")
    if temp is None:
        tf = rec.get("temperature_F")
        if tf is not None:
            temp = (tf - 32) * 5 / 9
    hum = rec.get("humidity")
    pres = rec.get("pressure_hPa")
    if pres is None:
        pres = rec.get("pressure_kPa")
        if pres is not None:
            pres *= 10.0
    if pres is not None:
        pres *= 100.0  # hPa -> Pa
    return temp, hum, pres


# --- Chatthen RTH13: выносной датчик Tuya-метеостанции WS06 ---------------------------------
# rtl_433 (debian/25.12 в образе OpenWebRX+) его не знает, и конфигурационного параметра
# для доп. декодеров у OpenWebRX+ нет: команду rtl_433 он задаёт жёстко. Поэтому в стеке
# openwebrx rtl_433 запущен через обёртку, добавляющую flex-декодер FSK_PCM (s=412), и
# её вывод - «чипы» кадра, по чипу на 412 мкс (F1 = 1, F2 = 0) - разбирается здесь.
# Символ датчика: метка F1 412 мкс и пауза F2 412 мкс («0») или 848 мкс («1»), т.е. в чипах
# «10» = 0, «100» = 1; читается однозначно, потому что символ всегда начинается с 1.
# Протокол разобран 2026-12-05 по логам анализатора rtl_433 (сотни кадров за день) и
# сверен 2026-12-14 и 2026-12-18. Кадр - сразу 80 бит (преамбула, заголовок, нагрузка) и концевой
# маркер; старт-символа перед преамбулой нет: растянутая до ~550 мкс первая метка - это
# первый бит преамбулы. Первая версия ждала лишний символ (и flex-декодер в обёртке
# строился по синтетике с ним) и на живом сигнале не декодировала ничего.
RTH13_RAW_MODEL = "chatthen_rth13"  # имя flex-декодера (n=...) из обёртки
RTH13_MODEL = "Chatthen-RTH13"
RTH13_PREAMBLE = "010101010101" + "0" * 12
RTH13_HEADER = "10101010" + "00010000"  # = 55 50 00 AA 10
RTH13_CRC_POLY = 0x59
RTH13_CRC_XOROUT = 0x23
# 0x20 - первые передачи после перезапуска (счётчик 1-3). Бит 0 - не флаг, а девятый бит
# температуры (см. rth13_decode): перед проверкой флагов он отрезается.
RTH13_TEMP_BIT8 = 0x01  # перенос температуры ×10 через 25,5 °C
RTH13_KNOWN_FLAGS = frozenset((0x00, 0x20))
_rth13_unknown_flags = set()  # предупреждать о незнакомых флагах один раз, а не на кадр


def rth13_crc8(data):
    crc = 0
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = ((crc << 1) ^ RTH13_CRC_POLY) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc ^ RTH13_CRC_XOROUT


def rth13_symbols(chips):
    """Строка чипов -> строка бит символов (без концевого маркера) или None.
    Кадр: 80 бит и концевой маркер - метка 0,8-1,9 мс, т.е. 2-5 чипов «1» подряд.
    Старт-символа нет. В данных два «1» подряд не встречаются (за каждой меткой идёт
    пауза), так что первый же такой стык - маркер."""
    bits, i, n = [], 0, len(chips)
    while i < n:
        if chips[i] != "1":
            return None
        run = 1
        while i + run < n and chips[i + run] == "1":
            run += 1
        if run >= 2:  # концевой маркер
            return "".join(bits)
        zeros = 0
        j = i + 1
        while j < n and chips[j] == "0":
            zeros += 1
            j += 1
        # «10» = 0, «100» = 1; длиннее - не символ
        if zeros in (1, 2) and j < n:
            bits.append("1" if zeros == 2 else "0")
            i = j
        else:
            return None
    return None  # оборван до маркера


def rth13_decode(rec):
    """Запись flex-декодера -> запись датчика в стиле штатных rtl_433 (temperature_C,
    humidity, id, mic) или None: чужой кадр, недекодированный, битый CRC."""
    # rtl_433 отдаёт вывод flex-декодера списком rows ([{"len": 197, "data": "a5…"}] и
    # codes), и OpenWebRX+ IsmParser пишет словарь в файл как есть. Первая версия ждала
    # len/data в корне: фикстура в тестах была собрана руками «в том виде, в каком пишет
    # IsmParser», и 36 живых кадров 2026-12-20 не декодировались ни в что. Кадр этого
    # датчика - всегда одна строка.
    row = rec
    rows = rec.get("rows")
    if isinstance(rows, list) and rows and isinstance(rows[0], dict):
        row = rows[0]
    # rtl_433 печатает строку целыми ниблами (decoder_util.c: 2*(len+3)/8 знаков): когда
    # ниблов нечётное число, hex нечётной длины - такой кадр bytes.fromhex иначе отбрасывает
    # (в захватах 2026-12-05, 14 и 18 таких 30 кадров из 105). Последний нибл дополняем
    # нулями справа.
    hex_str = row.get("data") or ""
    if len(hex_str) % 2:
        hex_str += "0"
    try:
        data = bytes.fromhex(hex_str)
    except ValueError:
        return None
    length = row.get("len")
    if not isinstance(length, int) or not 0 < length <= 8 * len(data):
        return None
    # rtl_433 дополняет последний байт нулями - лишние чипы отрезаем по len
    chips = bin(int.from_bytes(data, "big"))[2:].zfill(8 * len(data))[:length]
    bits = rth13_symbols(chips)
    if bits is None or len(bits) != 80:  # преамбула, заголовок, 5 байт - и маркер
        return None
    frame = bits
    if not frame.startswith(RTH13_PREAMBLE + RTH13_HEADER):
        return None
    # Полезная нагрузка уходит младшим битом вперёд - каждый байт отражается:
    # T×0,1 °C, флаги (0x20 - первые передачи после перезапуска), RH %, счётчик
    # передач (обнуляется при перезапуске), CRC-8 по четырём предыдущим.
    payload = bytes(int(frame[40 + i:48 + i][::-1], 2) for i in range(0, 40, 8))
    temp_raw, flags, hum, counter, crc = payload
    if rth13_crc8(payload[:4]) != crc:
        return None
    # Температура - девять бит: младшие восемь в своём байте, девятый - в бите 0 флагов.
    # 2026-12-18 ежечасный ряд прошёл через границу: +25,5 °C (байт 255, флаги 0x00) →
    # +25,6 °C (байт 0, флаги 0x01) → +25,7 °C (байт 1, флаги 0x01) при непрерывном счётчике
    # 206 → 207 → 208. Значит, кадры 2026-12-14 с флагом 0x01 - это +33,2…+34,0 °C, а не
    # +7,6…+8,4 °C, как их прочитали сначала (по одному байту). Как кодируются отрицательные
    # значения (датчик заявлен до -20 °C), неизвестно: таких кадров не было. Остальные биты
    # флагов не разгадываются - кадр отбрасывается, показание просто не появится, маяк
    # остаётся на соседском датчике.
    rest = flags & ~RTH13_TEMP_BIT8
    if rest not in RTH13_KNOWN_FLAGS:
        if rest not in _rth13_unknown_flags:
            _rth13_unknown_flags.add(rest)
            log(f"RTH13 frame with unknown flags 0x{rest:02X} (temperature byte 0x{temp_raw:02X}) not decoded")
        return None
    temp = ((flags & RTH13_TEMP_BIT8) << 8 | temp_raw) / 10.0
    out = {k: v for k, v in rec.items() if k in ("time", "timestamp")}
    out.update(
        model=RTH13_MODEL,
        # Какие байты заголовка - ID датчика, неизвестно (экземпляр один): берём целиком.
        id=f"{int(frame[:40], 2):010X}",
        temperature_C=temp,
        humidity=hum,
        counter=counter,
        flags=flags,
        mic="CRC",
    )
    return out


class Tailer:
    """Помнит позицию (inode, offset) по каждому файлу каталога, отдаёт новые
    строки. Ротацию OpenWebRX+ (новый ISM-*.txt каждые maxBytes) переживает:
    просто подхватывает следующий файл. При первом взгляде файл читается с
    последних TAIL_BYTES, и строки отдаются по одному файлу за опрос (генератор):
    память ограничена, сколько бы истории ни накопилось в каталоге."""

    def __init__(self, directory):
        self.directory = directory
        self.positions = {}

    def poll(self):
        for path in sorted(glob.glob(os.path.join(self.directory, "ISM-*.txt"))):
            try:
                st = os.stat(path)
            except OSError:
                continue
            inode, offset = self.positions.get(path, (None, 0))
            partial = False
            if inode != st.st_ino or offset > st.st_size:  # первый взгляд или усечение
                inode, offset = st.st_ino, max(0, st.st_size - TAIL_BYTES)
                partial = offset > 0  # строка под отступом почти наверняка начата раньше
            if offset == st.st_size:
                self.positions[path] = (inode, offset)
                continue
            try:
                with open(path, "rb") as f:
                    f.seek(offset)
                    chunk = f.read(min(st.st_size, offset + MAX_READ_BYTES) - offset)
            except OSError:
                continue
            if partial:
                nl = chunk.find(b"\n")
                if nl == -1:  # в хвосте нет ни одной целой строки
                    self.positions[path] = (inode, offset + len(chunk))
                    continue
                offset, chunk = offset + nl + 1, chunk[nl + 1:]
            last_nl = chunk.rfind(b"\n")
            if last_nl != -1:
                for raw in chunk[:last_nl].split(b"\n"):
                    try:
                        yield raw.decode("utf-8")
                    except UnicodeDecodeError:
                        continue
                offset += last_nl + 1
            # хвост без \n - незавершённая строка: позиция осталась на её начале,
            # целиком её дочитает следующий poll
            self.positions[path] = (inode, offset)


class Sensors:
    """Скользящее окно декодов по датчикам + выбор опорного."""

    def __init__(self, window_s):
        self.window_s = window_s
        self.readings = {}  # key -> list[(t, temp, hum, pres)]
        self.own = {}  # то же для своих датчиков, горизонт подлиннее (OWN_MAX_AGE_S)

    def add(self, rec):
        t = float(rec.get("time") or rec.get("timestamp", 0) / 1000.0 or time.time())
        if t < time.time() - max(self.window_s, OWN_MAX_AGE_S):
            return  # старше любого горизонта: история в хвосте файла при старте
        key = sensor_key(rec)
        row = (t,) + sensor_reading(rec)
        self.readings.setdefault(key, []).append(row)
        if key[0] in OWN_MODELS:
            self.own.setdefault(key, []).append(row)
        self.decay()

    def decay(self):
        now = time.time()
        for store, horizon in ((self.readings, now - self.window_s), (self.own, now - OWN_MAX_AGE_S)):
            for key in list(store):
                kept = [r for r in store[key] if r[0] >= horizon]
                if kept:
                    store[key] = kept
                else:
                    del store[key]

    @staticmethod
    def _latest(store, horizon):
        """(key, последнее показание) самого свежего из датчиков не старше horizon,
        только с температурой (погодный маяк без неё бессмыслен)."""
        best_key, best_row = None, None
        for key, rows in store.items():
            if rows[-1][0] < horizon:
                continue
            # Latest row: max t, ties broken by arrival order (rtl_433 logs
            # whole seconds, so two decodes within one second are common).
            last_row = max(enumerate(rows), key=lambda ir: (ir[1][0], ir[0]))[1]
            if last_row[1] is None:
                continue
            if best_row is None or last_row[0] > best_row[0]:
                best_key, best_row = key, last_row
        return best_key, best_row

    def select(self):
        """Опорный датчик: Selection или None.
        Свой - по свежести (см. docstring), остальные ранжируются по числу декодов
        в окне (стабильность приёма), при равенстве - свежее последнее сообщение.
        Кандидаты - только датчики с температурой в последнем показании."""
        own_key, own_row = self._latest(self.own, time.time() - OWN_MAX_AGE_S)
        if own_key is not None:
            return Selection(own_key, own_row, OWN_MAX_AGE_S, True)
        best_key, best_score, best_row = None, (-1, 0), None
        for key, rows in self.readings.items():
            # Latest row: max t, ties broken by arrival order (rtl_433 logs
            # whole seconds, so two decodes within one second are common).
            last_row = max(enumerate(rows), key=lambda ir: (ir[1][0], ir[0]))[1]
            if last_row[1] is None:
                continue
            score = (len(rows), last_row[0])
            if score > best_score:
                best_key, best_score, best_row = key, score, last_row
        if best_key is None:
            return None
        return Selection(best_key, best_row, NEIGHBOUR_MAX_AGE_S, False)


def write_prom(selected, stats):
    lines = []
    if selected:
        (model, ident), (t, temp, hum, pres), max_age, own = selected
        lines.append("# HELP meteo_temperature_celsius Temperature reported by an ISM sensor (rtl_433).")
        lines.append("# TYPE meteo_temperature_celsius gauge")
        lines.append(f"meteo_temperature_celsius {temp}")
        if hum is not None:
            lines.append("# HELP meteo_humidity_percent Relative humidity reported by an ISM sensor (rtl_433).")
            lines.append("# TYPE meteo_humidity_percent gauge")
            lines.append(f"meteo_humidity_percent {hum}")
        if pres is not None:
            lines.append("# HELP meteo_pressure_pascals Atmospheric pressure reported by an ISM sensor (rtl_433).")
            lines.append("# TYPE meteo_pressure_pascals gauge")
            lines.append(f"meteo_pressure_pascals {pres}")
        lines.append("# HELP meteo_last_reading_timestamp_seconds Unix time of the last decoded transmission.")
        lines.append("# TYPE meteo_last_reading_timestamp_seconds gauge")
        lines.append(f"meteo_last_reading_timestamp_seconds {int(t)}")
        # Сколько aprs-beacon может считать это показание свежим: свой датчик шлёт
        # раз в час или при изменении на 0,5 °C, соседские - примерно раз в минуту.
        lines.append("# HELP meteo_reading_max_age_seconds Age up to which aprs-beacon trusts the current reading (own sensors transmit hourly or on a 0.5C change).")
        lines.append("# TYPE meteo_reading_max_age_seconds gauge")
        lines.append(f"meteo_reading_max_age_seconds {int(max_age)}")
        lines.append("# HELP meteo_sensor_own 1 if the selected sensor is our own transmitter, 0 for a neighbour's.")
        lines.append("# TYPE meteo_sensor_own gauge")
        lines.append(f"meteo_sensor_own {1 if own else 0}")
        log(f"selected {model} id={ident}: t={temp} h={hum} p={pres}")
    # HELP/TYPE - по одной на метрику, а не на датчик: второй HELP для того же имени -
    # ошибка формата, и node-exporter выбрасывает ВЕСЬ файл (2026-11-27: четыре датчика
    # в окне на taranai -> meteo_* пропали из Prometheus; маяк работал - он читает файл
    # сам). Сэмплы одной метрики идут подряд, сразу за её TYPE.
    if stats:
        sensors = sorted(stats.items())
        lines.append(f'# HELP rtl433_decodes_total Decodes from this sensor in the last {int(WINDOW_S)}s.')
        lines.append("# TYPE rtl433_decodes_total gauge")
        for (model, ident), rows in sensors:
            lines.append(f'rtl433_decodes_total{{model="{model}",id="{ident}"}} {len(rows)}')
        lines.append("# TYPE rtl433_sensor_last_decode_seconds gauge")
        for (model, ident), rows in sensors:
            last = max(r[0] for r in rows)
            lines.append(f'rtl433_sensor_last_decode_seconds{{model="{model}",id="{ident}"}} {int(last)}')

    os.makedirs(os.path.dirname(PROM_FILE), exist_ok=True)
    tmp = PROM_FILE + ".tmp"
    with open(tmp, "w") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp, PROM_FILE)


def main():
    if not os.path.isdir(DECODE_DIR):
        log(f"decode directory {DECODE_DIR} does not exist")
        return 1
    tailer = Tailer(DECODE_DIR)
    sensors = Sensors(WINDOW_S)
    log(f"tailing {DECODE_DIR}, window {WINDOW_S}s, prom -> {PROM_FILE}")
    while True:
        for line in tailer.poll():
            rec = parse_line(line)
            if rec is not None:
                sensors.add(rec)
        sensors.decay()
        write_prom(sensors.select(), sensors.readings)
        time.sleep(INTERVAL_S)


if __name__ == "__main__":
    sys.exit(main())
