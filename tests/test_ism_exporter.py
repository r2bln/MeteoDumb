#!/usr/bin/env python3
"""Functional tests for ism-exporter.py.

Runs the real script as a subprocess against a temp decode directory: feeds it
ISM-*.txt logs line by line (repr-dicts, exactly what OpenWebRX+ IsmParser
writes), then asserts on the meteo.prom it produced. The script is an endless
loop, so each case starts it, feeds, waits one interval, terminates, reads.
Run: python3 tests/test_ism_exporter.py
"""

import importlib.util
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "ism-exporter.py"


def rth13_crc8(data):
    crc = 0
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = ((crc << 1) ^ 0x59) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc ^ 0x23


def rth13_bits(payload):
    """80 bits of a frame from the five decoded bytes (T x10, flags, RH%, counter,
    CRC): preamble, header, then every byte LSB first."""
    return "010101010101" + "0" * 12 + "10101010" + "00010000" + "".join(f"{b:08b}"[::-1] for b in bytes(payload))


def rth13_chips(bits, marker=4, zeros=7):
    """Frame bits -> (hex, n_bits) of the chip stream rtl_433's FSK_PCM demodulator
    hands over: one chip per 412us, F1=1/F2=0, so a "0" symbol (412us mark, 412us
    space) is 10 and a "1" (848us space) is 100. Then the end marker (a 0.8..1.9ms
    mark = 2..5 chips of 1) and the trailing 3.1ms space, which rtl_433 emits as
    zeros before ending the row. There is no start symbol: the frame begins with
    the preamble (the first mark is often stretched to ~550us, still one chip)."""
    chips = "".join("100" if b == "1" else "10" for b in bits) + "1" * marker + "0" * zeros
    n_bits = len(chips)
    # rtl_433 prints whole nibbles - 2*(len+3)/8 hex digits (decoder_util.c) - so
    # an odd number of nibbles gives an odd-length string.
    chips += "0" * (-len(chips) % 4)
    return f"{int(chips, 2):x}".zfill(len(chips) // 4), n_bits


def rth13_row(temp10, flags, hum, counter, crc=None):
    """Synthetic frame from decoded values -> (hex, n_bits); crc=None computes it."""
    body = bytes((temp10, flags, hum, counter))
    body += bytes((rth13_crc8(body) if crc is None else crc,))
    return rth13_chips(rth13_bits(body))


def rth13_frame(temp, flags, hum, counter, marker, zeros):
    """Decoded values + the shape of the frame end -> (payload, values, len, data):
    the five bytes the sensor sent and the row rtl_433 prints for that frame.
    `temp` is the temperature x10 as a nine-bit value: its low eight bits go to
    the temperature byte, the ninth to bit 0 of the flags."""
    temp_byte, flags = temp & 0xFF, flags | (temp >> 8)
    payload = bytes((temp_byte, flags, hum, counter, rth13_crc8(bytes((temp_byte, flags, hum, counter)))))
    data, nbits = rth13_chips(rth13_bits(payload), marker=marker, zeros=zeros)
    return (payload.hex().upper(), temp / 10, flags, hum, counter, nbits, data)


# One RTH13 row in the form OpenWebRX+ IsmParser writes to ISM-*.txt: rtl_433 nests
# its flex output in "rows", IsmParser adds mode/freq and writes the dict as it got
# it, with "time" converted to ms "timestamp". +4.2C, 62%RH, counter 37.
RTH13_DATA, RTH13_LEN = rth13_row(42, 0x00, 62, 37)
RTH13_TS = 1700000000000
RTH13_OWRX_ROW = str(
    {
        "model": "chatthen_rth13",
        "count": 1,
        "num_rows": 1,
        "rows": [{"len": RTH13_LEN, "data": RTH13_DATA}],
        "codes": ["{%d}%s" % (RTH13_LEN, RTH13_DATA)],
        "mode": "ISM",
        "timestamp": RTH13_TS,
        "freq": 433920000,
    }
)

# RTH13 frames as (payload, temperature C, flags, RH%, counter, len, data): the
# five bytes the sensor sent and the row rtl_433 prints for it. The rows are
# rendered by rth13_chips with the end marker (2..5 chips of 1) and the trailing
# gap zeros varying from frame to frame, as they do over the air. The temperature
# is a nine-bit value x10 (the boundary at 25.5C included); flags 0x20 - first
# transmissions after a reset.
RTH13_FRAMES = [
    rth13_frame(temp, flags, hum, counter, marker, zeros)
    for temp, flags, hum, counter in (
        (42, 0x00, 62, 37),
        (198, 0x00, 32, 24),
        (255, 0x00, 34, 206),
        (256, 0x00, 34, 207),
        (257, 0x00, 33, 208),
        (332, 0x00, 32, 73),
        (83, 0x20, 48, 1),
        (341, 0x20, 50, 2),
    )
    for marker in (2, 3, 4, 5)
    for zeros in (7, 8)
]


def rth13_record(age_s=0, data=RTH13_DATA, length=RTH13_LEN):
    return {
        "timestamp": int((time.time() - age_s) * 1000),
        "model": "chatthen_rth13",
        "count": 1,
        "num_rows": 1,
        "rows": [{"len": length, "data": data}],
        "codes": ["{%d}%s" % (length, data)],
        "mode": "ISM",
        "freq": 433920000,
    }


def neighbour(age_s=5):
    return {"time": int(time.time()) - age_s, "model": "inFactory-TH", "id": 7, "temperature_F": 24.6, "humidity": 91}


def captured_chips(data, nbits):
    """The `len` chips of a captured row, as a '01' string."""
    digits = len(data) + len(data) % 2
    return bin(int.from_bytes(bytes.fromhex(data + "0" * (len(data) % 2)), "big"))[2:].zfill(4 * digits)[:nbits]


def text_format_errors(text):
    """Violations of the Prometheus exposition format in the terms node_exporter's
    textfile collector rejects a file with: HELP/TYPE repeated for a metric name,
    or samples of a metric outside the block opened by its TYPE line. One bad line
    and the collector drops the WHOLE file."""
    errors, help_, type_, block = [], set(), set(), None
    for n, line in enumerate(text.splitlines(), 1):
        parts = line.split()
        if not line.startswith("#"):
            if parts and parts[0].split("{")[0] != block:
                errors.append(f"line {n}: {parts[0]} outside the block of its TYPE line")
            continue
        if len(parts) < 3 or parts[1] not in ("HELP", "TYPE"):
            continue
        seen = help_ if parts[1] == "HELP" else type_
        if parts[2] in seen:
            errors.append(f"line {n}: second {parts[1]} line for metric name {parts[2]}")
        seen.add(parts[2])
        block = parts[2] if parts[1] == "TYPE" else None
    return errors


def load_exporter():
    spec = importlib.util.spec_from_file_location("ism_exporter", SCRIPT)
    exporter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(exporter)
    return exporter


class IsmExporterTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.decode_dir = os.path.join(self.tmp.name, "decodes")
        self.prom = os.path.join(self.tmp.name, "meteo.prom")
        os.makedirs(self.decode_dir)
        self.proc = None

    def tearDown(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            self.proc.wait(timeout=10)

    def start_exporter(self, extra_env=None):
        env = dict(
            os.environ,
            ISM_DECODE_DIR=self.decode_dir,
            ISM_PROM_FILE=self.prom,
            ISM_INTERVAL_S="0.2",
            **(extra_env or {}),
        )
        self.proc = subprocess.Popen(
            [sys.executable, str(SCRIPT)],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def feed(self, name, lines):
        """Append repr-dict lines to a decode file, like IsmParser.writeFile."""
        path = os.path.join(self.decode_dir, name)
        with open(path, "a") as f:
            for d in lines:
                f.write(str(d) + "\n")

    def read_prom(self):
        text = Path(self.prom).read_text()
        # A format error costs the whole file in the textfile collector, so every
        # case asserts on it, not only the multi-sensor one.
        self.assertEqual([], text_format_errors(text))
        values = {}
        for line in text.splitlines():
            parts = line.split()
            if len(parts) == 2 and not line.startswith("#"):
                values[parts[0]] = float(parts[1])
        return values

    def test_selects_most_stable_sensor_and_handles_repr(self):
        # OpenWebRX+ writes str(dict): single quotes, not JSON.
        self.feed(
            "ISM-260101-000000-433920.txt",
            [
                {"time": int(time.time()) - 2, "model": "Nexus-TH", "id": 17, "temperature_C": 4.5, "humidity": 61},
                {"time": int(time.time()) - 1, "model": "Nexus-TH", "id": 17, "temperature_C": 4.6, "humidity": 61},
                {"time": int(time.time()), "model": "Acurite-606TX", "id": 3, "temperature_C": 21.0},
            ],
        )
        self.start_exporter()
        time.sleep(1.0)
        values = self.read_prom()
        # Two decodes beat one: Nexus-17 is the selected sensor.
        self.assertAlmostEqual(4.6, values["meteo_temperature_celsius"])
        self.assertAlmostEqual(61, values["meteo_humidity_percent"])
        self.assertNotIn("meteo_pressure_pascals", values)
        self.assertGreater(values["meteo_last_reading_timestamp_seconds"], 0)
        self.assertIn("rtl433_decodes_total", Path(self.prom).read_text())
        # No own sensor in the air - no indoor metrics either.
        self.assertEqual([], [k for k in values if k.startswith("indoor_")])

    def test_follows_appends_and_rotation(self):
        name1 = "ISM-260101-000000-433920.txt"
        self.feed(name1, [{"time": int(time.time()), "model": "Nexus-TH", "id": 17, "temperature_C": 4.5}])
        self.start_exporter()
        time.sleep(0.8)
        # Appended lines to the same file...
        self.feed(name1, [{"time": int(time.time()), "model": "Nexus-TH", "id": 17, "temperature_C": 5.5}])
        # ...and a brand new file, like DataRecorder rotation to a fresh log.
        self.feed(
            "ISM-260101-000100-433920.txt",
            [{"time": int(time.time()), "model": "Nexus-TH", "id": 17, "temperature_C": 6.5}],
        )
        time.sleep(1.0)
        values = self.read_prom()
        self.assertAlmostEqual(6.5, values["meteo_temperature_celsius"])
        text = Path(self.prom).read_text()
        # Window counts survived the rotation: all three decodes are in.
        self.assertIn("rtl433_decodes_total{model=\"Nexus-TH\",id=\"17\"} 3", text)

    def test_cold_start_reads_only_the_tail_of_old_files(self):
        # OpenWebRX+ never removes its rotated logs, so the directory can hold far
        # more history than the window needs. A file seen for the first time is
        # read from its last ISM_TAIL_BYTES; a file shorter than that is read whole.
        now = int(time.time())
        big = "ISM-260101-000200-433920.txt"
        self.feed(big, [{"time": now, "model": "Nexus-TH", "id": 1, "temperature_C": 1.5}])
        self.feed(big, [{"time": now, "model": "Nexus-TH", "id": 2, "temperature_C": 2.5}] * 80)
        self.feed(big, [{"time": now, "model": "Nexus-TH", "id": 3, "temperature_C": 3.5}])
        self.feed("ISM-260101-000300-433920.txt", [{"time": now, "model": "Nexus-TH", "id": 4, "temperature_C": 4.5}])
        # What the tail holds: the last 1024 bytes from the first whole line in them.
        data = Path(self.decode_dir, big).read_bytes()
        tail = data[len(data) - 1024 :]
        in_tail = sum(1 for row in tail[tail.index(b"\n") :].splitlines() if b"'id': 2" in row)
        self.assertGreater(len(data), 5000)
        self.assertTrue(1 < in_tail < 80, in_tail)
        self.start_exporter(extra_env={"ISM_TAIL_BYTES": "1024"})
        time.sleep(1.0)
        text = Path(self.prom).read_text()
        values = self.read_prom()
        # Before the tail: not counted. In the tail and in the small file: counted.
        self.assertNotIn('id="1"', text)
        self.assertIn(f'rtl433_decodes_total{{model="Nexus-TH",id="2"}} {in_tail}', text)
        self.assertIn('rtl433_decodes_total{model="Nexus-TH",id="3"} 1', text)
        self.assertIn('rtl433_decodes_total{model="Nexus-TH",id="4"} 1', text)
        # id=2 is still the most decoded sensor of the window, so it is selected.
        self.assertAlmostEqual(2.5, values["meteo_temperature_celsius"])

    def test_sensor_without_temperature_is_not_selected(self):
        # Keyfob-ish decode without temperature_C must not become the source.
        self.feed(
            "ISM-260101-000000-433920.txt",
            [
                {"time": int(time.time()), "model": "Secplus-v1", "id": 5, "button": 1},
                {"time": int(time.time()), "model": "Nexus-TH", "id": 17, "temperature_C": 4.5, "humidity": 61},
            ],
        )
        self.start_exporter()
        time.sleep(1.0)
        values = self.read_prom()
        self.assertAlmostEqual(4.5, values["meteo_temperature_celsius"])

    def test_fahrenheit_only_sensor_is_converted(self):
        # inFactory-TH reports temperature_F only.
        self.feed(
            "ISM-260101-000000-433920.txt",
            [{"time": int(time.time()), "model": "inFactory-TH", "id": 7, "temperature_F": 31.6, "humidity": 92}],
        )
        self.start_exporter()
        time.sleep(1.0)
        values = self.read_prom()
        self.assertAlmostEqual((31.6 - 32) * 5 / 9, values["meteo_temperature_celsius"])
        self.assertAlmostEqual(92, values["meteo_humidity_percent"])

    def test_several_sensors_keep_prom_file_valid(self):
        # With several sensors in the window at once, HELP/TYPE must still be
        # written once per metric: a second HELP line for a metric name makes
        # node_exporter reject the whole file.
        now = int(time.time())
        self.feed(
            "ISM-260101-000400-433920.txt",
            [
                {"time": now, "model": "Hideki-Temperature", "id": 1, "temperature_C": -9.5},
                {"time": now, "model": "inFactory-TH", "id": 131, "temperature_F": 27.5, "humidity": 91},
                {"time": now, "model": "inFactory-TH", "id": 52, "temperature_F": 27.5, "humidity": 91},
                {"time": now, "model": "inFactory-TH", "id": 7, "temperature_F": 27.5, "humidity": 91},
                {"time": now, "model": "inFactory-TH", "id": 7, "temperature_F": 27.5, "humidity": 91},
            ],
        )
        self.start_exporter()
        time.sleep(1.0)
        values = self.read_prom()
        # id=7 has two decodes, the rest one each: it is the selected sensor.
        self.assertAlmostEqual((27.5 - 32) * 5 / 9, values["meteo_temperature_celsius"])
        text = Path(self.prom).read_text()
        self.assertEqual(1, text.count("# HELP rtl433_decodes_total"))
        self.assertEqual(1, text.count("# TYPE rtl433_decodes_total"))
        self.assertEqual(1, text.count("# TYPE rtl433_sensor_last_decode_seconds"))
        self.assertEqual(4, text.count("\nrtl433_decodes_total{"))
        self.assertEqual(4, text.count("\nrtl433_sensor_last_decode_seconds{"))

    def test_own_sensor_goes_to_indoor_metrics_only(self):
        # The own sensor is the climate indoors and nothing else: own sensor ->
        # indoor_*, never meteo_* or rtl433_*; the neighbours stay the outdoor
        # weather whatever the counts.
        self.feed(
            "ISM-260101-000500-433920.txt",
            [rth13_record(age_s=1500)] + [neighbour() for _ in range(20)],
        )
        self.start_exporter()
        time.sleep(1.0)
        values = self.read_prom()
        self.assertAlmostEqual(4.2, values["indoor_temperature_celsius"])
        self.assertAlmostEqual(62, values["indoor_humidity_percent"])
        self.assertAlmostEqual(1500, time.time() - values["indoor_last_reading_timestamp_seconds"], delta=5)
        # The outdoor weather is the neighbour, exactly as without the own sensor.
        self.assertAlmostEqual((24.6 - 32) * 5 / 9, values["meteo_temperature_celsius"])
        text = Path(self.prom).read_text()
        self.assertNotIn("Chatthen-RTH13", text)  # not in rtl433_* either
        self.assertNotIn("meteo_sensor_own", text)

    def test_indoor_metrics_vanish_when_own_sensor_is_silent(self):
        # Older than ISM_OWN_MAX_AGE_S (2h): a temperature this old is a guess,
        # not a reading. Nothing stands in for the own sensor - neither a
        # neighbour nor a stale number: the indoor metrics are just not written,
        # so a panel that reads them shows no data.
        self.feed(
            "ISM-260101-000500-433920.txt",
            [rth13_record(age_s=3 * 3600)] + [neighbour() for _ in range(20)],
        )
        self.start_exporter()
        time.sleep(1.0)
        values = self.read_prom()
        self.assertEqual([], [k for k in values if k.startswith("indoor_")])
        self.assertAlmostEqual((24.6 - 32) * 5 / 9, values["meteo_temperature_celsius"])

    def test_own_sensor_with_broken_crc_is_ignored(self):
        # The flex decoder matches on a preamble only; a frame that was mangled
        # on air (one nibble flipped in the payload) must not become the indoor
        # temperature.
        self.feed(
            "ISM-260101-000500-433920.txt",
            [rth13_record(data=rth13_row(42, 0x00, 62, 37, crc=0x00)[0], length=rth13_row(42, 0x00, 62, 37, crc=0x00)[1]), neighbour()],
        )
        self.start_exporter()
        time.sleep(1.0)
        values = self.read_prom()
        self.assertAlmostEqual((24.6 - 32) * 5 / 9, values["meteo_temperature_celsius"])
        self.assertEqual([], [k for k in values if k.startswith("indoor_")])

    def test_every_frame_decodes(self):
        # A frame end to end at the decoder level: the row rtl_433 prints for it
        # -> temperature, humidity, counter. End markers 2..5 chips long, odd and
        # even row lengths.
        exporter = load_exporter()
        self.assertEqual(64, len(RTH13_FRAMES))
        self.assertEqual({0x00, 0x01, 0x20, 0x21}, {row[2] for row in RTH13_FRAMES})
        self.assertTrue(any(len(row[6]) % 2 for row in RTH13_FRAMES))  # odd-length rows are in here
        markers = set()
        for payload_hex, temp_c, flags, hum, counter, nbits, data in RTH13_FRAMES:
            with self.subTest(payload=payload_hex, nbits=nbits):
                rec = exporter.rth13_decode({"timestamp": RTH13_TS, "model": "chatthen_rth13", "len": nbits, "data": data})
                self.assertIsNotNone(rec)
                self.assertEqual("Chatthen-RTH13", rec["model"])
                self.assertEqual("555000AA10", rec["id"])
                self.assertAlmostEqual(temp_c, rec["temperature_C"])
                self.assertEqual(flags, rec["flags"])
                self.assertEqual(hum, rec["humidity"])
                self.assertEqual(counter, rec["counter"])
                self.assertEqual("CRC", rec["mic"])
                self.assertEqual(RTH13_TS, rec["timestamp"])
                # rth13_chips models the chips the way rtl_433 prints them: the
                # 80 symbols are always the same, only the end marker (2..5 ones)
                # and the trailing gap zeros vary from package to package.
                bits = rth13_bits(bytes.fromhex(payload_hex))
                head = "".join("100" if b == "1" else "10" for b in bits)
                tail = captured_chips(data, nbits)[len(head):]
                marker = len(tail) - len(tail.lstrip("1"))
                markers.add(marker)
                self.assertEqual((data, nbits), rth13_chips(bits, marker=marker, zeros=len(tail.lstrip("1"))))
        self.assertEqual({2, 3, 4, 5}, markers)
        # Garbage in, None out: truncated, no end marker, wrong preamble, bad CRC.
        good, nbits = rth13_row(42, 0x00, 62, 37)
        for data in (good[:-4], good[:40], "0" + good[1:], rth13_row(42, 0x00, 62, 37, crc=0x00)[0]):
            with self.subTest(data=data):
                self.assertIsNone(exporter.rth13_decode({"model": "chatthen_rth13", "len": nbits, "data": data}))
        self.assertIsNone(exporter.rth13_decode({"model": "chatthen_rth13", "len": nbits, "data": "zz"}))

    def test_odd_length_hex_from_rtl433_decodes(self):
        # rtl_433 prints a chip row in whole nibbles - 2*(len+3)/8 hex digits
        # (decoder_util.c) - so a row of 194 chips arrives as 49 digits.
        # bytes.fromhex refuses odd lengths; such rows must decode too.
        exporter = load_exporter()
        odd = [row for row in RTH13_FRAMES if len(row[6]) % 2]
        self.assertTrue(odd)
        for payload_hex, temp_c, flags, hum, counter, nbits, data in odd:
            with self.subTest(payload=payload_hex, nbits=nbits):
                self.assertEqual(1, nbits % 8 in (1, 2, 3, 4))
                rec = exporter.rth13_decode({"model": "chatthen_rth13", "len": nbits, "data": data})
                self.assertIsNotNone(rec)
                self.assertAlmostEqual(temp_c, rec["temperature_C"])
                self.assertEqual((hum, counter), (rec["humidity"], rec["counter"]))

    def test_row_as_openwebrx_writes_it_decodes(self):
        # rtl_433 nests its flex output in "rows" and OpenWebRX+ IsmParser writes
        # the dict as it got it; len/data at the top level are accepted too.
        exporter = load_exporter()
        rec = exporter.parse_line(RTH13_OWRX_ROW)
        self.assertEqual("Chatthen-RTH13", rec["model"])
        self.assertAlmostEqual(4.2, rec["temperature_C"])
        self.assertEqual((62, 37), (rec["humidity"], rec["counter"]))
        self.assertEqual(RTH13_TS, rec["timestamp"])
        flat = exporter.rth13_decode({"model": "chatthen_rth13", "len": RTH13_LEN, "data": RTH13_DATA})
        self.assertEqual((62, 37), (flat["humidity"], flat["counter"]))

    def test_unknown_flags_are_not_guessed_at(self):
        # How the sensor encodes temperatures below 0C is not known. A frame with
        # flags never seen before is dropped, not decoded into a guess.
        exporter = load_exporter()

        def frame(temp_byte, flags):
            data, nbits = rth13_row(temp_byte, flags, 62, 37)  # decoded values: T x10, RH%, counter
            return exporter.rth13_decode({"model": "chatthen_rth13", "len": nbits, "data": data})

        # Control: a frame with the known flags decodes.
        self.assertAlmostEqual(4.2, frame(0x2A, 0x00)["temperature_C"])
        # Flags bit 0 is the ninth bit of the temperature, not a flag and not a
        # minus sign: byte 255 with flags 0x00 is 25.5C, byte 0 with flags 0x01
        # is 25.6C.
        self.assertAlmostEqual(25.5, frame(0xFF, 0x00)["temperature_C"])
        self.assertAlmostEqual(25.6, frame(0x00, 0x01)["temperature_C"])
        self.assertAlmostEqual(25.7, frame(0x01, 0x01)["temperature_C"])
        self.assertAlmostEqual(33.2, frame(0x4C, 0x01)["temperature_C"])
        self.assertAlmostEqual(34.1, frame(0x55, 0x01 | 0x20)["temperature_C"])  # the bit survives a restart
        for flags in (0xFF, 0x80, 0x04, 0x02):  # 11-bit value, sign bit, sign extension, bit 1
            with self.subTest(flags=flags):
                self.assertIsNone(frame(0xD8, flags))

    def test_tailer_starts_from_the_tail_and_reads_in_bounded_pieces(self):
        # Tailer as it is: the first look at a file yields the whole lines of its
        # last TAIL_BYTES and nothing before them; a file that grew by more than
        # MAX_READ_BYTES since the last poll is caught up in pieces; a line that
        # does not have its newline yet waits for it instead of arriving cut.
        exporter = load_exporter()
        exporter.TAIL_BYTES = 1000
        exporter.MAX_READ_BYTES = 1600
        rows = ["{'time': %d, 'model': 'Nexus-TH', 'id': 17, 'n': %d}" % (1700000000 + i, i) for i in range(200)]
        path = Path(self.decode_dir) / "ISM-260101-000000-433920.txt"
        path.write_text("\n".join(rows[:150]) + "\n")
        data = path.read_bytes()
        cut = data[len(data) - 1000 :]
        # The tail starts inside row `first - 1`: the cut is not on a newline, and the
        # first whole line after it is row `first`.
        self.assertNotEqual(b"\n", data[len(data) - 1001 : len(data) - 1000])
        whole = cut[cut.index(b"\n") + 1 :]
        first = int(whole[: whole.index(b"\n")].split(b"'n': ")[1].rstrip(b"}"))

        tailer = exporter.Tailer(self.decode_dir)
        self.assertEqual(rows[first:150], list(tailer.poll()))
        self.assertEqual([], list(tailer.poll()))
        with open(path, "a") as f:
            f.write("\n".join(rows[150:]) + "\n")
        caught_up = []
        while True:
            out = list(tailer.poll())
            if not out:
                break
            self.assertLessEqual(sum(len(row) + 1 for row in out), 1600)
            caught_up += out
        self.assertEqual(rows[150:], caught_up)
        last = "{'time': 1700000200, 'model': 'Nexus-TH', 'id': 17, 'n': 200}"
        with open(path, "a") as f:  # IsmParser is mid-write
            f.write(last)
        self.assertEqual([], list(tailer.poll()))
        with open(path, "a") as f:
            f.write("\n")
        self.assertEqual([last], list(tailer.poll()))
