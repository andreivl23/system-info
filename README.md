# System information with barcodes

Standalone Bash script based on `../andraser/custom-scripts/system-info.sh`.
Shows the model, CPU, RAM capacity and module configuration, battery model and
health, NVIDIA GPU, storage and SMART summary,
plus a **QR containing the full report as a spreadsheet row**, or separate
**Code 128 barcodes** for the system serial and firmware asset tag.

Run `sudo bash system-info.sh` from this directory on the Linux machine being
inventoried. Scan the QR, copy its decoded text, and paste it into the first cell
of a spreadsheet row. Tabs separate the fields into columns. Linear barcodes
contain only their individual identifiers, without the display label.

- `sudo bash system-info.sh --barcodes-only` displays only the scannable output.
- `sudo bash system-info.sh --barcodes-only --format qr` displays one full-report QR.
- `sudo bash system-info.sh --barcodes-only --format barcode` selects Code 128
	for scanners that only support linear barcodes.
- Add `--compact` with `--format barcode` to use the original half-block
	rendering on desktop terminals whose fonts support it.
- `sudo bash system-info.sh --no-barcodes` produces a plain text hardware report.
- `sudo bash system-info.sh --font keep` preserves the current console font.
- `sudo bash system-info.sh --no-pager` prints directly without opening the viewer.
- `sudo bash system-info.sh --tsv` exports headers and a full data row without UI.
- `sudo bash system-info.sh --csv --id "Unit 42" --notes "Battery worn"`
	exports CSV with optional identification and notes.
- `sudo bash system-info.sh --prompt-export` asks for optional ID/name and notes
	before showing the report. Press Enter to leave them blank or keep supplied values.
- `bash system-info.sh --tsv-header` prints only the column headers, without reading hardware.
- `bash system-info.sh --help` shows the available options.

By default, interactive runs first show the system report at the **existing
font size**. Use Up/Down to scroll, Page Up/Page Down for a page, and `g`/`G` to
jump to the beginning/end. Press **q** to finish reading, then choose:

1. **QR code**: the full report as one spreadsheet row.
2. **Barcode only**: separate serial and asset-tag barcodes.
3. **Close**: return without displaying a code (the default).

The font is reduced only after selecting a code, and returns to its original
size when that display closes. Press **q** to close the code viewer.
`--barcodes-only` skips the initial report and goes directly to code display.
An explicit `--format qr`, `--format barcode`, or `--format auto` displays the
chosen code after the report without asking; `auto` prefers QR when installed.
`--no-barcodes` shows only the report and never changes the font.
With redirected input or output, the default is a plain report without codes;
an explicit `--format` or `--barcodes-only` requests scannable output.

QR and barcode colors are preserved in the viewer. This keeps the script
open when launched from andRaser's custom-scripts menu; its result acknowledgement
may appear after you close the viewer. QR mode uses one code for the whole
system, including both identifiers, so no intermediate scan prompt is needed.

The script runs from any directory and can be copied by itself onto a live USB.
Replace the copy in the USB's custom-scripts directory with this updated file.
It reads hardware information; it does not change firmware, disks, or asset tags.
The local console font change is temporary and does not edit console setup files.

## Requirements

Bash 4+, common Linux tools (`awk`, `sed`, `head`, `find`, `sort`, `lsblk`), and
a console or terminal with ANSI background colors. The default rendering uses
only colored spaces, so missing Unicode glyphs cannot turn bars into diamonds.
Code 128 generation is built in and works offline without Python or a barcode
package. QR output needs `qrencode`, now included in andRaser's live-image
package list. Existing images need that package installed or an image rebuilt
from the updated package list. `stty` detects the output terminal dimensions,
with `tput` as a fallback. The optional `--compact` mode requires UTF-8 and a
font with the `█`, `▌`, and `▐` glyphs; use it only on a compatible terminal.
`less` provides the interactive viewer and is already included in andRaser.
If it is missing, the report is printed and waits for Enter before closing.
Redirected output bypasses the viewer and all font changes.

