#!/usr/bin/env bash
set -Eeuo pipefail

SYS_ROOT="${SYSTEM_INFO_SYS_ROOT:-${ANDRASER_INFO_SYS_ROOT:-/sys}}"
PROC_ROOT="${SYSTEM_INFO_PROC_ROOT:-${ANDRASER_INFO_PROC_ROOT:-/proc}}"

trim_field() {
  sed 's/^[[:space:]]*//; s/[[:space:]]*$//'
}

read_field() {
  local file="$1" value
  [[ -r "$file" ]] || return 1
  value="$(head -n1 "$file" 2>/dev/null | trim_field)"
  case "${value,,}" in
    "" | "none" | "not applicable" | "system serial number" | "to be filled by o.e.m." | "default string" | "unknown" | "not specified" | "no asset information" | "no asset tag")
      return 1
      ;;
  esac
  printf '%s\n' "$value"
}

normalize_power_of_two_gb() {
  awk -v gib="$1" 'BEGIN {
    if (gib <= 0) exit 1
    lower = 1
    while (lower * 2 < gib) lower *= 2
    upper = lower * 2
    value = (gib - lower < upper - gib) ? lower : upper
    printf "%.0f GB\n", value
  }'
}

format_advertised_capacity() {
  awk -v bytes="$1" 'BEGIN {
    if (bytes < 1000000000000) {
      printf "%.0f GB", bytes / 1000000000
    } else {
      value = sprintf("%.2f", bytes / 1000000000000)
      sub(/[.]?0+$/, "", value)
      printf "%s TB", value
    }
  }'
}

format_lifetime_bytes() {
  awk -v bytes="$1" 'BEGIN {
    if (bytes < 1000000000000) {
      printf "%.3f GB", bytes / 1000000000
    } else {
      printf "%.3f TB", bytes / 1000000000000
    }
  }'
}

smart_attribute_json() {
  local json="$1" pattern="$2"
  jq -c --arg pattern "$pattern" '
    first(
      .ata_smart_attributes.table[]?
      | select(.name | test($pattern; "i"))
    ) // empty
  ' <<<"$json"
}

