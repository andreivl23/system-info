import ctypes
import ctypes.util
import csv
import fcntl
import io
import os
from pathlib import Path
import pty
import re
import select
import signal
import shutil
import struct
import subprocess
import tempfile
import termios
import textwrap
import time
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "system-info.sh"
ZBAR = ctypes.util.find_library("zbar")
QRENCODE = shutil.which("qrencode")


def encode(value):
    return subprocess.run(
        ["bash", "-c", 'source "$1"; code128_modules "$2"', "_", str(SCRIPT), value],
        capture_output=True, text=True, check=False,
    )


def decode(modules):
    """Decode rasterized modules using libzbar, independent of our encoder."""
    line = b"".join((b"\x00" if bit == "1" else b"\xff") * 4 for bit in modules)
    white = b"\xff" * len(line)
    return decode_image(white * 16 + line * 96 + white * 16, len(line), 128)


def decode_ansi(output, cell_height=16):
    """Rasterize colored spaces, with the console's 1:2 cell aspect ratio."""
    rows = []
    for line in output.splitlines():
        if not line.startswith("\x1b["):
            continue
        background = None
        row = bytearray()
        for token in re.finditer(r"\x1b\[([0-9;]*)m|([^\x1b]+)", line):
            if token.group(1) is not None:
                for code in token.group(1).split(";"):
                    if code == "0":
                        background = None
                    elif code in ("40", "47"):
                        background = int(code)
            else:
                text = token.group(2)
                if text.strip(" ") or background not in (40, 47):
                    raise AssertionError("ANSI renderer must use colored spaces only")
                row.extend((b"\x00" if background == 40 else b"\xff") * (len(text) * 8))
        if row:
            rows.append(bytes(row))
    if not rows or len({len(row) for row in rows}) != 1:
        raise AssertionError("Malformed ANSI image")
    return decode_image(b"".join(row * cell_height for row in rows), len(rows[0]), len(rows) * cell_height)


def decode_image(data, width, height):
    lib = ctypes.CDLL(ZBAR)
    signatures = {
        "zbar_image_scanner_create": (ctypes.c_void_p, []),
        "zbar_image_scanner_set_config": (ctypes.c_int, [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int]),
        "zbar_image_create": (ctypes.c_void_p, []),
        "zbar_image_set_format": (None, [ctypes.c_void_p, ctypes.c_ulong]),
        "zbar_image_set_size": (None, [ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint]),
        "zbar_image_set_data": (None, [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p]),
        "zbar_scan_image": (ctypes.c_int, [ctypes.c_void_p, ctypes.c_void_p]),
        "zbar_image_first_symbol": (ctypes.c_void_p, [ctypes.c_void_p]),
        "zbar_symbol_get_data": (ctypes.c_char_p, [ctypes.c_void_p]),
        "zbar_image_destroy": (None, [ctypes.c_void_p]),
        "zbar_image_scanner_destroy": (None, [ctypes.c_void_p]),
    }
    for name, (result_type, args) in signatures.items():
        function = getattr(lib, name)
        function.restype = result_type
        function.argtypes = args

    pixels = ctypes.create_string_buffer(data)
    scanner = lib.zbar_image_scanner_create()
    image = lib.zbar_image_create()
    try:
        lib.zbar_image_scanner_set_config(scanner, 0, 0, 1)
        lib.zbar_image_set_format(image, int.from_bytes(b"Y800", "little"))
        lib.zbar_image_set_size(image, width, height)
        lib.zbar_image_set_data(image, pixels, len(data), None)
        if lib.zbar_scan_image(scanner, image) <= 0:
            raise AssertionError("Independent decoder found no barcode")
        symbol = lib.zbar_image_first_symbol(image)
        return lib.zbar_symbol_get_data(symbol).decode("utf-8")
    finally:
        lib.zbar_image_destroy(image)
        lib.zbar_image_scanner_destroy(scanner)


