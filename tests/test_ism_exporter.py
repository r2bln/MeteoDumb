#!/usr/bin/env python3
"""Functional tests for ism-exporter.py (METEO-6).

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

# One RTH13 row exactly as rtl_433 printed it for the real capture of 2026-12-05
# (see RTH13_CAPTURE), in the form OpenWebRX+ IsmParser writes to ISM-*.txt:
# rtl_433 nests its flex output in "rows", IsmParser adds mode/freq and writes the
# dict as it got it, with "time" converted to ms "timestamp". +4.2C, 62%RH, counter 37.
RTH13_DATA = "a5294a52aaaaaa5294aa9554a52aaaaa924952952a52a57c00"
RTH13_LEN = 197
# The first live row of the own sensor, verbatim from ISM-261220-151228-433920.txt on
# taranai (2026-12-20 18:18:00 msk; the wrapper was deployed at 18:11). Decodes to
# +22.0C, 34%RH, counter 10.
RTH13_LIVE_ROW = (
    "{'model': 'chatthen_rth13', 'count': 1, 'num_rows': 1, 'rows': [{'len': 197, "
    "'data': 'a5294a52aaaaaa5294aa955524a4aaaaa552a94aa92924bc00'}], "
    "'codes': ['{197}a5294a52aaaaaa5294aa955524a4aaaaa552a94aa92924bc00'], "
    "'mode': 'ISM', 'timestamp': 1797779880000, 'freq': 433920000}"
)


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


# Every distinct RTH13 frame of three captures as (wire payload, temperature x10,
# flags, RH%, counter, len, data): the five bytes the sensor sent, what it
# showed (read from the analyzer dump of the same package) and the row rtl_433
# printed for that package. The rows are real output of the wrapper's flex
# decoder (-X "n=chatthen_rth13,m=FSK_PCM,s=412,l=412,r=3000,match={32}a5294a52")
# over IQ rendered from the analyzer dumps of the over-the-air packages:
#  - 2026-12-05, 87 frames 13:08-21:18 msk, rtl_433 debian/25.12 from the
#    stack's image. The sensor cooled from +19.8C indoors to +3.3C outside,
#    was warmed by hand twice and power-cycled twice in between (counter
#    restarts; flags 0x20 on the first frames after a reset).
#  - 2026-12-14, 9 frames 12:45-21:02 msk, rtl_433 25.12 (2025-12-12) on the
#    laptop, in the heated house: +33.2..+34.0C, one transmission every 62
#    minutes, counter 73..81.
#  - 2026-12-18, 9 frames 13:41-21:58 msk, same rtl_433 on the laptop, in the
#    house: +25.0..+25.7C, counter 200..208. The series crosses 25.5C: byte
#    255 with flags 0x00, then byte 0 and byte 1 with flags 0x01 - flags bit 0
#    is the ninth bit of the temperature, so the 2026-12-14 frames carry
#    256 + 76..84. The first reading of 14.12 took the byte alone (7.6C).
# End markers 0.8..1.9 ms; 30 rows have an odd number of hex digits.
RTH13_CAPTURE = [
    ("63000418BC", 198, 0x00, 32, 24, 194, "a5294a52aaaaaa5294aa955495495555554aaa4aa52495e00"),
    ("8300049887", 193, 0x00, 32, 25, 192, "a5294a52aaaaaa5294aa9552aa92aaaaaa952a4aa5549380"),
    ("3D00045833", 188, 0x00, 32, 26, 194, "a5294a52aaaaaa5294aa95552494aaaaaaa55292aa92a4e00"),
    ("ED0004D87A", 183, 0x00, 32, 27, 197, "a5294a52aaaaaa5294aa95524a4a55555552a4a4aa924a5c00"),
    ("4D00F838F3", 178, 0x00, 31, 28, 199, "a5294a52aaaaaa5294aa9554a92955552492aa925524952700"),
    ("B500F8B8F1", 173, 0x00, 31, 29, 202, "a5294a52aaaaaa5294aa95529294aaaa924954a495492553e00"),
    ("1500F8783F", 168, 0x00, 31, 30, 199, "a5294a52aaaaaa5294aa95554a52aaaa492554925552492700"),
    ("C500F8F876", 163, 0x00, 31, 31, 202, "a5294a52aaaaaa5294aa9552552955552492a92495524a4be00"),
    ("7900F80450", 158, 0x00, 31, 32, 194, "a5294a52aaaaaa5294aa95549254aaaa924955552a94aae00"),
    ("9900F8846B", 153, 0x00, 31, 33, 197, "a5294a52aaaaaa5294aa9552a4a955552492a9552a92949c00"),
    ("2900F8448B", 148, 0x00, 31, 34, 197, "a5294a52aaaaaa5294aa95552952aaaa492554aa54aa527c00"),
    ("F100F8C4D5", 143, 0x00, 31, 35, 199, "a5294a52aaaaaa5294aa95524954aaaa924954954a9294a700"),
    ("5100F824A7", 138, 0x00, 31, 36, 197, "a5294a52aaaaaa5294aa9554a552aaaa4925552a54a5493c00"),
    ("A10078A485", 133, 0x00, 30, 37, 194, "a5294a52aaaaaa5294aa95529552aaaa924aa52a54aa94e00"),
    ("010078644B", 128, 0x00, 30, 38, 194, "a5294a52aaaaaa5294aa9555554aaaaa492aa4a954a949e00"),
    ("DE00B8E489", 123, 0x00, 29, 39, 199, "a5294a52aaaaaa5294aa9552524955554a495492a54aa54f00"),
    ("6E00B8148B", 118, 0x00, 29, 40, 197, "a5294a52aaaaaa5294aa95549492aaaa9492aaa52a55293c00"),
    ("8E00B894B0", 113, 0x00, 29, 41, 197, "a5294a52aaaaaa5294aa9552a9255555292552a52a52557c00"),
    ("3600B85447", 108, 0x00, 29, 42, 197, "a5294a52aaaaaa5294aa955525255555292554a52a95493c00"),
    ("E600B8D40E", 103, 0x00, 29, 43, 197, "a5294a52aaaaaa5294aa95524a92aaaa9492a9294aaa925c00"),
    ("4600B8347C", 98, 0x00, 29, 44, 197, "a5294a52aaaaaa5294aa9554aa4aaaaa524aaa4a552492bc00"),
    ("BA0038B4D8", 93, 0x00, 28, 45, 197, "a5294a52aaaaaa5294aa95529252aaaaa92552929525255c00"),
    ("1A00D8747A", 88, 0x00, 27, 46, 197, "a5294a52aaaaaa5294aa9555494aaaaa4a4aa9252a924a5c00"),
    ("CA00D8F433", 83, 0x00, 27, 47, 199, "a5294a52aaaaaa5294aa955254a55555252552494aa92a4f00"),
    ("7200580C3E", 78, 0x00, 26, 48, 197, "a5294a52aaaaaa5294aa955492a555554a4aaaa4aa92497c00"),
    ("9200588C05", 73, 0x00, 26, 49, 192, "a5294a52aaaaaa5294aa9552a54aaaaa94954aa4aaaa5380"),
    ("2200D84CD2", 68, 0x00, 27, 50, 194, "a5294a52aaaaaa5294aa95552a955554949552a4a92952e00"),
    ("FC00D8CCCF", 63, 0x00, 27, 51, 202, "a5294a52aaaaaa5294aa9552492555554949549525495249e00"),
    ("5C00D82CBD", 58, 0x00, 27, 52, 199, "a5294a52aaaaaa5294aa9554a4955555252555292a52494f00"),
    ("AC0038ACC4", 53, 0x00, 28, 53, 197, "a5294a52aaaaaa5294aa955294955555524aa5292a4aa57c00"),
    ("0C00386C0A", 48, 0x00, 28, 54, 192, "a5294a52aaaaaa5294aa955552555555492aa4a4aaa94b80"),
    ("9C00A41C6E", 57, 0x00, 37, 56, 197, "a5294a52aaaaaa5294aa9552a49555552952aa92552524bc00"),
    ("4200149CF3", 66, 0x00, 40, 57, 197, "a5294a52aaaaaa5294aa9554aa95555552952a495249527c00"),
    ("1200945C85", 72, 0x00, 41, 58, 194, "a5294a52aaaaaa5294aa95554a955554a94aa524a95529e00"),
    ("B20054DCB0", 77, 0x00, 42, 59, 197, "a5294a52aaaaaa5294aa955292a555554a52a4a495292abc00"),
    ("4A00543C43", 82, 0x00, 42, 60, 194, "a5294a52aaaaaa5294aa9554a94aaaaa94a55492552aa4e00"),
    ("9A0034BC51", 89, 0x00, 44, 61, 197, "a5294a52aaaaaa5294aa9552a4a555555252a524954a553c00"),
    ("2600B4FC9A", 100, 0x00, 45, 63, 199, "a5294a52aaaaaa5294aa95552a4aaaaa5252a4924a95252f00"),
    ("FA0094025E", 95, 0x00, 41, 64, 197, "a5294a52aaaaaa5294aa9552492955554a94aaaa952924bc00"),
    ("5A009482DD", 90, 0x00, 41, 65, 197, "a5294a52aaaaaa5294aa9554a4a555552a52a5552929253c00"),
    ("AA00944285", 85, 0x00, 41, 66, 194, "a5294a52aaaaaa5294aa955294a555552a52a955295529e00"),
    ("0A0054C2B0", 80, 0x00, 42, 67, 192, "a5294a52aaaaaa5294aa955552955555294a92aa5292ab80"),
    ("CA040C80DE", 83, 0x20, 48, 1, 197, "a5294a52aaaaaa5294aa955254a5554aaa92a5555252497c00"),
    ("1A048C40ED", 88, 0x20, 49, 2, 197, "a5294a52aaaaaa5294aa9555494aaa952a92a955524a4a7c00"),
    ("FA044CC060", 95, 0x20, 50, 3, 197, "a5294a52aaaaaa5294aa955249295552a95254955549557c00"),
    ("16002C6078", 104, 0x00, 52, 6, 194, "a5294a52aaaaaa5294aa95554a4aaaaaa5255255549255e00"),
    ("8E001CE029", 113, 0x00, 56, 7, 194, "a5294a52aaaaaa5294aa9552a92555555492a495554a54e00"),
    ("EE005C1079", 119, 0x00, 58, 8, 197, "a5294a52aaaaaa5294aa95524a49555552925552aa924a9c00"),
    ("3E001C90B1", 124, 0x00, 56, 9, 197, "a5294a52aaaaaa5294aa95552492aaaaaa4952a554a4aa7c00"),
    ("8100CC50B7", 129, 0x00, 51, 10, 197, "a5294a52aaaaaa5294aa9552aaa55554952552955292927c00"),
    ("61044C80EA", 134, 0x20, 50, 1, 194, "a5294a52aaaaaa5294aa95549552aa954a92a555524a52e00"),
    ("D1004C4048", 139, 0x00, 50, 2, 192, "a5294a52aaaaaa5294aa955252a955554a92a95554a95780"),
    ("89004CC053", 145, 0x00, 50, 3, 194, "a5294a52aaaaaa5294aa9552a952aaaa9525495554a549e00"),
    ("69000C2018", 150, 0x00, 48, 4, 192, "a5294a52aaaaaa5294aa955494a95555552554aaaa92af80"),
    ("D900F4A018", 155, 0x00, 47, 5, 197, "a5294a52aaaaaa5294aa95525254aaaa924a54a55554957c00"),
    ("85007460E8", 161, 0x00, 46, 6, 194, "a5294a52aaaaaa5294aa9552aa52aaaa9252a92aa9252ae00"),
    ("650034E052", 166, 0x00, 44, 7, 194, "a5294a52aaaaaa5294aa9554952955555252a495552952e00"),
    ("D50054100B", 171, 0x00, 42, 8, 194, "a5294a52aaaaaa5294aa95525294aaaaa529554aaaa949e00"),
    ("A500E490DB", 165, 0x00, 39, 9, 197, "a5294a52aaaaaa5294aa95529529555524a952a55494949c00"),
    ("0500645022", 160, 0x00, 38, 10, 192, "a5294a52aaaaaa5294aa955554a55555254aa52aaa552f80"),
    ("D90064D0ED", 155, 0x00, 38, 11, 199, "a5294a52aaaaaa5294aa95525254aaaaa4a95252aa49494f00"),
    ("69006430B1", 150, 0x00, 38, 12, 194, "a5294a52aaaaaa5294aa955494a955554952aa4aa94954e00"),
    ("890064B08A", 145, 0x00, 38, 13, 194, "a5294a52aaaaaa5294aa9552a952aaaa92a54a4aa954a5e00"),
    ("310064707D", 140, 0x00, 38, 14, 197, "a5294a52aaaaaa5294aa95552552aaaa92a5524aaa49253c00"),
    ("E100E4F003", 135, 0x00, 39, 15, 197, "a5294a52aaaaaa5294aa95524aa9555524a952495555527c00"),
    ("4100E40800", 130, 0x00, 39, 16, 189, "a5294a52aaaaaa5294aa9554aaa5555492a5554aaaaabc00"),
    ("BE00148829", 125, 0x00, 40, 17, 194, "a5294a52aaaaaa5294aa955292495555552952a9554a54e00"),
    ("1E009448D0", 120, 0x00, 41, 18, 194, "a5294a52aaaaaa5294aa9555492555552a52a952a92955e00"),
    ("CE0054C82F", 115, 0x00, 42, 19, 197, "a5294a52aaaaaa5294aa95525492aaaaa5295254aaa5249c00"),
    ("0E008CA854", 112, 0x00, 49, 21, 194, "a5294a52aaaaaa5294aa9555524aaaaa55254a52aa5295e00"),
    ("AE008C689A", 117, 0x00, 49, 22, 197, "a5294a52aaaaaa5294aa95529492aaaa95495494aa5494bc00"),
    ("0E004CE8AF", 112, 0x00, 50, 23, 197, "a5294a52aaaaaa5294aa9555524aaaaa9525492954a5249c00"),
    ("D6004C185E", 107, 0x00, 50, 24, 197, "a5294a52aaaaaa5294aa95525292aaaaa5495549552924bc00"),
    ("6600CC98C4", 102, 0x00, 51, 25, 197, "a5294a52aaaaaa5294aa955495255555254952a4aa4aa57c00"),
    ("8600CC58B2", 97, 0x00, 51, 26, 197, "a5294a52aaaaaa5294aa9552aa4aaaaa4a92a94954a4a97c00"),
    ("3A00ACD8C2", 92, 0x00, 53, 27, 197, "a5294a52aaaaaa5294aa955524a5555529495252552554bc00"),
    ("EA00AC387A", 87, 0x00, 53, 28, 199, "a5294a52aaaaaa5294aa95524a52aaaa94a4aa925549252f00"),
    ("4A00ECB878", 82, 0x00, 55, 29, 197, "a5294a52aaaaaa5294aa9554a94aaaaa494952925549255c00"),
    ("B200EC7837", 77, 0x00, 55, 30, 199, "a5294a52aaaaaa5294aa955292a5555524a4aa492aa9292700"),
    ("C2005C0470", 67, 0x00, 58, 32, 192, "a5294a52aaaaaa5294aa9552554aaaaa9492aaa95492ab80"),
    ("7C005C8489", 62, 0x00, 58, 33, 197, "a5294a52aaaaaa5294aa9554924aaaaaa524a9552a552a7c00"),
    ("9C003C44A4", 57, 0x00, 60, 34, 194, "a5294a52aaaaaa5294aa9552a4955555524954aa54a54ae00"),
    ("2C003CC409", 52, 0x00, 60, 35, 194, "a5294a52aaaaaa5294aa9555292aaaaaa492a4aa5554a9e00"),
    ("F400BC2491", 47, 0x00, 61, 36, 197, "a5294a52aaaaaa5294aa9552494aaaaa9492554a952a553c00"),
    ("54007CA4A4", 42, 0x00, 62, 37, 197, "a5294a52aaaaaa5294aa9554a52aaaaa924952952a52a57c00"),
    ("A4007C64FC", 37, 0x00, 62, 38, 199, "a5294a52aaaaaa5294aa9552952aaaaa924954952a4924af00"),
    ("84007CE43A", 33, 0x00, 62, 39, 197, "a5294a52aaaaaa5294aa9552aa5555552492a4952aa494bc00"),
    ("32800492F7", 332, 0x01, 32, 73, 197, "a5294a52aaaaaa5294aa9555254a5555554a952a5249493c00"),
    ("B280045265", 333, 0x01, 32, 74, 194, "a5294a52aaaaaa5294aa955292a52aaaaaa552952a4a94e00"),
    ("F28004D247", 335, 0x01, 32, 75, 197, "a5294a52aaaaaa5294aa9552495295555552a4a54a95493c00"),
    ("0A800432B4", 336, 0x01, 32, 76, 192, "a5294a52aaaaaa5294aa95555294aaaaaa955254a5252b80"),
    ("F28004B2B6", 335, 0x01, 32, 77, 197, "a5294a52aaaaaa5294aa9552495295555552a5254a52525c00"),
    ("0A800472F9", 336, 0x01, 32, 78, 197, "a5294a52aaaaaa5294aa95555294aaaaaa95492a52492a7c00"),
    ("4A8004F2DB", 338, 0x01, 32, 79, 197, "a5294a52aaaaaa5294aa9554a94a5555554a924a9494949c00"),
    ("4A80F80A3A", 338, 0x01, 31, 80, 197, "a5294a52aaaaaa5294aa9554a94a55552492aaa94aa494bc00"),
    ("2A80F88A44", 340, 0x01, 31, 81, 197, "a5294a52aaaaaa5294aa9555294a55552492a954a54aa57c00"),
    ("5F00441354", 250, 0x00, 34, 200, 197, "a5294a52aaaaaa5294aa9554a492555552a9554a9294a57c00"),
    ("3F0044932A", 252, 0x00, 34, 201, 197, "a5294a52aaaaaa5294aa95552492555552a952a5495294bc00"),
    ("3F004453FD", 252, 0x00, 34, 202, 202, "a5294a52aaaaaa5294aa95552492555552a954a549249253e00"),
    ("BF0044D322", 253, 0x00, 34, 203, 197, "a5294a52aaaaaa5294aa955292492aaaa954a9295254aa5c00"),
    ("BF00443349", 253, 0x00, 34, 204, 197, "a5294a52aaaaaa5294aa955292492aaaa954aa92a4a54a9c00"),
    ("7F0044B32E", 254, 0x00, 34, 205, 199, "a5294a52aaaaaa5294aa955492492aaaa954a9495254a49700"),
    ("FF004473BC", 255, 0x00, 34, 206, 202, "a5294a52aaaaaa5294aa95524924955554aa5524a9252495e00"),
    ("008044F349", 256, 0x01, 34, 207, 194, "a5294a52aaaaaa5294aa95555552aaaa552a492a4a54a9e00"),
    ("8080840BA0", 257, 0x01, 33, 208, 192, "a5294a52aaaaaa5294aa9552aaa95554aa955529252aaf80"),
]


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


def wire_to_decoded(payload_hex):
    """The five wire bytes of a captured frame -> the decoded bytes they carry."""
    return bytes(int(f"{b:08b}"[::-1], 2) for b in bytes.fromhex(payload_hex))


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
            "ISM-261118-183000-433920.txt",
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
        # A neighbour's reading is trusted for the 300s aprs-beacon always allowed.
        self.assertEqual(0, values["meteo_sensor_own"])
        self.assertEqual(300, values["meteo_reading_max_age_seconds"])

    def test_follows_appends_and_rotation(self):
        name1 = "ISM-261118-183000-433920.txt"
        self.feed(name1, [{"time": int(time.time()), "model": "Nexus-TH", "id": 17, "temperature_C": 4.5}])
        self.start_exporter()
        time.sleep(0.8)
        # Appended lines to the same file...
        self.feed(name1, [{"time": int(time.time()), "model": "Nexus-TH", "id": 17, "temperature_C": 5.5}])
        # ...and a brand new file, like DataRecorder rotation to a fresh log.
        self.feed(
            "ISM-261118-183100-433920.txt",
            [{"time": int(time.time()), "model": "Nexus-TH", "id": 17, "temperature_C": 6.5}],
        )
        time.sleep(1.0)
        values = self.read_prom()
        self.assertAlmostEqual(6.5, values["meteo_temperature_celsius"])
        text = Path(self.prom).read_text()
        # Window counts survived the rotation: all three decodes are in.
        self.assertIn("rtl433_decodes_total{model=\"Nexus-TH\",id=\"17\"} 3", text)

    def test_cold_start_reads_only_the_tail_of_old_files(self):
        # OpenWebRX+ never removes its rotated logs: 93 MB on taranai by 2026-12-20.
        # The first poll used to read every file from byte 0 and hold all the lines,
        # and the exporter was OOM-killed (mem_limit 64m) two seconds into every
        # restart. A file seen for the first time is read from its last
        # ISM_TAIL_BYTES; a file shorter than that is read whole.
        now = int(time.time())
        big = "ISM-261127-124257-433920.txt"
        self.feed(big, [{"time": now, "model": "Nexus-TH", "id": 1, "temperature_C": 1.5}])
        self.feed(big, [{"time": now, "model": "Nexus-TH", "id": 2, "temperature_C": 2.5}] * 80)
        self.feed(big, [{"time": now, "model": "Nexus-TH", "id": 3, "temperature_C": 3.5}])
        self.feed("ISM-261127-133000-433920.txt", [{"time": now, "model": "Nexus-TH", "id": 4, "temperature_C": 4.5}])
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
            "ISM-261118-183000-433920.txt",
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
        # inFactory-TH (the first real sensor around) reports temperature_F only.
        self.feed(
            "ISM-261118-183000-433920.txt",
            [{"time": int(time.time()), "model": "inFactory-TH", "id": 7, "temperature_F": 31.6, "humidity": 92}],
        )
        self.start_exporter()
        time.sleep(1.0)
        values = self.read_prom()
        self.assertAlmostEqual((31.6 - 32) * 5 / 9, values["meteo_temperature_celsius"])
        self.assertAlmostEqual(92, values["meteo_humidity_percent"])

    def test_several_sensors_keep_prom_file_valid(self):
        # Since 2026-11-27 (stack moved to taranai) four sensors sit in the window at
        # once. HELP/TYPE used to be written per sensor, node_exporter rejected the
        # whole file ("second HELP line for metric name rtl433_decodes_total") and
        # meteo_* vanished from Prometheus.
        now = int(time.time())
        self.feed(
            "ISM-261127-180000-433920.txt",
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

    def test_own_sensor_wins_over_stabler_neighbours(self):
        # RTH13 transmits hourly or on a 0.5C change, so it loses any
        # decode-count ranking. Its last reading (here 25 min old, well past the
        # 300s the beacon used to allow) still takes precedence over a neighbour
        # that decoded twenty times in the same window.
        self.feed(
            "ISM-261205-192400-433920.txt",
            [neighbour() for _ in range(20)] + [rth13_record(age_s=1500)],
        )
        self.start_exporter()
        time.sleep(1.0)
        values = self.read_prom()
        self.assertAlmostEqual(4.2, values["meteo_temperature_celsius"])
        self.assertAlmostEqual(62, values["meteo_humidity_percent"])
        self.assertEqual(1, values["meteo_sensor_own"])
        self.assertEqual(7200, values["meteo_reading_max_age_seconds"])
        text = Path(self.prom).read_text()
        self.assertIn('rtl433_decodes_total{model="Chatthen-RTH13",id="555000AA10"} 1', text)

    def test_own_sensor_silent_too_long_falls_back_to_neighbours(self):
        # Older than ISM_OWN_MAX_AGE_S (2h): a temperature this old is a guess,
        # not a reading - back to the stable neighbour.
        self.feed(
            "ISM-261205-192400-433920.txt",
            [neighbour() for _ in range(20)] + [rth13_record(age_s=3 * 3600)],
        )
        self.start_exporter()
        time.sleep(1.0)
        values = self.read_prom()
        self.assertAlmostEqual((24.6 - 32) * 5 / 9, values["meteo_temperature_celsius"])
        self.assertEqual(0, values["meteo_sensor_own"])
        self.assertEqual(300, values["meteo_reading_max_age_seconds"])
        self.assertNotIn("Chatthen-RTH13", Path(self.prom).read_text())

    def test_own_sensor_with_broken_crc_is_ignored(self):
        # The flex decoder matches on a preamble only; a frame that was mangled
        # on air (one nibble flipped in the payload) must not become weather.
        self.feed(
            "ISM-261205-192400-433920.txt",
            [rth13_record(data=rth13_row(42, 0x00, 62, 37, crc=0x00)[0], length=rth13_row(42, 0x00, 62, 37, crc=0x00)[1]), neighbour()],
        )
        self.start_exporter()
        time.sleep(1.0)
        values = self.read_prom()
        self.assertAlmostEqual((24.6 - 32) * 5 / 9, values["meteo_temperature_celsius"])
        self.assertNotIn("Chatthen-RTH13", Path(self.prom).read_text())

    def test_every_real_frame_of_the_day_decodes(self):
        # The real capture end to end at the decoder level: the rows rtl_433
        # printed for every distinct frame -> temperature, humidity, counter.
        spec = importlib.util.spec_from_file_location("ism_exporter", SCRIPT)
        exporter = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(exporter)
        self.assertEqual(105, len(RTH13_CAPTURE))
        self.assertEqual(30, sum(1 for row in RTH13_CAPTURE if len(row[6]) % 2))  # odd-length rows are in here
        self.assertEqual({0x00, 0x01, 0x20}, {row[2] for row in RTH13_CAPTURE})
        for payload_hex, temp10, flags, hum, counter, nbits, data in RTH13_CAPTURE:
            with self.subTest(payload=payload_hex):
                rec = exporter.rth13_decode({"timestamp": 1796487889000, "model": "chatthen_rth13", "len": nbits, "data": data})
                self.assertIsNotNone(rec)
                self.assertEqual("Chatthen-RTH13", rec["model"])
                self.assertEqual("555000AA10", rec["id"])
                self.assertAlmostEqual(temp10 / 10, rec["temperature_C"])
                self.assertEqual(flags, rec["flags"])
                self.assertEqual(hum, rec["humidity"])
                self.assertEqual(counter, rec["counter"])
                self.assertEqual("CRC", rec["mic"])
                self.assertEqual(1796487889000, rec["timestamp"])
                # rth13_chips models the chips the way rtl_433 really printed them:
                # the 80 symbols are always the same, only the end marker (2..5
                # ones) and the trailing gap zeros vary from package to package.
                bits = rth13_bits(wire_to_decoded(payload_hex))
                head = "".join("100" if b == "1" else "10" for b in bits)
                tail = captured_chips(data, nbits)[len(head):]
                marker = len(tail) - len(tail.lstrip("1"))
                self.assertGreaterEqual(marker, 2)
                self.assertEqual((data, nbits), rth13_chips(bits, marker=marker, zeros=len(tail.lstrip("1"))))
        # Garbage in, None out: truncated, no end marker, wrong preamble, bad CRC.
        good, nbits = rth13_row(42, 0x00, 62, 37)
        for data in (good[:-4], good[:40], "0" + good[1:], rth13_row(42, 0x00, 62, 37, crc=0x00)[0]):
            with self.subTest(data=data):
                self.assertIsNone(exporter.rth13_decode({"model": "chatthen_rth13", "len": nbits, "data": data}))
        self.assertIsNone(exporter.rth13_decode({"model": "chatthen_rth13", "len": nbits, "data": "zz"}))

    def test_odd_length_hex_from_rtl433_decodes(self):
        # rtl_433 prints a chip row in whole nibbles - 2*(len+3)/8 hex digits
        # (decoder_util.c) - so a row of 194 chips arrives as 49 digits.
        # bytes.fromhex refuses odd lengths: the first version of rth13_decode
        # silently dropped every such frame - 26 of the 87 in the 2026-12-05
        # capture. The rows below are what rtl_433 really printed.
        spec = importlib.util.spec_from_file_location("ism_exporter", SCRIPT)
        exporter = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(exporter)
        odd = [row for row in RTH13_CAPTURE if len(row[6]) % 2]
        self.assertEqual(30, len(odd))
        for payload_hex, temp10, flags, hum, counter, nbits, data in odd:
            with self.subTest(payload=payload_hex):
                self.assertEqual(1, nbits % 8 in (1, 2, 3, 4))
                rec = exporter.rth13_decode({"model": "chatthen_rth13", "len": nbits, "data": data})
                self.assertIsNotNone(rec)
                self.assertAlmostEqual(temp10 / 10, rec["temperature_C"])
                self.assertEqual((hum, counter), (rec["humidity"], rec["counter"]))

    def test_live_row_from_the_openwebrx_log_decodes(self):
        # 2026-12-20: the first 36 live frames after the deploy decoded to nothing. The
        # fixture was built by hand "as IsmParser writes" with len/data at the top
        # level, while rtl_433 nests them in "rows". This row is copied verbatim from
        # the dacha log, not built.
        spec = importlib.util.spec_from_file_location("ism_exporter", SCRIPT)
        exporter = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(exporter)
        rec = exporter.parse_line(RTH13_LIVE_ROW)
        self.assertEqual("Chatthen-RTH13", rec["model"])
        self.assertAlmostEqual(22.0, rec["temperature_C"])
        self.assertEqual((34, 10), (rec["humidity"], rec["counter"]))
        self.assertEqual(1797779880000, rec["timestamp"])

    def test_unknown_flags_are_not_guessed_at(self):
        # Below 0C the sensor must encode the temperature somehow else - no such
        # frame has been captured yet. A frame with flags never seen before is
        # dropped, not decoded into a guess.
        spec = importlib.util.spec_from_file_location("ism_exporter", SCRIPT)
        exporter = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(exporter)

        def frame(temp_byte, flags):
            data, nbits = rth13_row(temp_byte, flags, 62, 37)  # decoded values: T x10, RH%, counter
            return exporter.rth13_decode({"model": "chatthen_rth13", "len": nbits, "data": data})

        # Control: the same frame with the flags seen in the captures decodes.
        self.assertAlmostEqual(4.2, frame(0x2A, 0x00)["temperature_C"])
        # Flags bit 0 is the ninth bit of the temperature, not a flag and not a
        # minus sign: on 2026-12-18 the hourly series ran 25.5C (byte 255,
        # flags 0x00) -> 25.6C (byte 0, flags 0x01) -> 25.7C (byte 1, flags
        # 0x01) with the counter going on 206 -> 207 -> 208. The 2026-12-14
        # frames (byte 76..84, flags 0x01) are +33.2..+34.0C; read by the byte
        # alone they gave 7.6..8.4C - plausible for a heated house, and wrong.
        self.assertAlmostEqual(25.6, frame(0x00, 0x01)["temperature_C"])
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
        spec = importlib.util.spec_from_file_location("ism_exporter", SCRIPT)
        exporter = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(exporter)
        exporter.TAIL_BYTES = 1000
        exporter.MAX_READ_BYTES = 1600
        rows = ["{'time': %d, 'model': 'Nexus-TH', 'id': 17, 'n': %d}" % (1700000000 + i, i) for i in range(200)]
        path = Path(self.decode_dir) / "ISM-261118-183000-433920.txt"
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