smart_total_lbas_use_sectors() {
  local json="$1"

  jq -e '
    (.model_name // "")
    | test("^(Samsung SSD 750 EVO (120|250|500)GB|Samsung SSD 840 (PRO )?Series|Samsung SSD 845DC (PRO|EVO) .*)$"; "i")
  ' >/dev/null <<<"$json"
}

smart_lifetime_writes() {
  local json="$1" attr value block_size bytes

  value="$(jq -r '
    .nvme_smart_health_information_log.data_units_written
    | if type == "number" then . elif type == "object" then (.value // empty) else empty end
  ' <<<"$json")"
  if [[ -n "$value" && "$value" != "null" ]]; then
    bytes="$(awk -v units="$value" 'BEGIN { printf "%.0f", units * 512000 }')"
    format_lifetime_bytes "$bytes"
    printf '\n'
    return
  fi

  value="$(jq -r '
    first(
      .ata_device_statistics.pages[]?.table[]?
      | select(.name == "Logical Sectors Written")
      | select(.flags.valid? != false)
      | .value
      | select(type == "number")
    ) // empty
  ' <<<"$json")"
  if [[ -n "$value" ]]; then
    block_size="$(jq -r '.logical_block_size // 512' <<<"$json")"
    bytes="$(awk -v sectors="$value" -v size="$block_size" 'BEGIN { printf "%.0f", sectors * size }')"
    format_lifetime_bytes "$bytes"
    printf '\n'
    return
  fi

  attr="$(smart_attribute_json "$json" '^(Lifetime_Writes_GiB|Host_Writes_GiB)$')"
  if [[ -n "$attr" ]]; then
    value="$(jq -r '.raw.value // empty' <<<"$attr")"
    if [[ -n "$value" ]]; then
      bytes="$(awk -v gib="$value" 'BEGIN { printf "%.0f", gib * 1073741824 }')"
      format_lifetime_bytes "$bytes"
      printf '\n'
      return
    fi
  fi

  attr="$(smart_attribute_json "$json" '^Host_Writes_32MiB$')"
  if [[ -n "$attr" ]]; then
    value="$(jq -r '.raw.value // empty' <<<"$attr")"
    if [[ -n "$value" ]]; then
      bytes="$(awk -v units="$value" 'BEGIN { printf "%.0f", units * 33554432 }')"
      format_lifetime_bytes "$bytes"
      printf '\n'
      return
    fi
  fi

  attr="$(smart_attribute_json "$json" '^Total_Writes_GB$')"
  if [[ -n "$attr" ]]; then
    value="$(jq -r '.raw.value // empty' <<<"$attr")"
    if [[ -n "$value" ]]; then
      bytes="$(awk -v gb="$value" 'BEGIN { printf "%.0f", gb * 1000000000 }')"
      format_lifetime_bytes "$bytes"
      printf '\n'
      return
    fi
  fi

  attr="$(smart_attribute_json "$json" '^Total_LBAs_Written$')"
  if [[ -n "$attr" ]] && smart_total_lbas_use_sectors "$json"; then
    value="$(jq -r '.raw.value // empty' <<<"$attr")"
    block_size="$(jq -r '.logical_block_size // 512' <<<"$json")"
    if [[ -n "$value" ]]; then
      bytes="$(awk -v lbas="$value" -v size="$block_size" 'BEGIN { printf "%.0f", lbas * size }')"
      format_lifetime_bytes "$bytes"
      printf '\n'
      return
    fi
  fi

  printf 'Unavailable\n'
}

smart_data_available() {
  local json="$1"

  jq -e '
    if .smart_support.available == false then
      false
    else
      ((.smart_status.passed | type) == "boolean")
      or ((.smart_support.available | type) == "boolean")
      or ((.ata_smart_attributes | type) == "object")
      or ((.ata_device_statistics | type) == "object")
      or ((.ata_smart_self_test_log | type) == "object")
      or ((.nvme_smart_health_information_log | type) == "object")
      or ((.nvme_self_test_log | type) == "object")
    end
  ' >/dev/null <<<"$json"
}

print_smart_summary() {
  local dev="$1" json overall

  if ! command -v smartctl >/dev/null 2>&1; then
    printf '  SMART report: Unavailable (smartctl not found)\n'
    return
  fi
  if ! command -v jq >/dev/null 2>&1; then
    printf '  SMART report: Unavailable (jq not found)\n'
    return
  fi

  json="$(smartctl -j -x "$dev" 2>/dev/null)" || true
  if ! jq -e . >/dev/null 2>&1 <<<"$json"; then
    printf '  SMART report: Unavailable (smartctl could not read valid SMART data)\n'
    return
  fi
  if ! smart_data_available "$json"; then
    printf '  SMART report: Unavailable for this drive\n'
    return
  fi

  overall="$(jq -r '
    if .smart_status.passed == true then "PASSED"
    elif .smart_status.passed == false then "FAILED"
    else "Unavailable"
    end
  ' <<<"$json")"
  printf '  SMART overall-health: %s\n' "$overall"
  printf '  Lifetime writes: %s\n' "$(smart_lifetime_writes "$json")"
  return 0
}

system_model() {
  local vendor product version output=()
  vendor="$(read_field "$SYS_ROOT/class/dmi/id/sys_vendor" || true)"
  product="$(read_field "$SYS_ROOT/class/dmi/id/product_name" || true)"
  version="$(read_field "$SYS_ROOT/class/dmi/id/product_version" || true)"

  [[ -n "$vendor" ]] && output+=("$vendor")
  [[ -n "$product" ]] && output+=("$product")
  [[ -n "$version" && "$version" != "$product" ]] && output+=("$version")
  ((${#output[@]} > 0)) || {
    printf 'Unavailable\n'
    return
  }
  printf '%s\n' "${output[*]}"
}

system_serial() {
  read_field "$SYS_ROOT/class/dmi/id/product_serial" ||
    read_field "$SYS_ROOT/class/dmi/id/chassis_serial" ||
    read_field "$SYS_ROOT/class/dmi/id/board_serial" ||
    printf 'Unavailable\n'
}

cpu_model() {
  local cpuinfo="$PROC_ROOT/cpuinfo"
  [[ -r "$cpuinfo" ]] || {
    printf 'Unavailable\n'
    return
  }
  awk -F: '
    /^[[:space:]]*(model name|Hardware)[[:space:]]*:/ {
      gsub(/^[[:space:]]+|[[:space:]]+$/, "", $2)
      print $2
      exit
    }
  ' "$cpuinfo"
}

ram_total() {
  local installed_gib mem_kib meminfo="$PROC_ROOT/meminfo"

  if command -v dmidecode >/dev/null 2>&1; then
    installed_gib="$(
      dmidecode -t memory 2>/dev/null |
        awk '
          $1 == "Size:" && $2 ~ /^[0-9]+([.][0-9]+)?$/ {
            if ($3 == "MB") total += $2 / 1024
            else if ($3 == "GB") total += $2
            else if ($3 == "TB") total += $2 * 1024
          }
          END { if (total > 0) printf "%.6f\n", total }
        '
    )"
    if [[ -n "$installed_gib" ]]; then
      if awk -v gib="$installed_gib" 'BEGIN { exit(gib == int(gib) ? 0 : 1) }'; then
        awk -v gib="$installed_gib" 'BEGIN { printf "%.0f GB\n", gib }'
      else
        normalize_power_of_two_gb "$installed_gib"
      fi
      return
    fi
  fi

  [[ -r "$meminfo" ]] || {
    printf 'Unavailable\n'
    return
  }
  mem_kib="$(awk '/^MemTotal:/ && $2 ~ /^[0-9]+$/ { print $2; exit }' "$meminfo")"
  if [[ -n "$mem_kib" ]]; then
    normalize_power_of_two_gb "$(awk -v kib="$mem_kib" 'BEGIN { print kib / 1048576 }')"
  else
    printf 'Unavailable\n'
  fi
}

ram_type() {
  local edac_dir="$SYS_ROOT/devices/system/edac" sysfs_type=""
  if [[ -d "$edac_dir" ]]; then
    sysfs_type="$(
      find "$edac_dir" -type f \
        \( -name dimm_mem_type -o -name mem_type \) -readable 2>/dev/null |
        while IFS= read -r file; do
          read_field "$file" || true
        done |
        sort -u |
        awk 'NF { out = out ? out ", " $0 : $0 } END { print out }'
    )"
  fi
  if [[ -n "$sysfs_type" ]]; then
    printf '%s\n' "$sysfs_type"
    return
  fi

  if ! command -v dmidecode >/dev/null 2>&1; then
    printf 'Unavailable (dmidecode not found)\n'
    return
  fi
  dmidecode -t memory 2>/dev/null |
    awk -F: '
      /^[[:space:]]*Type:/ {
        value=$2
        gsub(/^[[:space:]]+|[[:space:]]+$/, "", value)
        if (value != "" && value != "Unknown" && value != "Other" && value != "No Module Installed") {
          seen[value]=1
        }
      }
      END {
        for (value in seen) {
          if (out != "") out=out ", "
          out=out value
        }
        print out == "" ? "Unavailable" : out
      }
    '
}

ram_configuration() {
  local data
  if ! command -v dmidecode >/dev/null 2>&1; then
    printf 'RAM modules: Unavailable (dmidecode not found)\n'
    return
  fi
  if ! data="$(dmidecode -t 17 2>/dev/null)"; then
    printf 'RAM modules: Unavailable (DMI access requires root or is unsupported)\n'
    return
  fi
  awk '
    function flush(    description) {
      if (!device) return
      slots++
      if (size == "No Module Installed" || size == "0 MB" || size == "0 GB") {
        empty++
        return
      }
      if (size == "") {
        unknown++
        return
      }
      installed++
      if (size == "Unknown") size = "size unknown"
      if (locator == "" || locator == "Unknown" || locator == "Not Specified") {
        locator = "Module " installed
      }
      description = "  " locator ": " size
      if (type != "" && type != "Unknown" && type != "Other") description = description " " type
      if (form != "" && form != "Unknown" && form != "Other") description = description " (" form ")"
      lines = lines description "\n"
    }
    /^Memory Device[[:space:]]*$/ {
      flush()
      device = 1
      size = type = form = locator = ""
      next
    }
    /^[^[:space:]]/ { flush(); device = 0 }
    device && /^[[:space:]]*(Size|Type|Form Factor|Locator):/ {
      key = $0
      sub(/^[[:space:]]*/, "", key)
      sub(/:.*/, "", key)
      value = $0
      sub(/^[^:]*:[[:space:]]*/, "", value)
      sub(/[[:space:]]*$/, "", value)
      if (key == "Size") size = value
      else if (key == "Type") type = value
      else if (key == "Form Factor") form = value
      else if (key == "Locator") locator = value
    }
    END {
      flush()
      if (slots == 0) {
        print "RAM modules: Unavailable (no DMI memory devices reported)"
      } else {
        printf "RAM modules: %d installed, %d empty slots", installed, empty
        if (unknown > 0) printf ", unknown slot status: %d", unknown
        printf "\n%s", lines
      }
    }
  ' <<<"$data"
}

battery_health() {
  local battery design full name health model manufacturer part present found=0
  shopt -s nullglob
  for battery in "$SYS_ROOT"/class/power_supply/BAT*; do
    [[ -d "$battery" ]] || continue
    present="$(read_field "$battery/present" || true)"
    [[ "$present" != 0 ]] || continue
    found=1
    name="$(basename "$battery")"
    model="$(read_field "$battery/model_name" || true)"
    manufacturer="$(read_field "$battery/manufacturer" || true)"
    part="$(read_field "$battery/part_number" || true)"
    printf 'Battery %s model: %s\n' "$name" "${model:-Unavailable}"
    [[ -z "$manufacturer" ]] || printf 'Battery %s manufacturer: %s\n' "$name" "$manufacturer"
    [[ -z "$part" ]] || printf 'Battery %s part number: %s\n' "$name" "$part"
    design="$(read_field "$battery/energy_full_design" || read_field "$battery/charge_full_design" || true)"
    full="$(read_field "$battery/energy_full" || read_field "$battery/charge_full" || true)"
    if [[ "$design" =~ ^[0-9]+$ && "$full" =~ ^[0-9]+$ && "$design" -gt 0 ]]; then
      health="$(awk -v full="$full" -v design="$design" 'BEGIN { printf "%.0f", (full / design) * 100 }')"
      printf 'Battery %s health: %s%%\n' "$name" "$health"
    else
      printf 'Battery %s health: Unavailable\n' "$name"
    fi
  done
  shopt -u nullglob
  ((found == 1)) || printf 'Battery: Unavailable\n'
}

dgpu_model() {
  local gpu
  if ! command -v lspci >/dev/null 2>&1; then
    printf 'none\n'
    return
  fi
  gpu="$(lspci 2>/dev/null |
    awk -F': ' '
      /(VGA compatible controller|3D controller|Display controller)/ && $2 ~ /NVIDIA/ {
        print $2
        exit
      }
    ')"
  [[ -n "$gpu" ]] && printf '%s\n' "$gpu" || printf 'none\n'
}

parse_lsblk_line() {
  local line="$1" key value
  LSBLK_PATH=""
  LSBLK_TYPE=""
  LSBLK_TRAN=""
  LSBLK_SIZE=""
  LSBLK_MODEL=""
  LSBLK_ROTA=""

  while [[ "$line" =~ ([A-Z]+)=\"([^\"]*)\" ]]; do
    key="${BASH_REMATCH[1]}"
    value="${BASH_REMATCH[2]}"
    case "$key" in
      PATH) LSBLK_PATH="$value" ;;
      TYPE) LSBLK_TYPE="$value" ;;
      TRAN) LSBLK_TRAN="$value" ;;
      SIZE) LSBLK_SIZE="$value" ;;
      MODEL) LSBLK_MODEL="$value" ;;
      ROTA) LSBLK_ROTA="$value" ;;
    esac
    line="${line#*"${BASH_REMATCH[0]}"}"
  done
}