Optional tools: `dmidecode` for installed RAM capacity, type and module layout,
`pciutils` (`lspci`) for the NVIDIA GPU, and `smartmontools` (`smartctl`) plus `jq` for
drive health and lifetime writes. Missing optional tools produce fallback
values. Root access is usually needed for the serial number and SMART data.

## Memory and batteries

The report lists the number of installed RAM modules and empty slots from
`dmidecode -t 17`, followed by each occupied slot, its capacity, memory type and
form factor. It includes soldered memory devices when firmware describes them.
Unknown sizes remain marked unknown, and failed DMI reads show `Unavailable`.
`/proc/meminfo` can supply the total RAM fallback but cannot identify individual
modules. andRaser includes `dmidecode` in the live-image package list.

For each present battery, the report reads `model_name` and `manufacturer` from
`/sys/class/power_supply/BAT*` alongside the existing capacity health. The model
often identifies the battery pack or its part number. A separate `part_number`
is also shown when the battery driver exposes it; firmware may omit the OEM
replacement part number. Missing models show `Unavailable`.

## Copying a QR into Sheets or Excel

The QR contains **one tab-separated data row (TSV), without a header or trailing
newline**. TSV pastes into spreadsheet columns directly; comma-separated CSV
often pastes into a single cell instead. Each scan can populate the next row.

Create the headers once using `bash system-info.sh --tsv-header`, then paste
them into the first row of the sheet. Before pasting data, format the destination
columns as **Plain text** in Google Sheets or **Text** in Excel to preserve
leading zeros in serial numbers and asset tags and prevent automatic conversions.
Use a scanner or app that preserves tabs when copying decoded text. For a TSV
file, choose Tab as the delimiter when importing it.

The fixed column order is:

| Column | Contents |
| --- | --- |
| Model | System vendor, model and version |
| Serial | System serial |
| Asset tag | Firmware asset tag |
| CPU | CPU model |
| RAM | Total capacity and memory type |
| RAM modules | Installed/empty counts and each module's slot, size, type and form factor |
| Battery model | Battery model for each present battery |
| Battery manufacturer | Manufacturer for each present battery, when available |
| Battery part number | Separate part number when the driver exposes it |
| Battery health | Capacity health percentage for each present battery |
| dGPU | NVIDIA GPU model or `none` |
| Storage | All reported drives, capacities, types, SMART health and lifetime writes |
| Screen resolution | Display pixel dimensions, with output names and fallback source labels |
| Wi-Fi module | Wireless interface, PCI/USB model or PCI ID, and driver when available |
| ID/name | Optional user-supplied identifier, separate from the firmware asset tag |
| Notes | Optional user-supplied notes |

Screen resolution uses active X11 outputs when `xrandr` is available, then Linux
framebuffer dimensions for the live console. If neither is available, it shows
the first advertised DRM mode for connected displays, labeled `preferred mode`
because it may differ from the active resolution. Missing display information
shows `Unavailable`. Framebuffer dimensions can describe a virtual surface
rather than the panel's native resolution. This field is appended as column 13
in TSV exports and the spreadsheet QR; update existing sheet headers accordingly.

Wi-Fi information comes from wireless interfaces in `/sys/class/net`. PCI models
use `lspci` when available, falling back to the PCI ID; USB models use sysfs
manufacturer/product information. Drivers are included when exposed. Multiple
adapters share one cell separated by semicolons. If no wireless interfaces are
detected (including when a driver is missing), the value is marked `Unavailable`.

The export now has **16 columns**. Wi-Fi module, ID/name and Notes are appended
as columns 14–16, preserving the positions of the existing fields. Regenerate
spreadsheet headers with `--tsv-header`.

Use `--id TEXT` (or `--name TEXT`) and `--notes TEXT` to provide optional metadata.
Both default to empty cells and appear in CSV, TSV, the full-report QR, and the
visible report when provided. `--prompt-export` enables interactive input;
prompts go to stderr so redirected exports stay valid. Without that option,
exports do not ask for input. Tabs and line breaks are normalized to keep one
record per system. Values containing quotes or CSV commas are quoted correctly.
`--csv` exports the same headers and data as `--tsv`, using commas instead of tabs.
Import CSV as a file, or use TSV/QR when pasting directly into spreadsheet cells.