class EncodingTests(unittest.TestCase):
    def test_known_code128_b_vector(self):
        # AB: start B, 33, 34, checksum 102, stop; ten-module quiet zones.
        expected = ("0" * 10 + "11010010000" + "10100011000"
                    + "10001011000" + "11110101110" + "1100011101011" + "0" * 10)
        result = encode("AB")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), expected)

    def test_known_code128_c_vector(self):
        # 123456: start C, 12, 34, 56, checksum 44, stop.
        expected = ("0" * 10 + "11010011100" + "10110011100"
                    + "10001011000" + "11100010110" + "10001101110"
                    + "1100011101011" + "0" * 10)
        self.assertEqual(encode("123456").stdout.strip(), expected)

    def test_invalid_identifiers(self):
        for value in ("", "line\nbreak", "tab\there", "é", "\x7f"):
            with self.subTest(value=value):
                result = encode(value)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")

    @unittest.skipUnless(ZBAR, "libzbar is not installed")
    def test_independent_decoder(self):
        values = ["AB", "0", "00", "001234", "12345", "123456",
                  "FRANBM123456", "a12345b", "ab123456cd001234",
                  "  A  B  ", "asset-42/ABC", "A" * 80,
                  "".join(chr(code) for code in range(32, 127))]
        for value in values:
            with self.subTest(value=value):
                result = encode(value)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(decode(result.stdout.strip()), value)


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.dmi = self.root / "sys/class/dmi/id"
        self.dmi.mkdir(parents=True)
        (self.root / "proc").mkdir()
        self.env = dict(os.environ, SYSTEM_INFO_SYS_ROOT=str(self.root / "sys"),
                        SYSTEM_INFO_PROC_ROOT=str(self.root / "proc"), TERM="xterm")
        for name in ("TMUX", "TMUX_PANE", "SSH_TTY", "SSH_CONNECTION", "DISPLAY"):
            self.env.pop(name, None)

    def field(self, name, value):
        (self.dmi / name).write_text(value + "\n")

    def mock_command(self, name, body):
        binary = self.root / "bin"
        binary.mkdir(exist_ok=True)
        command = binary / name
        command.write_text("#!/bin/sh\n" + body)
        command.chmod(0o755)
        if not self.env["PATH"].startswith(str(binary) + os.pathsep):
            self.env["PATH"] = str(binary) + os.pathsep + self.env["PATH"]

    def mock_memory(self, data):
        fixture = self.root / "memory-dmi"
        fixture.write_text(textwrap.dedent(data))
        self.env["TEST_MEMORY_DMI"] = str(fixture)
        self.mock_command("dmidecode", 'cat "$TEST_MEMORY_DMI"\n')
        self.mock_command("lsblk", "exit 0\n")
        self.mock_command("lspci", "exit 0\n")

    def run_script(self, *args, **kwargs):
        kwargs.setdefault("stdin", subprocess.DEVNULL)
        return subprocess.run(["bash", str(SCRIPT), *args], env=self.env,
                              text=True, stderr=subprocess.PIPE, **kwargs)

    def exported_row(self):
        result = self.run_script("--tsv", stdout=subprocess.PIPE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(list(csv.reader(io.StringIO(result.stdout), delimiter="\t"))), 2)
        return result.stdout.splitlines()[1]

    def full_report_fixture(self):
        self.mock_memory("""\
            Memory Device
                Size: 8 GB
                Locator: DIMM A
                Type: DDR4
                Form Factor: SODIMM
            Memory Device
                Size: 8 GB
                Locator: DIMM B
                Type: DDR4
                Form Factor: SODIMM
            Memory Device
                Size: No Module Installed
                Locator: DIMM C
            """)
        self.field("sys_vendor", "Acme")
        self.field("product_name", 'Laptop "Pro", revision 1')
        self.field("product_serial", "001234")
        self.field("chassis_asset_tag", "000042")
        framebuffer = self.root / "sys/class/graphics/fb0"
        framebuffer.mkdir(parents=True)
        (framebuffer / "virtual_size").write_text("1920,1080\n")
        (self.root / "proc/cpuinfo").write_text('model name : Test CPU, "fast" edition\n')
        for name, model, part in (("BAT0", "L20M4PC1", "5B11B48811"), ("BAT1", "PACK42", "P42")):
            battery = self.root / "sys/class/power_supply" / name
            battery.mkdir(parents=True)
            for field, value in {"model_name": model, "part_number": part, "manufacturer": "SMP",
                                 "energy_full_design": "60000000", "energy_full": "54000000"}.items():
                (battery / field).write_text(value + "\n")
        self.mock_command("lspci", "printf '01:00.0 3D controller: NVIDIA Test GPU\\n'\n")
        self.mock_command("lsblk", "\n".join([
            "printf '%s\\n' 'PATH=\"/dev/nvme0n1\" TYPE=\"disk\" TRAN=\"nvme\" SIZE=\"1000000000000\" MODEL=\"Samsung Test SSD\" ROTA=\"0\"'",
            "printf '%s\\n' 'PATH=\"/dev/sda\" TYPE=\"disk\" TRAN=\"sata\" SIZE=\"500000000000\" MODEL=\"HGST Test HDD\" ROTA=\"1\"'", '',
        ]))
        self.smart_log = self.root / "smart-calls"
        self.env["TEST_SMART_LOG"] = str(self.smart_log)
        self.mock_command("smartctl", "\n".join([
            'printf "%s\\n" "$3" >>"$TEST_SMART_LOG"',
            'printf \'%s\\n\' \'{"smart_status":{"passed":true},"nvme_smart_health_information_log":{"data_units_written":2000000}}\'', '',
        ]))

    def mock_presentation(self):
        self.presentation_tmp = self.root / "presentation-tmp"
        self.presentation_tmp.mkdir()
        self.env["TMPDIR"] = str(self.presentation_tmp)
        font = self.root / "small-font.psf"
        font.write_text("small font fixture\n")
        self.env["SYSTEM_INFO_CONSOLE_FONT"] = str(font)
        self.font_log = self.root / "font-calls"
        self.report_copy = self.root / "report-copy"
        self.env["TEST_FONT_LOG"] = str(self.font_log)
        self.env["TEST_REPORT_COPY"] = str(self.report_copy)
        self.mock_command("tty", "printf '/dev/tty1\\n'\n")
        self.mock_command("setfont", "\n".join([
            'printf "%s\\n" "$*" >>"$TEST_FONT_LOG"',
            'if [ "$3" = -O ]; then',
            '  printf "original font and unicode map\\n" >"$4"',
            '  [ "${TEST_FONT_SAVE_FAIL:-0}" != 1 ] || exit 1',
            'elif [ "$3" = "$SYSTEM_INFO_CONSOLE_FONT" ] || [ "$3" = "${SYSTEM_INFO_DENSE_QR_FONT:-}" ]; then',
            '  [ "${TEST_FONT_LOAD_FAIL:-0}" != 1 ] || exit 1',
            'else',
            '  [ "${TEST_FONT_RESTORE_FAIL:-0}" != 1 ] || exit 1',
            '  [ "$(cat "$3")" = "original font and unicode map" ] || exit 2',
            'fi', '',
        ]))
        self.mock_command("less", "\n".join([
            'for report; do :; done',
            'cat "$report" >"$TEST_REPORT_COPY"',
            'printf "PAGER_READY\\n"',
            'if [ -n "${TEST_PAGER_SIGNAL:-}" ]; then',
            '  kill "-$TEST_PAGER_SIGNAL" "$PPID"',
            '  exit 0',
            'fi',
            'if [ -n "${TEST_PAGER_EXIT:-}" ]; then',
            '  exit "$TEST_PAGER_EXIT"',
            'fi',
            'IFS= read -r answer', '',
        ]))

    def run_console(self, *args, answers="", rows=33, columns=120,
                    presentation=False, ready_answers=()):
        if not presentation:
            args = (*args, "--no-pager", "--font", "keep")
        pending = list(ready_answers)
        master, slave = pty.openpty()
        process = None
        try:
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, columns, 0, 0))
            def own_console():
                os.setsid()
                fcntl.ioctl(0, termios.TIOCSCTTY, 0)

            process = subprocess.Popen(["bash", str(SCRIPT), *args], env=self.env,
                                       stdin=slave, stdout=slave, stderr=subprocess.PIPE,
                                       preexec_fn=own_console)
            os.close(slave)
            slave = None
            if answers:
                os.write(master, answers.encode())
            output = bytearray()
            deadline = time.monotonic() + 10
            while True:
                self.assertLess(time.monotonic(), deadline,
                                f"Console interaction timed out; last output: {bytes(output[-1200:])!r}")
                if select.select([master], [], [], 0.1)[0]:
                    try:
                        chunk = os.read(master, 16384)
                    except OSError as error:
                        if error.errno != 5:  # EIO means the pty slave was closed.
                            raise
                        break
                    if not chunk:
                        break
                    output.extend(chunk)
                    while pending and pending[0][0].encode() in output:
                        _, response = pending.pop(0)
                        os.write(master, response.encode())
            _, errors = process.communicate(timeout=2)
            return subprocess.CompletedProcess(process.args, process.returncode,
                                               output.decode(), errors.decode())
        finally:
            if process is not None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                if process.poll() is None:
                    process.wait()
                process.stderr.close()
            if slave is not None:
                os.close(slave)
            os.close(master)

    @unittest.skipUnless(shutil.which("jq"), "SMART fixture needs jq")
    def test_tsv_contains_every_report_field_in_stable_columns(self):
        self.full_report_fixture()
        result = self.run_script("--tsv", stdout=subprocess.PIPE)
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = list(csv.reader(io.StringIO(result.stdout), delimiter="\t"))
        self.assertEqual(len(rows), 2)
        headers, values = rows
        self.assertEqual(headers, ["Model", "Serial", "Asset tag", "CPU", "RAM", "RAM modules",
                                   "Battery model", "Battery manufacturer", "Battery part number",
                                   "Battery health", "dGPU", "Storage", "Screen resolution",
                                   "Wi-Fi module", "ID/name", "Notes"])
        self.assertEqual(len(values), len(headers))
        data = dict(zip(headers, values))
        self.assertEqual(data["Model"], 'Acme Laptop "Pro", revision 1')
        self.assertEqual(data["Serial"], "001234")
        self.assertEqual(data["Asset tag"], "000042")
        self.assertEqual(data["CPU"], 'Test CPU, "fast" edition')
        self.assertEqual(data["RAM"], "16 GB DDR4")
        self.assertIn("2 installed, 1 empty slots", data["RAM modules"])
        for slot in ("DIMM A", "DIMM B"):
            self.assertIn(f"{slot}: 8 GB DDR4 (SODIMM)", data["RAM modules"])
        self.assertEqual(data["Battery model"], "BAT0: L20M4PC1; BAT1: PACK42")
        self.assertEqual(data["Battery manufacturer"], "BAT0: SMP; BAT1: SMP")
        self.assertEqual(data["Battery part number"], "BAT0: 5B11B48811; BAT1: P42")
        self.assertEqual(data["Battery health"], "BAT0: 90%; BAT1: 90%")
        self.assertEqual(data["dGPU"], "NVIDIA Test GPU")
        self.assertEqual(data["Screen resolution"], "fb0: 1920x1080 (framebuffer)")
        for value in ("Samsung Test SSD | 1 TB SSD", "HGST Test HDD | 500 GB HDD",
                      "SMART overall-health: PASSED", "Lifetime writes: 1.024 TB"):
            self.assertIn(value, data["Storage"])
        self.assertNotIn("\x1b", result.stdout)

    def wireless_fixture(self):
        interface = self.root / "sys/class/net/wlan0"
        (interface / "wireless").mkdir(parents=True)
        device = interface / "device"
        device.mkdir()
        (device / "uevent").write_text("PCI_SLOT_NAME=0000:03:00.0\nPCI_ID=8086:2723\n")
        (device / "driver").symlink_to("/drivers/iwlwifi")
        self.mock_command("lspci", "\n".join([
            'if [ "$1" = -s ] && [ "$2" = 0000:03:00.0 ]; then',
            "  printf '03:00.0 Network controller: Intel Wi-Fi 6 AX200\\n'",
            'fi', '',
        ]))

    def test_wifi_module_in_normal_report_and_spreadsheet(self):
        self.mock_memory("")
        self.wireless_fixture()
        # A wired adapter must not appear in the Wi-Fi field.
        (self.root / "sys/class/net/eth0/device").mkdir(parents=True)
        report = self.run_script("--no-barcodes", stdout=subprocess.PIPE)
        self.assertEqual(report.returncode, 0, report.stderr)
        expected = "wlan0: Intel Wi-Fi 6 AX200 (driver: iwlwifi)"
        self.assertIn("Wi-Fi module: " + expected, report.stdout)
        exported = self.run_script("--tsv", stdout=subprocess.PIPE)
        headers, values = list(csv.reader(io.StringIO(exported.stdout), delimiter="\t"))
        self.assertEqual(dict(zip(headers, values))["Wi-Fi module"], expected)

    def test_usb_wifi_and_pci_id_fallback(self):
        self.mock_memory("")
        self.wireless_fixture()
        self.mock_command("lspci", "exit 1\n")
        interface = self.root / "sys/class/net/wlan1"
        (interface / "wireless").mkdir(parents=True)
        usb = self.root / "sys/devices/usb1/1-1"
        (usb / "1-1:1.0").mkdir(parents=True)
        (interface / "device").symlink_to(usb / "1-1:1.0")
        (usb / "manufacturer").write_text("Realtek\n")
        (usb / "product").write_text("802.11ac Adapter\n")
        (usb / "1-1:1.0/driver").symlink_to("/drivers/rtl88xxau")
        report = self.run_script("--no-barcodes", stdout=subprocess.PIPE)
        self.assertEqual(report.returncode, 0, report.stderr)
        self.assertIn("wlan0: PCI 8086:2723 (driver: iwlwifi)", report.stdout)
        self.assertIn("wlan1: Realtek 802.11ac Adapter (driver: rtl88xxau)", report.stdout)

    def test_missing_wifi_is_marked_unavailable(self):
        self.mock_memory("")
        result = self.run_script("--tsv", stdout=subprocess.PIPE)
        headers, values = list(csv.reader(io.StringIO(result.stdout), delimiter="\t"))
        self.assertEqual(dict(zip(headers, values))["Wi-Fi module"],
                         "Unavailable (no wireless interfaces detected)")
        self.assertEqual(values[-2:], ["", ""])

    def test_csv_and_tsv_metadata_round_trip(self):
        self.mock_memory("")
        self.field("product_name", 'Laptop, "Pro"')
        for option, delimiter in (("--csv", ","), ("--tsv", "\t")):
            result = self.run_script(option, "--id", "00142", "--notes",
                                     'Screen, "scratched"\nNeeds\tinspection', stdout=subprocess.PIPE)
            self.assertEqual(result.returncode, 0, result.stderr)
            rows = list(csv.reader(io.StringIO(result.stdout), delimiter=delimiter))
            self.assertEqual(len(rows), 2)
            self.assertTrue(all(len(row) == 16 for row in rows))
            data = dict(zip(*rows))
            self.assertEqual(data["Model"], 'Laptop, "Pro"')
            self.assertEqual(data["ID/name"], "00142")
            self.assertEqual(data["Notes"], 'Screen, "scratched"; Needs inspection')
            self.assertNotIn("\x1b", result.stdout)

    def test_optional_export_input_does_not_contaminate_csv(self):
        self.mock_memory("")
        result = self.run_script("--csv", "--prompt-export", input="Unit 42\nBattery worn\n",
                                 stdin=None, stdout=subprocess.PIPE)
        self.assertEqual(result.returncode, 0, result.stderr)
        headers, values = list(csv.reader(io.StringIO(result.stdout)))
        data = dict(zip(headers, values))
        self.assertEqual(data["ID/name"], "Unit 42")
        self.assertEqual(data["Notes"], "Battery worn")
        self.assertIn("ID/name (optional", result.stderr)
        self.assertIn("Notes (optional", result.stderr)
        result = self.run_script("--csv", "--name", "Saved ID", "--notes", "Saved notes",
                                 "--prompt-export", input="\n\n", stdin=None, stdout=subprocess.PIPE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(list(csv.reader(io.StringIO(result.stdout)))[1][-2:], ["Saved ID", "Saved notes"])

    @unittest.skipUnless(ZBAR and QRENCODE, "QR checks need zbar and qrencode")
    def test_qr_includes_wifi_id_and_notes(self):
        self.mock_memory("")
        self.wireless_fixture()
        result = self.run_script("--barcodes-only", "--format", "qr", "--id", "Unit 42",
                                 "--notes", 'Screen, "scratched"', stdout=subprocess.PIPE)
        self.assertEqual(result.returncode, 0, result.stderr)
        cells = next(csv.reader([decode_ansi(result.stdout)], delimiter="\t"))
        self.assertEqual(len(cells), 16)
        self.assertEqual(cells[-3:], ["wlan0: Intel Wi-Fi 6 AX200 (driver: iwlwifi)",
                                      "Unit 42", 'Screen, "scratched"'])

    def test_metadata_options_require_values(self):
        for option in ("--id", "--name", "--notes"):
            result = self.run_script(option, stdout=subprocess.PIPE)
            self.assertEqual(result.returncode, 2)

    def test_framebuffer_resolution_in_report_and_spreadsheet(self):
        self.mock_memory("")
        for name, value in (("fb0", "1920,1080"), ("fb1", "1280,720"), ("fb2", "bad data")):
            directory = self.root / "sys/class/graphics" / name
            directory.mkdir(parents=True)
            (directory / "virtual_size").write_text(value + "\n")
        expected = "fb0: 1920x1080 (framebuffer); fb1: 1280x720 (framebuffer)"
        report = self.run_script("--no-barcodes", stdout=subprocess.PIPE)
        self.assertEqual(report.returncode, 0, report.stderr)
        self.assertIn("Screen resolution: " + expected, report.stdout)
        exported = self.run_script("--tsv", stdout=subprocess.PIPE)
        self.assertEqual(exported.returncode, 0, exported.stderr)
        headers, values = list(csv.reader(io.StringIO(exported.stdout), delimiter="\t"))
        self.assertEqual(dict(zip(headers, values))["Screen resolution"], expected)

    def resolution(self):
        result = subprocess.run(
            ["bash", "-c", 'source "$1"; screen_resolution', "_", str(SCRIPT)],
            env=self.env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_desktop_resolution_uses_active_connected_outputs(self):
        self.env["DISPLAY"] = ":99"
        self.mock_command("xrandr", "\n".join([
            "printf '%s\\n' 'eDP-1 connected primary 1920x1080+0+0 normal'",
            "printf '%s\\n' 'DP-1 connected 2560x1440-2560+0 normal'",
            "printf '%s\\n' 'HDMI-1 disconnected normal'",
            "printf '%s\\n' 'DP-2 connected normal'", "",
        ]))
        self.assertEqual(self.resolution(), "eDP-1: 1920x1080; DP-1: 2560x1440")

    def test_drm_fallback_labels_preferred_modes_and_skips_disconnected(self):
        self.env["DISPLAY"] = ":99"
        self.mock_command("xrandr", "exit 1\n")
        framebuffer = self.root / "sys/class/graphics/fb0"
        framebuffer.mkdir(parents=True)
        (framebuffer / "virtual_size").write_text("0,1080\n")
        for name, status, modes in (
            ("card0-eDP-1", "connected", "1920x1080\n1280x720\n"),
            ("card0-HDMI-A-1", "disconnected", "3840x2160\n"),
            ("card0-DP-1", "connected", "invalid\n"),
        ):
            connector = self.root / "sys/class/drm" / name
            connector.mkdir(parents=True)
            (connector / "status").write_text(status + "\n")
            (connector / "modes").write_text(modes)
        self.assertEqual(self.resolution(), "card0-eDP-1: 1920x1080 (preferred mode)")

    def test_missing_display_information_is_unavailable(self):
        self.assertEqual(self.resolution(), "Unavailable")

    def test_tsv_control_characters_do_not_add_rows_or_columns(self):
        self.mock_memory("")
        self.field("product_name", 'Laptop "Quoted"\tRev\rB')
        self.field("product_serial", "001234\tX")
        result = self.run_script("--tsv", stdout=subprocess.PIPE)
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = list(csv.reader(io.StringIO(result.stdout), delimiter="\t"))
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(len(row) == 16 for row in rows))
        self.assertEqual(rows[1][0], 'Laptop "Quoted" Rev B')
        self.assertEqual(rows[1][1], "001234 X")

    def mock_report_first_viewer(self):
        self.mock_presentation()
        self.mock_memory("")
        self.normal_report = self.root / "normal-report"
        self.env["TEST_NORMAL_REPORT"] = str(self.normal_report)
        self.mock_command("less", "\n".join([
            'for report; do :; done',
            'if grep -q "^System Information$" "$report"; then',
            '  [ ! -e "$TEST_FONT_LOG" ] || exit 9',
            '  cat "$report" >"$TEST_NORMAL_REPORT"',
            '  printf "NORMAL_REPORT_READY\\n"',
            'else',
            '  [ -e "$TEST_FONT_LOG" ] || exit 10',
            '  cat "$report" >"$TEST_REPORT_COPY"',
            '  printf "CODE_REPORT_READY\\n"',
            'fi',
            'IFS= read -r answer', '',
        ]))

    def test_report_first_then_optional_barcode_with_reduced_font(self):
        self.mock_report_first_viewer()
        self.field("product_serial", "AB")
        result = self.run_console(presentation=True, ready_answers=(
            ("NORMAL_REPORT_READY", "q\n"),
            ("Select 1, 2 or 3", "2\n"),
            ("CODE_REPORT_READY", "q\n"),
        ))
        self.assertEqual(result.returncode, 0, result.stderr)
        report = self.normal_report.read_text()
        self.assertIn("System Information", report)
        self.assertNotIn("Scan identifiers", report)
        self.assertNotIn("Spreadsheet QR", report)
        self.assertIn("Scan identifiers", self.report_copy.read_text())
        self.assertNotIn("System Information", self.report_copy.read_text())
        self.assertEqual(len(self.font_log.read_text().splitlines()), 3)
        self.assertEqual(list(self.presentation_tmp.iterdir()), [])

    @unittest.skipUnless(ZBAR and QRENCODE and shutil.which("jq"), "QR fixture needs zbar, qrencode and jq")
    def test_qr_after_normal_report_reuses_snapshot(self):
        self.mock_report_first_viewer()
        self.full_report_fixture()
        self.mock_command("stty", "printf '135 240\\n'\n")
        result = self.run_console(presentation=True, ready_answers=(
            ("NORMAL_REPORT_READY", "q\n"),
            ("Select 1, 2 or 3", "1\n"),
            ("CODE_REPORT_READY", "q\n"),
        ))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.smart_log.read_text().splitlines(), ["/dev/nvme0n1", "/dev/sda"])
        cells = next(csv.reader([decode_ansi(self.report_copy.read_text())], delimiter="\t"))
        self.assertEqual(cells[1:3], ["001234", "000042"])
        self.assertIn("Serial: 001234", self.normal_report.read_text())
        self.assertEqual(len(self.font_log.read_text().splitlines()), 3)
        self.assertEqual(list(self.presentation_tmp.iterdir()), [])

    def test_close_after_report_never_changes_font(self):
        self.mock_presentation()
        self.mock_memory("")
        for answer in ("3\n", "\n"):
            with self.subTest(answer=answer):
                result = self.run_console(presentation=True, ready_answers=(
                    ("PAGER_READY", "q\n"), ("Select 1, 2 or 3", answer),
                ))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("3) Close without displaying a code", result.stdout)
                self.assertIn("Select 1, 2 or 3 [3]", result.stdout)
                self.assertEqual(result.stdout.count("PAGER_READY"), 1)
                self.assertFalse(self.font_log.exists())
                self.assertNotIn("Scan identifiers", self.report_copy.read_text())
                self.assertEqual(list(self.presentation_tmp.iterdir()), [])

    def test_explicit_format_shows_normal_report_before_code_without_choice(self):
        self.mock_report_first_viewer()
        self.field("product_serial", "AB")
        result = self.run_console("--format", "barcode", presentation=True, ready_answers=(
            ("NORMAL_REPORT_READY", "q\n"), ("CODE_REPORT_READY", "q\n"),
        ))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("Select 1", result.stdout)
        self.assertTrue(self.normal_report.exists())
        self.assertTrue(self.report_copy.exists())
        self.assertEqual(len(self.font_log.read_text().splitlines()), 3)

    def test_plain_report_never_changes_font(self):
        self.mock_presentation()
        self.mock_memory("")
        result = self.run_console("--no-barcodes", presentation=True,
                                  ready_answers=(("PAGER_READY", "q\n"),))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.font_log.exists())
        self.assertNotIn("Select 1", result.stdout)

    def test_redirected_default_output_contains_only_normal_report(self):
        self.mock_memory("")
        result = self.run_script(stdout=subprocess.PIPE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("System Information", result.stdout)
        self.assertNotIn("Spreadsheet QR", result.stdout)
        self.assertNotIn("Scan identifiers", result.stdout)
        self.assertNotIn("Select 1", result.stdout)

    def test_header_export_needs_no_hardware_commands(self):
        binary = self.root / "bin"
        binary.mkdir()
        (binary / "bash").symlink_to(shutil.which("bash"))
        self.env["PATH"] = str(binary)
        result = self.run_script("--tsv-header", stdout=subprocess.PIPE)
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = list(csv.reader(io.StringIO(result.stdout), delimiter="\t"))
        self.assertEqual(len(rows), 1)
        self.assertEqual(len(rows[0]), 16)
        self.assertEqual(rows[0][1:3], ["Serial", "Asset tag"])

    @unittest.skipUnless(ZBAR and QRENCODE and shutil.which("jq"), "QR fixture needs zbar, qrencode and jq")
    def test_full_qr_and_human_report_share_one_hardware_snapshot(self):
        self.full_report_fixture()
        result = self.run_script("--format", "qr", stdout=subprocess.PIPE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.smart_log.read_text().splitlines(), ["/dev/nvme0n1", "/dev/sda"])
        payload = decode_ansi(result.stdout)
        cells = next(csv.reader([payload], delimiter="\t"))
        self.assertEqual(cells[0], 'Acme Laptop "Pro", revision 1')
        self.assertEqual(cells[1:3], ["001234", "000042"])
        self.assertIn("Battery BAT0 part number: 5B11B48811", result.stdout)
        self.assertIn("BAT0: 5B11B48811", cells[8])
        self.assertIn("HGST Test HDD", cells[11])

    @unittest.skipUnless(ZBAR and QRENCODE and shutil.which("jq"), "QR fixture needs zbar, qrencode and jq")
    def test_large_spreadsheet_qr_uses_square_dense_font_and_restores_original(self):
        self.mock_presentation()
        self.full_report_fixture()
        dense_font = self.root / "dense-font.psf"
        dense_font.write_text("8x8 font fixture\n")
        self.env["SYSTEM_INFO_DENSE_QR_FONT"] = str(dense_font)
        self.mock_command("stty", "\n".join([
            'if grep -Fq "$SYSTEM_INFO_DENSE_QR_FONT" "$TEST_FONT_LOG"; then',
            "  printf '135 240\\n'",
            'else',
            "  printf '67 240\\n'",
            'fi', '',
        ]))
        result = self.run_console("--barcodes-only", "--format", "qr", presentation=True,
                                  ready_answers=(("PAGER_READY", "q\n"),))
        self.assertEqual(result.returncode, 0, result.stderr)
        report = self.report_copy.read_text()
        self.assertNotIn("QR needs", report)
        payload = decode_ansi(report, cell_height=8)
        self.assertEqual(payload, self.exported_row())
        calls = self.font_log.read_text().splitlines()
        self.assertEqual(len(calls), 4)
        self.assertIn(str(dense_font), calls[2])
        self.assertTrue(calls[3].endswith("/original-font.psf"))
        self.assertEqual(list(self.presentation_tmp.iterdir()), [])

    @unittest.skipUnless(shutil.which("less"), "less is not installed")
    def test_actual_viewer_stays_open_and_scrolls_until_q(self):
        self.mock_memory("")
        # Produce more than one screen of report data.
        self.field("product_name", "Beginning of report")
        for index in range(30):
            battery = self.root / "sys/class/power_supply" / f"BAT{index}"
            battery.mkdir(parents=True)
            (battery / "model_name").write_text(f"Battery model {index}\n")
        self.env["LESS"] = "-F -E"  # User presets must not cause early exit.
        result = self.run_console("--no-barcodes", "--font", "keep", presentation=True,
                                  ready_answers=(("q closes report", "G"), ("dGPU:", "q")))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Beginning of report", result.stdout)
        self.assertIn("Battery model 29", result.stdout)
        self.assertIn("Storage", result.stdout)

    def test_small_font_restored_after_closing_report(self):
        self.mock_presentation()
        self.field("product_serial", "AB")
        result = self.run_console("--barcodes-only", "--format", "barcode", presentation=True,
                                  ready_answers=(("PAGER_READY", "q\n"),))
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.font_log.read_text().splitlines()
        self.assertEqual(len(calls), 3)
        self.assertTrue(calls[0].startswith("-C /dev/tty1 -O "))
        self.assertEqual(calls[1], "-C /dev/tty1 " + self.env["SYSTEM_INFO_CONSOLE_FONT"])
        self.assertTrue(calls[2].endswith("/original-font.psf"))
        self.assertIn("Serial: AB", self.report_copy.read_text())
        self.assertEqual(list(self.presentation_tmp.iterdir()), [])

    def test_font_change_targets_tmux_client_console(self):
        self.mock_presentation()
        self.field("product_serial", "AB")
        self.env["TMUX"] = "/tmp/mock-tmux,100,0"
        self.mock_command("tty", "printf '/dev/pts/999\\n'\n")
        self.mock_command("tmux", '''\
case "$1" in
  display-message) printf '/dev/tty3\\n' ;;
  refresh-client) exit 0 ;;
  *) exit 1 ;;
esac
''')
        result = self.run_console("--barcodes-only", "--format", "barcode", presentation=True,
                                  ready_answers=(("PAGER_READY", "q\n"),))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(all(line.startswith("-C /dev/tty3 ") for line in self.font_log.read_text().splitlines()))
        self.assertEqual(list(self.presentation_tmp.iterdir()), [])

    def test_font_restored_when_pager_fails(self):
        self.mock_presentation()
        self.field("product_serial", "AB")
        self.env["TEST_PAGER_EXIT"] = "7"
        result = self.run_console("--barcodes-only", "--format", "barcode", presentation=True)
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertTrue(self.font_log.read_text().splitlines()[-1].endswith("/original-font.psf"))
        self.assertEqual(list(self.presentation_tmp.iterdir()), [])

    def test_font_restored_when_report_generation_fails(self):
        self.mock_presentation()
        self.mock_memory("")
        self.field("product_serial", "AB")
        self.mock_command("qrencode", "exit 1\n")
        result = self.run_console("--barcodes-only", "--format", "qr", presentation=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("QR generation failed", result.stderr)
        self.assertFalse(self.report_copy.exists())
        self.assertTrue(self.font_log.read_text().splitlines()[-1].endswith("/original-font.psf"))
        self.assertEqual(list(self.presentation_tmp.iterdir()), [])

    def test_font_restored_on_caught_signals(self):
        self.mock_presentation()
        self.field("product_serial", "AB")
        for name, status in (("INT", 130), ("TERM", 143), ("HUP", 129)):
            with self.subTest(signal=name):
                self.font_log.unlink(missing_ok=True)
                self.env["TEST_PAGER_SIGNAL"] = name
                result = self.run_console("--barcodes-only", "--format", "barcode", presentation=True)
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertEqual(len(self.font_log.read_text().splitlines()), 3)
                self.assertEqual(list(self.presentation_tmp.iterdir()), [])

    def test_font_save_failure_does_not_load_small_font(self):
        self.mock_presentation()
        self.field("product_serial", "AB")
        self.env["TEST_FONT_SAVE_FAIL"] = "1"
        result = self.run_console("--barcodes-only", "--format", "barcode", presentation=True,
                                  ready_answers=(("PAGER_READY", "q\n"),))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Could not save the console font", result.stderr)
        self.assertEqual(len(self.font_log.read_text().splitlines()), 1)
        self.assertEqual(list(self.presentation_tmp.iterdir()), [])

    def test_font_load_failure_restores_saved_font_and_continues(self):
        self.mock_presentation()
        self.field("product_serial", "AB")
        self.env["TEST_FONT_LOAD_FAIL"] = "1"
        result = self.run_console("--barcodes-only", "--format", "barcode", presentation=True,
                                  ready_answers=(("PAGER_READY", "q\n"),))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Could not apply the temporary font", result.stderr)
        self.assertEqual(len(self.font_log.read_text().splitlines()), 3)
        self.assertEqual(list(self.presentation_tmp.iterdir()), [])

    def test_saved_font_is_retained_if_restoration_fails(self):
        self.mock_presentation()
        self.field("product_serial", "AB")
        self.env["TEST_FONT_RESTORE_FAIL"] = "1"
        result = self.run_console("--barcodes-only", "--format", "barcode", presentation=True,
                                  ready_answers=(("PAGER_READY", "q\n"),))
        self.assertEqual(result.returncode, 1)
        self.assertIn("Could not restore the console font. Saved font:", result.stderr)
        backup = next(self.presentation_tmp.glob("*/original-font.psf"))
        self.assertIn(str(backup), result.stderr)
        self.assertEqual(backup.read_text(), "original font and unicode map\n")
        self.assertFalse((backup.parent / "report.txt").exists())

    def test_viewer_preserves_real_terminal_width_checks(self):
        self.mock_presentation()
        self.field("product_serial", "ABCDEFG")
        result = self.run_console("--barcodes-only", "--format", "barcode", "--font", "keep",
                                  presentation=True, ready_answers=(("PAGER_READY", "q\n"),))
        self.assertEqual(result.returncode, 0, result.stderr)
        report = self.report_copy.read_text()
        self.assertIn("Barcode needs 132 columns (terminal has 120)", report)
        self.assertNotIn("\x1b", report)
        self.assertFalse(self.font_log.exists())

    @unittest.skipUnless(ZBAR, "libzbar is not installed")
    def test_smaller_font_allows_132_column_barcode(self):
        self.mock_presentation()
        self.field("product_serial", "ABCDEFG")
        # Simulate the dimensions reported after an 8x16 font is loaded.
        self.mock_command("stty", "printf '67 240\\n'\n")
        result = self.run_console("--barcodes-only", "--format", "barcode", presentation=True,
                                  ready_answers=(("PAGER_READY", "q\n"),))
        self.assertEqual(result.returncode, 0, result.stderr)
        report = self.report_copy.read_text()
        self.assertNotIn("Barcode needs", report)
        self.assertEqual(decode_ansi(report), "ABCDEFG")

    @unittest.skipUnless(ZBAR and QRENCODE, "QR checks need libzbar and qrencode")
    def test_cached_spreadsheet_qr_decodes_and_needs_no_intermediate_input(self):
        self.mock_presentation()
        self.mock_memory("")
        self.field("product_serial", "ABCDEFG")
        self.field("chassis_asset_tag", "ASSET0042")
        self.mock_command("stty", "printf '135 240\\n'\n")
        result = self.run_console("--barcodes-only", "--format", "qr", presentation=True,
                                  ready_answers=(("PAGER_READY", "q\n"),))
        self.assertEqual(result.returncode, 0, result.stderr)
        report = self.report_copy.read_text()
        self.assertEqual(decode_ansi(report), self.exported_row())
        self.assertEqual(report.count("Spreadsheet QR"), 1)
        self.assertNotIn("Scan serial, then press Enter", report)

    @unittest.skipUnless(shutil.which("less"), "less is not installed")
    def test_actual_viewer_keeps_short_colored_report_open(self):
        self.field("product_serial", "AB")
        self.env["LESS"] = "-F -E"
        result = self.run_console("--barcodes-only", "--format", "barcode", "--font", "keep",
                                  presentation=True, ready_answers=(("q closes report", "q"),))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Serial: AB", result.stdout)
        self.assertIn("\x1b[40m", result.stdout)
        self.assertIn("q closes report", result.stdout)

    def test_ssh_session_keeps_font_and_uses_viewer(self):
        self.mock_presentation()
        self.field("product_serial", "AB")
        self.env["SSH_CONNECTION"] = "127.0.0.1 1234 127.0.0.1 22"
        result = self.run_console("--barcodes-only", "--format", "barcode", presentation=True,
                                  ready_answers=(("PAGER_READY", "q\n"),))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.report_copy.exists())
        self.assertFalse(self.font_log.exists())

    def test_redirected_output_skips_font_and_viewer(self):
        self.mock_presentation()
        self.field("product_serial", "AB")
        result = self.run_script("--barcodes-only", "--format", "barcode", stdout=subprocess.PIPE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Serial: AB", result.stdout)
        self.assertFalse(self.report_copy.exists())
        self.assertFalse(self.font_log.exists())
        self.assertEqual(list(self.presentation_tmp.iterdir()), [])

    def test_viewer_without_less_waits_for_acknowledgement(self):
        self.field("product_serial", "AB")
        binary = self.root / "bin"
        binary.mkdir()
        for name in ("bash", "head", "sed", "stty", "mktemp", "cat", "rm", "rmdir"):
            (binary / name).symlink_to(shutil.which(name))
        self.env["PATH"] = str(binary)
        result = self.run_console("--barcodes-only", "--format", "barcode", "--font", "keep",
                                  presentation=True,
                                  ready_answers=(("Press Enter to close the report:", "\n"),))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Serial: AB", result.stdout)
        self.assertIn("Install less for scrolling", result.stdout)

    def test_fallbacks_and_exact_identifier_text(self):
        self.field("product_serial", "To Be Filled By O.E.M.")
        self.field("chassis_serial", "SN123456")
        self.field("chassis_asset_tag", "Not Specified")
        self.field("board_asset_tag", "  asset  0042  ")
        result = self.run_script("--barcodes-only", "--format", "barcode", stdout=subprocess.PIPE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Serial: SN123456", result.stdout)
        self.assertIn("Asset tag: asset  0042", result.stdout)
        self.assertNotIn("Storage", result.stdout)
        self.assertIn("\x1b[40m", result.stdout)
        self.assertTrue(result.stdout.isascii())

    def test_missing_identifiers_have_no_barcodes(self):
        self.field("chassis_asset_tag", "No Asset Information")
        result = self.run_script("--barcodes-only", "--format", "barcode", stdout=subprocess.PIPE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Serial: Unavailable", result.stdout)
        self.assertIn("Asset tag: Unavailable", result.stdout)
        self.assertNotIn("\x1b", result.stdout)

    def test_report_preserves_hardware_summary(self):
        self.field("product_serial", "ABC1234")
        self.field("sys_vendor", "Example")
        self.field("product_name", "Laptop")
        (self.root / "proc/cpuinfo").write_text("model name : Test CPU\n")
        (self.root / "proc/meminfo").write_text("MemTotal: 8048128 kB\n")
        binary = self.root / "bin"
        binary.mkdir()
        for command in ("lsblk", "lspci", "dmidecode"):
            path = binary / command
            path.write_text("#!/usr/bin/env bash\nexit 1\n")
            path.chmod(0o755)
        self.env["PATH"] = str(binary) + os.pathsep + self.env["PATH"]
        result = self.run_script("--no-barcodes", stdout=subprocess.PIPE)
        self.assertEqual(result.returncode, 0, result.stderr)
        for field in ("Model: Example Laptop", "Serial: ABC1234", "CPU: Test CPU",
                      "RAM: 8 GB", "Battery: Unavailable", "dGPU: none", "Storage"):
            self.assertIn(field, result.stdout)
        self.assertNotIn("\x1b", result.stdout)

    def test_memory_configuration_reports_modules_and_empty_slots(self):
        self.mock_memory("""\
            # dmidecode 3.6
            Handle 0x0010, DMI type 16, 23 bytes
            Physical Memory Array
                Maximum Capacity: 64 GB
                Number Of Devices: 4

            Handle 0x0011, DMI type 17, 92 bytes
            Memory Device
                Size: 8192 MB
                Form Factor: SODIMM
                Locator: DIMM A1
                Bank Locator: BANK 0
                Type: DDR4
                Non-Volatile Size: None

            Handle 0x0012, DMI type 17, 92 bytes
            Memory Device
                Size: 16 GB
                Form Factor: SODIMM
                Locator: DIMM B1
                Type: DDR4

            Handle 0x0013, DMI type 17, 92 bytes
            Memory Device
                Size: No Module Installed
                Locator: DIMM A2

            Handle 0x0014, DMI type 17, 92 bytes
            Memory Device
                Size: No Module Installed
                Locator: DIMM B2
            """)
        result = self.run_script("--no-barcodes", stdout=subprocess.PIPE)
        self.assertEqual(result.returncode, 0, result.stderr)
        for field in ("RAM: 24 GB DDR4", "RAM modules: 2 installed, 2 empty slots",
                      "DIMM A1: 8192 MB DDR4 (SODIMM)", "DIMM B1: 16 GB DDR4 (SODIMM)"):
            self.assertIn(field, result.stdout)
        self.assertNotIn("DIMM A2:", result.stdout)
        self.assertNotIn("DIMM B2:", result.stdout)
        result = self.run_console("--no-barcodes")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("Select 1 or 2", result.stdout)

    def test_memory_configuration_preserves_unknown_size_and_slot_status(self):
        self.mock_memory("""\
            Memory Device
                Size: Unknown
                Locator: Not Specified
                Form Factor: Row Of Chips
                Type: LPDDR5

            Memory Device
                Locator: Missing size field
                Type: Unknown
            """)
        result = self.run_script("--no-barcodes", stdout=subprocess.PIPE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("RAM modules: 1 installed, 0 empty slots, unknown slot status: 1", result.stdout)
        self.assertIn("Module 1: size unknown LPDDR5 (Row Of Chips)", result.stdout)

    def test_memory_configuration_handles_failed_and_empty_dmi(self):
        self.mock_memory("")
        (self.root / "proc/meminfo").write_text("MemTotal: 8048128 kB\n")
        result = self.run_script("--no-barcodes", stdout=subprocess.PIPE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("RAM modules: Unavailable (no DMI memory devices reported)", result.stdout)
        self.mock_command("dmidecode", "exit 1\n")
        result = self.run_script("--no-barcodes", stdout=subprocess.PIPE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("RAM: 8 GB", result.stdout)
        self.assertIn("RAM modules: Unavailable (DMI access requires root or is unsupported)", result.stdout)

    def test_memory_configuration_handles_missing_dmidecode(self):
        binary = self.root / "bin"
        binary.mkdir()
        for name in ("bash", "head", "sed", "awk"):
            (binary / name).symlink_to(shutil.which(name))
        self.env["PATH"] = str(binary)
        result = self.run_script("--no-barcodes", stdout=subprocess.PIPE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("RAM modules: Unavailable (dmidecode not found)", result.stdout)

    def test_battery_model_part_number_and_multiple_batteries(self):
        self.mock_memory("")
        fixtures = {
            "BAT0": {"model_name": "L20M4PC1", "manufacturer": "SMP",
                     "part_number": "5B11B48811", "present": "1",
                     "energy_full_design": "60000000", "energy_full": "54000000"},
            "BAT1": {"model_name": "Unknown", "manufacturer": "Not Specified",
                     "charge_full_design": "4000000", "charge_full": "2000000"},
            "BAT2": {"present": "0", "model_name": "Disconnected"},
        }
        for name, fields in fixtures.items():
            directory = self.root / "sys/class/power_supply" / name
            directory.mkdir(parents=True)
            for field, value in fields.items():
                (directory / field).write_text(value + "\n")
        result = self.run_script("--no-barcodes", stdout=subprocess.PIPE)
        self.assertEqual(result.returncode, 0, result.stderr)
        for field in ("Battery BAT0 model: L20M4PC1", "Battery BAT0 manufacturer: SMP",
                      "Battery BAT0 part number: 5B11B48811", "Battery BAT0 health: 90%",
                      "Battery BAT1 model: Unavailable", "Battery BAT1 health: 50%"):
            self.assertIn(field, result.stdout)
        self.assertNotIn("Battery BAT1 manufacturer:", result.stdout)
        self.assertNotIn("BAT2", result.stdout)

    def test_narrow_console_does_not_wrap_barcode(self):
        self.field("product_serial", "ABC1234")
        master, slave = pty.openpty()
        try:
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 40, 0, 0))
            result = self.run_script("--barcodes-only", "--format", "barcode", stdout=slave)
            output = os.read(master, 4096).decode()
        finally:
            os.close(slave)
            os.close(master)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Barcode needs", output)
        self.assertIn("terminal has 40", output)
        self.assertNotIn("\x1b", output)

    def test_choose_barcode_on_fhd_console_preserves_width_guard(self):
        self.field("product_serial", "ABCDEFG")  # Code 128 needs 132 modules.
        result = self.run_console("--barcodes-only", answers="2\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("120 columns x 33 rows", result.stdout)
        self.assertIn("1) QR code", result.stdout)
        self.assertIn("2) Barcode only", result.stdout)
        self.assertIn("Barcode needs 132 columns (terminal has 120)", result.stdout)
        self.assertNotIn("\x1b", result.stdout)

    def test_explicit_format_skips_interactive_choice(self):
        self.field("product_serial", "AB")
        result = self.run_console("--barcodes-only", "--format", "barcode")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("Select 1 or 2", result.stdout)
        self.assertIn("\x1b[40m", result.stdout)

    def test_choice_handles_missing_qr_and_invalid_answers(self):
        self.field("product_serial", "AB")
        binary = self.root / "bin"
        binary.mkdir()
        for name in ("bash", "head", "sed", "stty"):
            (binary / name).symlink_to(shutil.which(name))
        self.env["PATH"] = str(binary)
        result = self.run_console("--barcodes-only", answers="invalid\n1\n\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Enter 1 for QR or 2 for barcode only", result.stdout)
        self.assertIn("QR output needs qrencode", result.stdout)
        self.assertIn("Select 1 or 2 [2]", result.stdout)
        self.assertIn("\x1b[40m", result.stdout)

    @unittest.skipUnless(ZBAR and QRENCODE, "QR checks need libzbar and qrencode")
    def test_choose_qr_decodes_to_full_spreadsheet_row(self):
        self.mock_memory("")
        self.field("product_serial", "ABCDEFG")
        for answer in ("1\n", "\n"):
            with self.subTest(answer=answer):
                result = self.run_console("--barcodes-only", answers=answer, rows=135, columns=240)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("Select 1 or 2 [1]", result.stdout)
                self.assertNotIn("Barcode needs", result.stdout)
                self.assertNotIn("QR needs", result.stdout)
                self.assertEqual(decode_ansi(result.stdout), self.exported_row())

    @unittest.skipUnless(ZBAR and QRENCODE, "QR checks need libzbar and qrencode")
    def test_qr_choice_contains_serial_and_asset_tag_in_one_row(self):
        self.mock_memory("")
        self.field("product_serial", "ABCDEFG")
        self.field("chassis_asset_tag", "ASSET0042")
        result = self.run_console("--barcodes-only", answers="1\n", rows=135, columns=240)
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = decode_ansi(result.stdout)
        self.assertEqual(payload, self.exported_row())
        cells = next(csv.reader([payload], delimiter="\t"))
        self.assertEqual(cells[1:3], ["ABCDEFG", "ASSET0042"])
        self.assertNotIn("Scan serial, then press Enter", result.stdout)

    @unittest.skipUnless(ZBAR, "libzbar is not installed")
    def test_displayed_barcode_decodes_to_serial(self):
        self.field("product_serial", "ABC1234")
        result = self.run_script("--barcodes-only", "--format", "barcode", stdout=subprocess.PIPE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.isascii())
        self.assertEqual(decode_ansi(result.stdout), "ABC1234")

    @unittest.skipUnless(ZBAR, "libzbar is not installed")
    def test_compact_barcode_remains_available(self):
        self.field("product_serial", "ABC1234")
        result = self.run_script("--barcodes-only", "--format", "barcode", "--compact", stdout=subprocess.PIPE)
        rows = re.findall(r"\x1b\[0;30;47m([^\n]*)\x1b\[0m", result.stdout)
        self.assertEqual(len(rows), 6)
        glyphs = {" ": "00", "█": "11", "▌": "10", "▐": "01"}
        for row in rows:
            self.assertEqual(decode("".join(glyphs[cell] for cell in row)), "ABC1234")

    @unittest.skipUnless(ZBAR and QRENCODE, "QR checks need libzbar and qrencode")
    def test_qr_and_auto_decode_without_unicode_glyphs(self):
        self.mock_memory("")
        for value in ("ABC1234", "asset  0042", "-leading-option"):
            self.field("product_serial", value)
            for options in (("--format", "qr"), ()):
                with self.subTest(value=value, options=options):
                    result = self.run_script("--barcodes-only", *options, stdout=subprocess.PIPE)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    image = "\n".join(line for line in result.stdout.splitlines() if line.startswith("\x1b["))
                    self.assertTrue(image.isascii())
                    self.assertEqual(decode_ansi(image), self.exported_row())

    @unittest.skipUnless(QRENCODE, "qrencode is not installed")
    def test_qr_dimensions_guard_on_live_console(self):
        self.mock_memory("")
        self.field("product_serial", "ABC1234")
        for rows, columns, fits in ((135, 240, True), (33, 120, False), (24, 104, False)):
            with self.subTest(rows=rows, columns=columns):
                result = self.run_console("--barcodes-only", "--format", "qr", rows=rows, columns=columns)
                output = result.stdout
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual("\x1b[47m" in output, fits)
                self.assertEqual("QR needs" in output, not fits)

    def test_qr_failure_does_not_exit_successfully(self):
        self.mock_memory("")
        self.field("product_serial", "ABC1234")
        self.mock_command("qrencode", "exit 1\n")
        result = self.run_script("--barcodes-only", "--format", "qr", stdout=subprocess.PIPE)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("QR generation failed", result.stderr)

    def test_explicit_qr_reports_missing_package(self):
        binary = self.root / "bin"
        binary.mkdir()
        (binary / "bash").symlink_to(shutil.which("bash"))
        self.env["PATH"] = str(binary)
        result = self.run_script("--barcodes-only", "--format", "qr", stdout=subprocess.PIPE)
        self.assertEqual(result.returncode, 1)
        self.assertIn("QR output needs qrencode", result.stderr)

    def test_auto_falls_back_to_glyph_free_barcode(self):
        self.field("product_serial", "ABC1234")
        binary = self.root / "bin"
        binary.mkdir()
        for name in ("bash", "head", "sed"):
            (binary / name).symlink_to(shutil.which(name))
        self.env["PATH"] = str(binary)
        result = self.run_script("--barcodes-only", stdout=subprocess.PIPE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.isascii())
        self.assertIn("\x1b[40m", result.stdout)

    def test_non_ascii_identifier_remains_text_only(self):
        self.field("product_serial", "café-42")
        result = self.run_script("--barcodes-only", "--format", "barcode", stdout=subprocess.PIPE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Serial: café-42", result.stdout)
        self.assertIn("printable ASCII", result.stdout)
        self.assertNotIn("\x1b", result.stdout)

    def test_cli(self):
        result = self.run_script("--help", stdout=subprocess.PIPE)
        self.assertEqual(result.returncode, 0)
        self.assertIn("Usage:", result.stdout)
        for args in (("--unknown",), ("--barcodes-only", "extra"),
                 ("--format",), ("--format", "invalid"),
                 ("--font",), ("--font", "invalid")):
            result = self.run_script(*args, stdout=subprocess.PIPE)
            self.assertEqual(result.returncode, 2)


if __name__ == "__main__":
    unittest.main()