storage_report() {
  local line label size model
  if ! command -v lsblk >/dev/null 2>&1; then
    printf 'Storage: Unavailable (lsblk not found)\n'
    return
  fi

  while IFS= read -r line; do
    parse_lsblk_line "$line"
    [[ "$LSBLK_TYPE" == "disk" ]] || continue
    [[ "$LSBLK_TRAN" != "usb" ]] || continue
    if [[ "$LSBLK_ROTA" == "0" || "$LSBLK_TRAN" == "nvme" ]]; then
      label="SSD"
    else
      label="HDD"
    fi
    size="Unavailable"
    [[ "$LSBLK_SIZE" =~ ^[0-9]+$ ]] && size="$(format_advertised_capacity "$LSBLK_SIZE")"
    model="${LSBLK_MODEL:-model unavailable}"
    printf '%s | %s %s\n' "$model" "$size" "$label"
    print_smart_summary "$LSBLK_PATH"
  done < <(lsblk -bdnP -e 1,7,11 -o PATH,TYPE,TRAN,SIZE,MODEL,ROTA 2>/dev/null)
  return 0
}


system_asset_tag() {
  read_field "$SYS_ROOT/class/dmi/id/chassis_asset_tag" ||
    read_field "$SYS_ROOT/class/dmi/id/board_asset_tag" ||
    printf 'Unavailable\n'
}