Multiple modules, batteries and drives stay within their respective cells,
separated by semicolons. Embedded tabs and line breaks are normalized so they
cannot create extra columns or rows. Quotes use standard TSV quoting. Missing
values remain `Unavailable`. The visible report and the QR use the same collected
data; storage health is collected once per run.

`--tsv` prints the same row with its header for saving or copying without a QR.
Linear barcode mode remains suitable for scanners that support only Code 128.

## Console sizing

When displaying a code on an interactive local Linux console, the default
`--font auto` temporarily loads an 8x16 font using `setfont`. The initial system
report always uses the current font. It also recognizes the console attached to
andRaser's tmux session. At FHD this provides approximately 240 columns and
67 rows, making codes smaller and allowing wider linear barcodes to fit. If a
full-report QR needs more rows, the script switches to an 8x8 font when available,
providing approximately 240 columns and 135 rows at FHD. It renders one colored
cell per QR module with that font to keep the modules square, using no Unicode
block characters. The script saves the original font and Unicode map before loading the small font
and restores them when you close the report or the script exits after a caught
signal or error.
Temporary report files are removed on exit. If font restoration fails, its saved
copy is retained and the path is printed so it can be recovered.

Use `--font keep` to disable font changes. `--font small` explicitly requests the
same automatic small-font behavior. Desktop terminals, SSH sessions, and
redirected output keep their current fonts; change a desktop terminal's font
in that application.
If `setfont`, console permissions, or a small font are unavailable, the report
continues at the current font size. `SYSTEM_INFO_CONSOLE_FONT` can specify an
alternative readable console font file. An explicit custom font is preserved;
`SYSTEM_INFO_DENSE_QR_FONT` can also specify an 8x8 font for dense QR rendering.
Font changes apply to the local virtual console while the report is open,
including other tmux windows on that console.

Codes use black on white with quiet zones. Full-report QRs are larger than
single-identifier QRs; size depends on the amount of hardware data. The complete
row is always encoded without dropping fields. Code 128 digit runs are
compressed, but the glyph-free renderer uses one column per module and can
need a much wider terminal. If a code will not fit,
the script shows the needed dimensions instead of displaying a clipped code.
Use `--tsv` to obtain the complete data if the code cannot fit your display.
With `--font keep`, andRaser's FHD 16x32 font provides 120 columns and 33 rows.
A 132-column linear barcode cannot fit at that font size while preserving all bars and quiet
zones. Select QR in the menu for a code that fits, or use a smaller console font
if your scanner requires a linear barcode. The script measures the actual
terminal rather than assuming its width from the display resolution.
Display size and scanner capabilities affect scanning; verify with your scanner.
Use `--no-barcodes` when saving reports to a text file.

## Identifier sources

Serial: `/sys/class/dmi/id/product_serial`, then `chassis_serial`, then
`board_serial`. Asset tag: `chassis_asset_tag`, then `board_asset_tag`.
Unreadable files and common firmware placeholders are skipped. Missing values
show `Unavailable` and do not generate a barcode. Firmware must already contain
the asset tag; the script cannot read an unrecorded physical asset sticker.
Linear barcodes support printable ASCII identifiers, including lowercase and
punctuation. Other characters remain visible as text, with a message explaining
that a linear barcode could not be generated. Spreadsheet exports retain text
values rather than restricting all report fields to identifier characters.

`SYSTEM_INFO_SYS_ROOT` and `SYSTEM_INFO_PROC_ROOT` override `/sys` and `/proc`
for fixtures. The original `ANDRASER_INFO_*` overrides remain supported.

## Verification

Run `bash -n system-info.sh`, `shellcheck system-info.sh`, and
`python3 -B -m unittest discover -s tests -v`.
Tests use temporary hardware fixtures and known Code 128 vectors. When the
system has `libzbar` installed, they also decode the generated barcodes with
that independent decoder; otherwise those decoder checks are skipped. QR
checks also require `qrencode`.