# Code 128 module widths, indexed by symbol value (ISO/IEC 15417).
# Sets B and C preserve printable ASCII and compact runs of digits.
code128_modules() {
  local LC_ALL=C value="$1" remaining run pair ordinal symbol checksum index=1
  local subset=B pattern bit width i j
  local -a symbols=() patterns=(
    212222 222122 222221 121223 121322 131222 122213 122312 132212 221213
    221312 231212 112232 122132 122231 113222 123122 123221 223211 221132
    221231 213212 223112 312131 311222 321122 321221 312212 322112 322211
    212123 212321 232121 111323 131123 131321 112313 132113 132311 211313
    231113 231311 112133 112331 132131 113123 113321 133121 313121 211331
    231131 213113 213311 213131 311123 311321 331121 312113 312311 332111
    314111 221411 431111 111224 111422 121124 121421 141122 141221 112214
    112412 122114 122411 142112 142211 241211 221114 413111 241112 134111
    111242 121142 121241 114212 124112 124211 411212 421112 421211 212141
    214121 412121 111143 111341 131141 114113 114311 411113 411311 113141
    114131 311141 411131 211412 211214 211232 2331112
  )

  if [[ -z "$value" || "$value" == *[![:print:]]* ]]; then
    printf 'Code 128 requires a nonempty printable ASCII identifier.\n' >&2
    return 1
  fi

  remaining="$value"
  # Starting directly in set C saves one symbol for a leading even digit run.
  if [[ "$remaining" =~ ^([0-9]+) ]]; then
    run="${BASH_REMATCH[1]}"
    if ((${#run} >= 2 && ${#run} % 2 == 0)); then
      subset=C
    fi
  fi
  if [[ "$subset" == C ]]; then
    symbols=(105)
  else
    symbols=(104)
  fi

  while [[ -n "$remaining" ]]; do
    if [[ "$subset" == C ]]; then
      if [[ "$remaining" =~ ^[0-9]{2} ]]; then
        pair="${remaining:0:2}"
        symbols+=("$((10#$pair))")
        remaining="${remaining:2}"
      else
        symbols+=(100)
        subset=B
      fi
    else
      run=""
      if [[ "$remaining" =~ ^([0-9]{4,}) ]]; then
        run="${BASH_REMATCH[1]}"
      fi
      if [[ -n "$run" ]] && ((${#run} % 2 == 0)); then
        symbols+=(99)
        subset=C
      else
        printf -v ordinal '%d' "'${remaining:0:1}"
        symbols+=("$((ordinal - 32))")
        remaining="${remaining:1}"
      fi
    fi
  done

  checksum="${symbols[0]}"
  for symbol in "${symbols[@]:1}"; do
    checksum=$((checksum + symbol * index))
    index=$((index + 1))
  done
  symbols+=("$((checksum % 103))" 106)

  # Ten white modules on either side form the required quiet zones.
  printf '0000000000'
  for symbol in "${symbols[@]}"; do
    pattern="${patterns[symbol]}"
    bit=1
    for ((i = 0; i < ${#pattern}; i++)); do
      width="${pattern:i:1}"
      for ((j = 0; j < width; j++)); do
        printf '%s' "$bit"
      done
      bit=$((1 - bit))
    done
  done
  printf '0000000000\n'
}

screen_resolution() {
  local display_modes="" file value connector status
  # xrandr reports active desktop modes; bound the query if the server is stale.
  if [[ -n "${DISPLAY:-}" ]] && command -v xrandr >/dev/null 2>&1 && command -v timeout >/dev/null 2>&1; then
    display_modes="$(timeout 2s xrandr --current 2>/dev/null | awk '
      $2 == "connected" {
        for (i = 3; i <= NF; i++) {
          if ($i ~ /^[0-9]+x[0-9]+[+-][0-9]+[+-][0-9]+$/) {
            mode = $i
            sub(/[+-].*/, "", mode)
            printf "%s%s: %s", separator, $1, mode
            separator = "; "
            break
          }
        }
      }
    ' || true)"
  fi
  if [[ -n "$display_modes" ]]; then
    printf '%s\n' "$display_modes"
    return
  fi
  # The live USB normally runs directly on a framebuffer console.
  for file in "$SYS_ROOT"/class/graphics/fb*/virtual_size; do
    value="$(read_field "$file" || true)"
    if [[ "$value" =~ ^([1-9][0-9]*),([1-9][0-9]*)$ ]]; then
      connector="${file%/virtual_size}"
      connector="${connector##*/}"
      display_modes+="${display_modes:+; }$connector: ${BASH_REMATCH[1]}x${BASH_REMATCH[2]} (framebuffer)"
    fi
  done
  if [[ -n "$display_modes" ]]; then
    printf '%s\n' "$display_modes"
    return
  fi
  # DRM modes are supported modes, not proof of the active scanout resolution.
  for file in "$SYS_ROOT"/class/drm/card*-*/modes; do
    connector="${file%/modes}"
    status="$(read_field "$connector/status" || true)"
    [[ "$status" == connected ]] || continue
    value="$(read_field "$file" || true)"
    if [[ "$value" =~ ^[1-9][0-9]*x[1-9][0-9]*$ ]]; then
      display_modes+="${display_modes:+; }${connector##*/}: $value (preferred mode)"
    fi
  done
  printf '%s\n' "${display_modes:-Unavailable}"
}

wifi_module() {
  local interface device name slot description driver parent product vendor hardware result=""
  for interface in "$SYS_ROOT"/class/net/*; do
    [[ -d "$interface/wireless" || -e "$interface/phy80211" ]] || continue
    name="${interface##*/}"
    device="$interface/device"
    description=""
    slot=""
    hardware=""
    if [[ -r "$device/uevent" ]]; then
      slot="$(sed -n 's/^PCI_SLOT_NAME=//p' "$device/uevent" | head -n1)"
      hardware="$(sed -n 's/^PCI_ID=//p' "$device/uevent" | head -n1)"
    fi
    if [[ "$slot" =~ ^[[:xdigit:]]{4}:[[:xdigit:]]{2}:[[:xdigit:]]{2}\.[0-7]$ ]] && command -v lspci >/dev/null 2>&1; then
      description="$(lspci -s "$slot" 2>/dev/null | sed -n '1s/^[^ ]* [^:]*: //p' || true)"
    fi
    # USB adapter model information can live on the device or its parent.
    for parent in "$device" "$device/.."; do
      [[ -z "$description" ]] || break
      product="$(read_field "$parent/product" || true)"
      vendor="$(read_field "$parent/manufacturer" || true)"
      if [[ -n "$product" ]]; then
        description="${vendor:+$vendor }$product"
      fi
    done
    driver="$(readlink "$device/driver" 2>/dev/null || true)"
    driver="${driver##*/}"
    description="${description:-${hardware:+PCI $hardware}}"
    description="${description:-Model unavailable}"
    result+="${result:+; }$name: $description${driver:+ (driver: $driver)}"
  done
  printf '%s\n' "${result:-Unavailable (no wireless interfaces detected)}"
}

collect_report() {
  local memory_size memory_type
  REPORT_MODEL="$(system_model)"
  REPORT_CPU="$(cpu_model)"
  memory_size="$(ram_total)"
  memory_type="$(ram_type || true)"
  REPORT_RAM="$memory_size"
  if [[ "$memory_size" != Unavailable && -n "$memory_type" && "$memory_type" != Unavailable* ]]; then
    REPORT_RAM+=" $memory_type"
  fi
  REPORT_MODULES="$(ram_configuration)"
  REPORT_BATTERY="$(battery_health)"
  REPORT_DGPU="$(dgpu_model)"
  REPORT_STORAGE="$(storage_report)"
  REPORT_RESOLUTION="$(screen_resolution)"
  REPORT_WIFI="$(wifi_module)"
}

spreadsheet_header() {
  printf '%s\n' $'Model\tSerial\tAsset tag\tCPU\tRAM\tRAM modules\tBattery model\tBattery manufacturer\tBattery part number\tBattery health\tdGPU\tStorage\tScreen resolution\tWi-Fi module\tID/name\tNotes'
}

flatten_report() {
  awk 'NF { sub(/^[[:space:]]+/, ""); printf "%s%s", separator, $0; separator="; " } END { print "" }'
}

battery_column() {
  local field="$1"
  awk -v field="$field" '
    $0 ~ "^Battery [^ ]+ " field ": " {
      name = $2
      sub("^Battery [^ ]+ " field ": ", "")
      output = output (output == "" ? "" : "; ") name ": " $0
    }
    END { print output == "" ? "Unavailable" : output }
  ' <<<"$REPORT_BATTERY"
}

spreadsheet_row() {
  local serial="$1" asset_tag="$2" delimiter="${3:-$'\t'}" cell separator=""
  local -a cells=(
    "$REPORT_MODEL" "$serial" "$asset_tag" "$REPORT_CPU" "$REPORT_RAM"
    "$(flatten_report <<<"${REPORT_MODULES#RAM modules: }")"
    "$(battery_column model)" "$(battery_column manufacturer)"
    "$(battery_column 'part number')" "$(battery_column health)"
    "$REPORT_DGPU" "$(flatten_report <<<"${REPORT_STORAGE:-Unavailable}")"
    "$REPORT_RESOLUTION"
    "$REPORT_WIFI" "${REPORT_ID:-}" "${REPORT_NOTES:-}"
  )
  for cell in "${cells[@]}"; do
    # Keep one row and a fixed column count even with firmware control characters.
    cell="${cell//$'\t'/ }"
    cell="${cell//$'\r'/ }"
    cell="${cell//$'\n'/; }"
    printf '%s' "$separator"
    if [[ "$cell" == *\"* || "$cell" == *"$delimiter"* ]]; then
      cell="${cell//\"/\"\"}"
      printf '"%s"' "$cell"
    else
      printf '%s' "$cell"
    fi
    separator="$delimiter"
  done
  printf '\n'
}

restore_console_font() {
  [[ -n "${INFO_FONT_BACKUP:-}" && -s "$INFO_FONT_BACKUP" ]] || return 0
  if setfont -C "$INFO_FONT_CONSOLE" "$INFO_FONT_BACKUP" >&2; then
    rm -f -- "$INFO_FONT_BACKUP"
    INFO_FONT_BACKUP=""
  else
    printf 'Could not restore the console font. Saved font: %s\n' "$INFO_FONT_BACKUP" >&2
    return 1
  fi
}

cleanup_presentation() {
  local status=$?
  trap - EXIT HUP INT TERM
  if ! restore_console_font; then
    ((status != 0)) || status=1
  fi
  if [[ -n "${INFO_WORK_DIR:-}" ]]; then
    rm -f -- "$INFO_WORK_DIR/report.txt"
    # Retain the saved font if restoration failed.
    rmdir -- "$INFO_WORK_DIR" 2>/dev/null || true
  fi
  if [[ -n "${INFO_DISPLAY_FD:-}" ]]; then
    exec {INFO_DISPLAY_FD}>&-
  fi
  exit "$status"
}

use_small_console_font() {
  local mode="$1" console font="${SYSTEM_INFO_CONSOLE_FONT:-}" candidate backup
  [[ -z "${SSH_TTY:-}${SSH_CONNECTION:-}" ]] || return 0
  console="$(tty 2>/dev/null || true)"
  if [[ ! "$console" =~ ^/dev/tty[0-9]+$ && -n "${TMUX:-}" ]] && command -v tmux >/dev/null 2>&1; then
    console="$(tmux display-message -p '#{client_tty}' 2>/dev/null || true)"
  fi
  if [[ ! "$console" =~ ^/dev/tty[0-9]+$ ]]; then
    [[ "$mode" != small ]] || printf 'Font changes require a local Linux console.\n' >&2
    return 0
  fi
  if ! command -v setfont >/dev/null 2>&1; then
    printf 'setfont is unavailable; keeping the current console font.\n' >&2
    return 0
  fi
  if [[ -z "$font" ]]; then
    for candidate in \
      /usr/share/consolefonts/Lat15-TerminusBold16.psf.gz \
      /usr/share/consolefonts/Uni2-TerminusBold16.psf.gz \
      /usr/share/consolefonts/Lat15-Terminus16.psf.gz \
      /usr/share/consolefonts/Lat15-Fixed16.psf.gz; do
      if [[ -r "$candidate" ]]; then
        font="$candidate"
        break
      fi
    done
  fi
  if [[ -z "$font" || ! -r "$font" ]]; then
    printf 'A small console font is unavailable; keeping the current font.\n' >&2
    return 0
  fi
  backup="$INFO_WORK_DIR/original-font.psf"
  # -O saves both the font and Unicode map without loading a default font.
  if ! setfont -C "$console" -O "$backup" >&2 || [[ ! -s "$backup" ]]; then
    rm -f -- "$backup"
    printf 'Could not save the console font; keeping the current font.\n' >&2
    return 0
  fi
  INFO_FONT_CONSOLE="$console"
  INFO_FONT_BACKUP="$backup"
  if ! setfont -C "$console" "$font" >&2; then
    printf 'Could not apply the temporary font; continuing with the current font.\n' >&2
    restore_console_font || true
  elif [[ -n "${TMUX:-}" ]]; then
    tmux refresh-client 2>/dev/null || true
  fi
}

use_dense_qr_font() {
  local font="${SYSTEM_INFO_DENSE_QR_FONT:-}" candidate
  [[ -n "${INFO_FONT_BACKUP:-}" && -s "$INFO_FONT_BACKUP" ]] || return 0
  # Respect an explicitly chosen font unless a dense QR font was also supplied.
  [[ -z "${SYSTEM_INFO_CONSOLE_FONT:-}" || -n "$font" ]] || return 0
  if [[ -z "$font" ]]; then
    for candidate in /usr/share/consolefonts/Lat15-VGA8.psf.gz /usr/share/consolefonts/Uni2-VGA8.psf.gz; do
      if [[ -r "$candidate" ]]; then
        font="$candidate"
        break
      fi
    done
  fi
  [[ -n "$font" && -r "$font" ]] || return 0
  if setfont -C "$INFO_FONT_CONSOLE" "$font" >&2; then
    INFO_QR_SQUARE_CELLS=true
    if [[ -n "${TMUX:-}" ]]; then
      tmux refresh-client 2>/dev/null || true
    fi
  else
    printf 'Could not apply the dense QR font; restoring the saved font.\n' >&2
    restore_console_font || true
  fi
}

prepare_presentation() {
  local font_mode="$1" pager_mode="$2"
  INFO_USE_VIEWER=false
  INFO_WORK_DIR=""
  INFO_FONT_BACKUP=""
  INFO_DISPLAY_FD=""
  INFO_QR_SQUARE_CELLS=false
  [[ -t 0 && -t 1 ]] || return 0
  [[ "$pager_mode" == off ]] || INFO_USE_VIEWER=true
  [[ "$font_mode" != keep || "$INFO_USE_VIEWER" == true ]] || return 0
  exec {INFO_DISPLAY_FD}>&1
  INFO_WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/system-info.XXXXXX")"
  trap cleanup_presentation EXIT
  trap 'exit 129' HUP
  trap 'exit 130' INT
  trap 'exit 143' TERM
  if [[ "$font_mode" != keep ]]; then
    use_small_console_font "$font_mode"
  fi
}

view_report() {
  local report="$1"
  if command -v less >/dev/null 2>&1; then
    # Keep ANSI colors, stay open for short reports, and ignore LESS presets.
    LESS='' LESSOPEN='' LESSCLOSE='' LESSSECURE=1 less -R \
      --prompt="${INFO_REPORT_PROMPT:-Arrows scroll - PgUp and PgDn page - q closes report}" -- "$report"
  else
    cat -- "$report"
    printf '\nInstall less for scrolling. Press Enter to close the report: '
    IFS= read -r || true
  fi
}

terminal_dimensions() {
  local dimensions display_fd="${INFO_DISPLAY_FD:-1}"
  TERMINAL_COLUMNS=0
  TERMINAL_ROWS=0
  [[ -t "$display_fd" ]] || return 0
  # Measure the real display even while building the report in a file.
  {
    dimensions="$(stty size <&3 2>/dev/null || true)"
  } 3<&"$display_fd"
  if [[ "$dimensions" =~ ^([1-9][0-9]*)[[:space:]]+([1-9][0-9]*)$ ]]; then
    TERMINAL_ROWS="${BASH_REMATCH[1]}"
    TERMINAL_COLUMNS="${BASH_REMATCH[2]}"
  else
    if command -v tput >/dev/null 2>&1; then
      TERMINAL_COLUMNS="$(tput cols 2>/dev/null || true)"
      TERMINAL_ROWS="$(tput lines 2>/dev/null || true)"
    fi
    [[ "$TERMINAL_COLUMNS" =~ ^[1-9][0-9]*$ ]] || TERMINAL_COLUMNS=80
    [[ "$TERMINAL_ROWS" =~ ^[1-9][0-9]*$ ]] || TERMINAL_ROWS=24
  fi
}

print_spreadsheet_qr() {
  local payload="$1" qr plain row width height
  printf '\nSpreadsheet QR\n'
  printf 'One system per row, with 16 tab-separated columns.\n'
  # Read from stdin so tabs and quotes reach the encoder unchanged.
  if ! qr="$(printf '%s' "$payload" | qrencode -t ANSI -l M -m 4)"; then
    printf 'QR generation failed. Use --tsv to export the full report.\n' >&2
    return 1
  fi
  plain="$(printf '%s\n' "$qr" | sed $'s/\033\\[[0-9;]*m//g')"
  height="$(printf '%s\n' "$plain" | wc -l)"
  terminal_dimensions
  if ((TERMINAL_ROWS > 0 && height >= TERMINAL_ROWS)); then
    use_dense_qr_font
    terminal_dimensions
  fi
  if [[ "${INFO_QR_SQUARE_CELLS:-false}" == true ]]; then
    # qrencode ANSI uses two spaces per module for 8x16 cells. On an 8x8 font,
    # one space per module keeps QR modules square without Unicode glyphs.
    qr="$(printf '%s\n' "$qr" | sed 's/  / /g')"
    plain="$(printf '%s\n' "$qr" | sed $'s/\033\\[[0-9;]*m//g')"
  fi
  row="${plain%%$'\n'*}"
  width="${#row}"
  if ((TERMINAL_COLUMNS > 0 && (width > TERMINAL_COLUMNS || height >= TERMINAL_ROWS))); then
    printf 'QR needs at least %s columns and %s rows (terminal has %s x %s).\n' \
      "$width" "$((height + 1))" "$TERMINAL_COLUMNS" "$TERMINAL_ROWS"
    printf 'Use a smaller console font or --tsv to export the complete report.\n'
    return 0
  fi
  printf '%s\n' "$qr"
}

print_barcode() {
  local LC_ALL=C label="$1" value="$2" compact="${3:-false}"
  local modules row="" pair width i
  printf '\n%s: %s\n' "$label" "$value"
  [[ "$value" != "Unavailable" ]] || return 0
  if [[ -z "$value" || "$value" == *[![:print:]]* ]]; then
    printf 'Scannable codes require a nonempty printable ASCII identifier.\n'
    return 0
  fi
  terminal_dimensions
  if ! modules="$(code128_modules "$value")"; then
    printf 'Barcode unavailable for this identifier.\n'
    return 0
  fi

  width="${#modules}"
  if [[ "$compact" == true ]]; then
    width=$(((width + 1) / 2))
  fi
  if ((TERMINAL_COLUMNS > 0 && width > TERMINAL_COLUMNS)); then
    printf 'Barcode needs %s columns (terminal has %s).\n' "$width" "$TERMINAL_COLUMNS"
    printf 'Use --format qr with qrencode, widen the terminal, or use a smaller font.\n'
    return 0
  fi

  if [[ "$compact" == true ]]; then
    for ((i = 0; i < ${#modules}; i += 2)); do
      pair="${modules:i:2}"
      case "$pair" in
        11) row+='█' ;;
        10 | 1) row+='▌' ;;
        01) row+='▐' ;;
        *) row+=' ' ;;
      esac
    done
    row=$'\033[0;30;47m'"$row"
  else
    # Background colors fill whole cells even if block glyphs are missing.
    for ((i = 0; i < ${#modules}; i++)); do
      if [[ "${modules:i:1}" == 1 ]]; then
        row+=$'\033[40m '
      else
        row+=$'\033[47m '
      fi
    done
  fi
  printf '\033[0;47m%*s\033[0m\n' "$width" ''
  for ((i = 0; i < 6; i++)); do
    printf '%s\033[0m\n' "$row"
  done
  printf '\033[0;47m%*s\033[0m\n' "$width" ''
}

select_code_format() {
  local choice default=2 allow_close="${1:-false}"
  if command -v qrencode >/dev/null 2>&1; then
    default=1
  fi
  [[ "$allow_close" != true ]] || default=3
  terminal_dimensions
  printf '\nCode format (%s columns x %s rows)\n' "$TERMINAL_COLUMNS" "$TERMINAL_ROWS"
  printf '  1) QR code (full report as a spreadsheet row)\n'
  printf '  2) Barcode only (Code 128; may need a wider console)\n'
  if [[ "$allow_close" == true ]]; then
    printf '  3) Close without displaying a code\n'
  fi
  while true; do
    if [[ "$allow_close" == true ]]; then
      printf 'Select 1, 2 or 3 [%s]: ' "$default"
    else
      printf 'Select 1 or 2 [%s]: ' "$default"
    fi
    if ! IFS= read -r choice; then
      printf '\n' >&2
      return 1
    fi
    case "${choice:-$default}" in
      1 | qr)
        if command -v qrencode >/dev/null 2>&1; then
          SELECTED_FORMAT=qr
          return 0
        fi
        printf 'QR output needs qrencode; install it or select 2 for Code 128.\n'
        ;;
      2 | barcode)
        SELECTED_FORMAT=barcode
        return 0
        ;;
      3 | close)
        if [[ "$allow_close" == true ]]; then
          SELECTED_FORMAT=none
          return 0
        fi
        printf 'Enter 1 for QR or 2 for barcode only.\n'
        ;;
      *) printf 'Enter 1 for QR or 2 for barcode only.\n' ;;
    esac
  done
}

show_identifiers() {
  local serial="$1" asset_tag="$2" compact="$3"
  print_barcode Serial "$serial" "$compact"
  print_barcode "Asset tag" "$asset_tag" "$compact"
}

usage() {
  printf '%s\n' \
    'Usage: bash system-info.sh [OPTIONS]' \
    '' \
    'Show the report at the normal font, then offer QR, barcode, or close.' \
    '  --barcodes-only  Show only the full-report QR or serial/asset-tag barcodes.' \
    '  --no-barcodes    Show a plain hardware report for copying or logging.' \
    '  --format FORMAT Use QR, Code 128 barcode, or auto (QR when installed).' \
    '                  An explicit format skips the choice after the report.' \
    '  --compact       Use Unicode half-blocks for Code 128; requires font support.' \
    '  --font MODE     auto (default), small, or keep. Applies only to code display.' \
    '                  Temporary font changes require a local Linux console.' \
    '  --no-pager      Print directly instead of opening the scrollable report.' \
    '  --tsv           Export spreadsheet headers and one full data row, without UI.' \
    '  --csv           Export the same headers and row as comma-separated CSV.' \
    '  --id TEXT       Optional ID/name for the report and export (--name is an alias).' \
    '  --notes TEXT    Optional notes for the report and export.' \
    '  --prompt-export Ask for optional ID/name and notes before collecting data.' \
    '  --tsv-header    Print only the spreadsheet column headers.' \
    '  -h, --help       Show this help.' \
    '' \
    'Run with sudo when firmware identifiers or SMART data require root.'
}

main() {
  local serial asset_tag mode=all format=auto compact=false
  local format_explicit=false font_mode=auto pager_mode=auto
  local snapshot_collected=false
  local INFO_REPORT_PROMPT=""
  local REPORT_ID="" REPORT_NOTES="" prompt_export=false
  while (($# > 0)); do
    case "$1" in
      --barcodes-only) mode=barcodes ;;
      --no-barcodes) mode=plain ;;
      --tsv) mode=tsv ;;
      --csv) mode=csv ;;
      --id | --name | --notes)
        if (($# < 2)); then usage >&2; return 2; fi
        if [[ "$1" == --notes ]]; then REPORT_NOTES="$2"; else REPORT_ID="$2"; fi
        shift
        ;;
      --prompt-export) prompt_export=true ;;
      --tsv-header) spreadsheet_header; return 0 ;;
      --format)
        if (($# < 2)); then usage >&2; return 2; fi
        format="$2"
        format_explicit=true
        shift
        ;;
      --compact) compact=true ;;
      --font)
        if (($# < 2)); then usage >&2; return 2; fi
        font_mode="$2"
        shift
        ;;
      --no-pager) pager_mode=off ;;
      -h | --help) usage; return 0 ;;
      *) usage >&2; return 2 ;;
    esac
    shift
  done
  if [[ "$format" != auto && "$format" != qr && "$format" != barcode ]]; then
    usage >&2
    return 2
  fi
  if [[ "$font_mode" != auto && "$font_mode" != small && "$font_mode" != keep ]]; then
    usage >&2
    return 2
  fi
  if [[ "$prompt_export" == true ]]; then
    printf 'ID/name (optional, Enter to keep current value): ' >&2
    local answer
    IFS= read -r answer || return 1
    [[ -z "$answer" ]] || REPORT_ID="$answer"
    printf 'Notes (optional, Enter to keep current value): ' >&2
    IFS= read -r answer || return 1
    [[ -z "$answer" ]] || REPORT_NOTES="$answer"
  fi
  if [[ "$mode" == tsv || "$mode" == csv ]]; then
    serial="$(system_serial)"
    asset_tag="$(system_asset_tag)"
    collect_report
    if [[ "$mode" == csv ]]; then
      spreadsheet_header | sed 's/\t/,/g'
      spreadsheet_row "$serial" "$asset_tag" ','
    else
      spreadsheet_header
      spreadsheet_row "$serial" "$asset_tag"
    fi
    return 0
  fi
  serial="$(system_serial)"
  asset_tag="$(system_asset_tag)"
  if [[ "$mode" == all && -t 0 && -t 1 ]]; then
    # Read the report at the existing font before offering any scannable output.
    prepare_presentation keep "$pager_mode"
    collect_report
    snapshot_collected=true
    INFO_REPORT_PROMPT='Arrows scroll - PgUp and PgDn page - q for QR or barcode options'
    if [[ "$format_explicit" == true ]]; then
      INFO_REPORT_PROMPT='Arrows scroll - PgUp and PgDn page - q to display code'
    fi
    present_report plain "$serial" "$asset_tag" "$format" "$compact"
    INFO_REPORT_PROMPT=""
    if [[ "$format_explicit" == false ]]; then
      select_code_format true
      format="$SELECTED_FORMAT"
      [[ "$format" != none ]] || return 0
    fi
    mode=barcodes
    if [[ -z "$INFO_WORK_DIR" ]]; then
      prepare_presentation "$font_mode" "$pager_mode"
    elif [[ "$font_mode" != keep ]]; then
      use_small_console_font "$font_mode"
    fi
  else
    # Plain reports and redirected default output never change the console font.
    if [[ "$mode" == all && "$format_explicit" == false ]]; then mode=plain; fi
    if [[ "$mode" == plain ]]; then
      prepare_presentation keep "$pager_mode"
    else
      prepare_presentation "$font_mode" "$pager_mode"
    fi
  fi
  if [[ "$mode" == barcodes && "$format_explicit" == false && "$format" == auto && -t 0 && -t 1 ]]; then
    select_code_format
    format="$SELECTED_FORMAT"
  fi
  if [[ "$mode" != plain && "$format" == qr ]] && ! command -v qrencode >/dev/null 2>&1; then
    printf 'QR output needs qrencode. Install it or use --format barcode.\n' >&2
    return 1
  fi
  if [[ "$format" == auto ]]; then
    if command -v qrencode >/dev/null 2>&1; then
      format=qr
    else
      format=barcode
    fi
  fi
  if [[ "$snapshot_collected" == false ]] && [[ "$mode" != barcodes || "$format" == qr ]]; then
    collect_report
  fi
  present_report "$mode" "$serial" "$asset_tag" "$format" "$compact"
}

present_report() {
  local mode="$1" serial="$2" asset_tag="$3" format="$4" compact="$5"
  if [[ "$INFO_USE_VIEWER" == true ]]; then
    render_report "$mode" "$serial" "$asset_tag" "$format" "$compact" >"$INFO_WORK_DIR/report.txt"
    view_report "$INFO_WORK_DIR/report.txt"
  else
    render_report "$mode" "$serial" "$asset_tag" "$format" "$compact"
  fi
}

render_report() {
  local mode="$1" serial="$2" asset_tag="$3" format="$4" compact="$5"
  if [[ "$mode" != barcodes ]]; then
    printf 'System Information\n'
    printf '==================\n'
    printf 'Model: %s\n' "$REPORT_MODEL"
    [[ -z "${REPORT_ID:-}" ]] || printf 'ID/name: %s\n' "$REPORT_ID"
    [[ -z "${REPORT_NOTES:-}" ]] || printf 'Notes: %s\n' "$REPORT_NOTES"
    printf 'Serial: %s\n' "$serial"
    printf 'Asset tag: %s\n' "$asset_tag"
    printf 'CPU: %s\n' "$REPORT_CPU"
    printf 'RAM: %s\n' "$REPORT_RAM"
    printf '%s\n' "$REPORT_MODULES"
    printf '%s\n' "$REPORT_BATTERY"
    printf 'dGPU: %s\n' "$REPORT_DGPU"
    printf 'Screen resolution: %s\n' "$REPORT_RESOLUTION"
    printf 'Wi-Fi module: %s\n' "$REPORT_WIFI"
    printf '\nStorage\n'
    printf '=======\n'
    printf '%s\n' "$REPORT_STORAGE"
  fi
  if [[ "$mode" != plain ]]; then
    if [[ "$format" == qr ]]; then
      print_spreadsheet_qr "$(spreadsheet_row "$serial" "$asset_tag")"
    else
      printf '\nScan identifiers\n'
      printf '================\n'
      show_identifiers "$serial" "$asset_tag" "$compact"
    fi
  fi
  if [[ "$serial" == Unavailable ]]; then
    printf '\nSerial unavailable: try sudo bash system-info.sh if DMI access is restricted.\n'
  fi
  return 0
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi