"""DL/T 645-2007 framing and meter identification."""

import calendar
import time
from datetime import datetime, timedelta
from contextlib import contextmanager
from constants import (
    DLT_ARCHIVE_ENERGY_DI,
    DLT_ARCHIVE_RECORD_COUNT,
    DLT_ARCHIVE_TARIFFS,
    DLT_ARCHIVE_VALUE_SIZE,
    DLT_ARCHIVE_ENERGY_FACTOR,
    DLT_CONTRACT_DATE_DI,
    DLT_CONTRACT_DAY_MAX,
)

ADDRESS_DI = 0x04000401


def encode_address(address):
    if not isinstance(address, str) or len(address) != 12 or not address.isascii() or not address.isdecimal():
        raise ValueError("Meter address must contain exactly 12 decimal digits")
    return bytes.fromhex(address)[::-1]


def decode_address(data):
    address = data[::-1].hex()
    encode_address(address)
    return address


@contextmanager
def _response_timeout(instrument):
    previous = instrument.serial.timeout
    instrument.serial.timeout = max(0.65, 0.5 + 24 * 11 / instrument.serial.baudrate)
    try:
        yield
    finally:
        instrument.serial.timeout = previous


def exchange(instrument, address, control, data=b""):
    encoded = bytes((value + 0x33) & 0xFF for value in data)
    frame = b"\x68" + address + b"\x68" + bytes((control, len(data))) + encoded
    request = b"\xfe" * 4 + frame + bytes((sum(frame) & 0xFF, 0x16))
    with _response_timeout(instrument):
        if control == 0x11 and hasattr(instrument, "communicate_dlt_frame"):
            reply = instrument.communicate_dlt_frame(request)
        else:
            reply = instrument._communicate(request, 64)

    packets = []
    offset = 0
    while offset + 12 <= len(reply):
        if reply[offset] != 0x68 or reply[offset + 7] != 0x68:
            offset += 1
            continue
        length = reply[offset + 9]
        packet = reply[offset:offset + 12 + length]
        if len(packet) != 12 + length or packet[-1] != 0x16 or sum(packet[:-2]) & 0xFF != packet[-2]:
            offset += 1
            continue
        offset += len(packet)
        if packet[8] & 0x80:
            packets.append((packet[1:7], packet[8], bytes((value - 0x33) & 0xFF for value in packet[10:-2])))
    if len(packets) != 1:
        raise ValueError("No unique valid meter response")
    return packets[0]


def receive_frame(serial_port):
    """Receive the header, then exactly the declared payload and checksum."""
    timeout = serial_port.timeout
    deadline = time.monotonic() + timeout + 270 * 11 / serial_port.baudrate
    def read_exact(size):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError("DL/T response timeout")
        serial_port.timeout = min(timeout, remaining)
        data = serial_port.read(size)
        if len(data) != size:
            raise ValueError("Incomplete DL/T response")
        return data
    try:
        while read_exact(1) != b"\x68":
            pass
        header = b"\x68" + read_exact(9)
        if header[7] != 0x68:
            raise ValueError("Invalid DL/T header")
        return header + read_exact(header[9] + 2)
    finally:
        serial_port.timeout = timeout


def read_address(instrument):
    address, control, data = exchange(instrument, b"\xaa" * 6, 0x13)
    if control != 0x93 or len(data) != 6 or data != address:
        raise ValueError("Invalid communication address response")
    return decode_address(address)


def read_data(instrument, address, identifier):
    encoded_address = encode_address(address)
    di = identifier.to_bytes(4, "little")
    response_address, control, data = exchange(instrument, encoded_address, 0x11, di)
    if response_address != encoded_address or control != 0x91 or data[:4] != di:
        raise ValueError("Invalid data identifier response")
    return data[4:]


def verify_address(instrument, address):
    number = read_data(instrument, address, ADDRESS_DI)
    if len(number) != 6 or decode_address(number) != address:
        raise ValueError("Meter returned a different communication address")
    return address


def verify_second_channel(instrument, primary_address):
    """The second channel answers at A+1 and may report the common meter number."""
    address = f"{int(primary_address) + 1:012d}"
    number = read_data(instrument, address, ADDRESS_DI)
    if len(number) != 6 or decode_address(number) not in (primary_address, address):
        raise ValueError("Invalid second-channel meter number")
    return address


def write_point_to_point_address(instrument, old, new):
    """The manufacturer specifies command 0x15 for one meter on the bus."""
    new_encoded = encode_address(new)
    if new in ("000000000000", "999999999999"):
        raise ValueError("Reserved meter number")
    verify_address(instrument, old)
    if old == new:
        return
    if read_address(instrument) != old:
        raise ValueError("Point-to-point meter identity does not match")
    reply_address, control, data = exchange(instrument, b"\xaa" * 6, 0x15, new_encoded)
    if reply_address != new_encoded or control != 0x95 or data:
        raise ValueError("Meter did not confirm address programming")
    verify_address(instrument, new)


def decode_bcd(data):
    """Декодирует BCD-число с младшим байтом вперёд."""
    digits = data[::-1].hex()

    if not digits or not digits.isdigit():
        raise ValueError("Invalid BCD value")

    return int(digits)


def read_active_tariff_page(instrument, address):
    """Bit 0 of meter status word (DI 04000503) selects tariff page 1/2."""
    data = read_data(instrument, address, 0x04000503)
    if len(data) != 2:
        raise ValueError("Invalid meter status word")
    return 2 if data[0] & 1 else 1


def read_tariff_switch_time(instrument, address):
    data = read_data(instrument, address, 0x04000107)
    if len(data) != 5:
        raise ValueError("Invalid tariff switch time")
    return data


def format_tariff_switch_time(data):
    if data == bytes(5):
        return ""
    try:
        value = datetime(
            2000 + decode_bcd(data[4:5]), decode_bcd(data[3:4]),
            decode_bcd(data[2:3]), decode_bcd(data[1:2]),
            decode_bcd(data[0:1]),
        )
        return value.strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return data.hex(" ").upper()


def schedule_first_tariff_page(instrument, address, expected_switch_time):
    """Schedule the next page transition and verify the stored timestamp."""
    if read_active_tariff_page(instrument, address) != 2:
        raise ValueError("Tariff page 2 is no longer active")
    if read_tariff_switch_time(instrument, address) != expected_switch_time:
        raise ValueError("Tariff switch time changed before confirmation")
    date = read_data(instrument, address, 0x04000101)
    clock = read_data(instrument, address, 0x04000102)
    if len(date) != 4 or len(clock) != 3:
        raise ValueError("Invalid DL/T clock")
    now = datetime(
        2000 + decode_bcd(date[3:4]), decode_bcd(date[2:3]),
        decode_bcd(date[1:2]), decode_bcd(clock[2:3]),
        decode_bcd(clock[1:2]), decode_bcd(clock[0:1]),
    )
    target = now.replace(second=0, microsecond=0) + timedelta(minutes=2)
    stamp = bytes.fromhex(target.strftime("%M%H%d%m%y"))
    payload = (
        (0x04000107).to_bytes(4, "little")
        + bytes.fromhex("00000000")
        + bytes.fromhex("11111111")
        + stamp
    )
    encoded_address = encode_address(address)
    reply_address, control, response = exchange(
        instrument, encoded_address, 0x14, payload
    )
    if reply_address != encoded_address or control != 0x94 or response:
        raise ValueError("Tariff page transition was not acknowledged")
    if read_tariff_switch_time(instrument, address) != stamp:
        raise ValueError("Tariff page transition readback does not match")
    return target


def decode_archive_block(data):
    """Декодирует итоговую энергию и накопители T1–T4."""
    expected_size = len(DLT_ARCHIVE_TARIFFS) * DLT_ARCHIVE_VALUE_SIZE

    if len(data) != expected_size:
        raise ValueError("Invalid archive block length")

    result = {}

    for index, tariff in enumerate(DLT_ARCHIVE_TARIFFS):
        start = index * DLT_ARCHIVE_VALUE_SIZE
        end = start + DLT_ARCHIVE_VALUE_SIZE

        raw = int.from_bytes(data[start:end], byteorder="little", signed=False)
        result[tariff] = round(raw * DLT_ARCHIVE_ENERGY_FACTOR, 3)

    return result


def read_archive_block(instrument, address, energy_type, position):
    """Читает один блок месячного архива."""

    if energy_type not in DLT_ARCHIVE_ENERGY_DI:
        raise ValueError("Invalid energy type")

    if not 0 <= position <= DLT_ARCHIVE_RECORD_COUNT:
        raise ValueError("Invalid archive position")

    identifier = DLT_ARCHIVE_ENERGY_DI[energy_type] | position

    data = read_data(instrument, address, identifier)

    return decode_archive_block(data)


def read_contract_date(instrument, address):
    """Читает контрактный день и час."""

    data = read_data(instrument, address, DLT_CONTRACT_DATE_DI)

    if len(data) != 2:
        raise ValueError("Invalid contract date length")

    hour = decode_bcd(data[:1])
    day = decode_bcd(data[1:])

    if not 1 <= day <= 31 or not 0 <= hour <= 23:
        raise ValueError("Invalid contract day or hour")

    return day, hour


def read_monthly_archive(instrument, address, energy_type):
    """Читает текущие накопители и 12 архивных записей."""

    records = []

    for position in range(DLT_ARCHIVE_RECORD_COUNT + 1):
        values = read_archive_block(
            instrument,
            address,
            energy_type,
            position,
        )

        records.append({
            "position": position,
            "values": values,
        })

    return records


def calculate_monthly_consumption(records):
    """Рассчитывает расход между соседними накопителями."""

    result = []

    for index, record in enumerate(records):
        consumption = None

        if index + 1 < len(records):
            previous = records[index + 1]["values"]

            consumption = {}

            for tariff in DLT_ARCHIVE_TARIFFS:
                difference = round(
                    record["values"][tariff] - previous[tariff],
                    3,
                )

                consumption[tariff] = (
                    difference if difference >= 0 else None
                )

        result.append({
            "position": record["position"],
            "values": record["values"],
            "consumption": consumption,
            "closed": record["position"] != 0,
        })

    return result


def get_archive_boundary(year, month, day, hour):
    """Определяет расчётную дату указанного месяца."""

    last_day = calendar.monthrange(year, month)[1]

    return datetime(year, month, min(day, last_day), hour)


def get_archive_dates(meter_time, contract_day, contract_hour):
    """Рассчитывает предполагаемые даты архивных снимков."""

    year = meter_time.year
    month = meter_time.month

    boundary = get_archive_boundary(
        year, month, contract_day, contract_hour
    )

    if meter_time < boundary:
        month -= 1

        if month == 0:
            month = 12
            year -= 1

    dates = {0: meter_time}

    for position in range(1, DLT_ARCHIVE_RECORD_COUNT + 1):
        dates[position] = get_archive_boundary(
            year, month, contract_day, contract_hour
        )

        month -= 1

        if month == 0:
            month = 12
            year -= 1

    return dates


def get_monthly_archive(instrument, address, energy_type, meter_time):
    """Формирует месячный архив для отображения в программе."""

    contract_day, contract_hour = read_contract_date(
        instrument, address
    )

    records = read_monthly_archive(
        instrument, address, energy_type
    )

    records = calculate_monthly_consumption(records)

    dates = get_archive_dates(
        meter_time, contract_day, contract_hour
    )

    for record in records:
        record["date"] = dates[record["position"]]

    return {
        "contract_day": contract_day,
        "contract_hour": contract_hour,
        "energy_type": energy_type,
        "records": records,
    }


def write_contract_date(instrument, address, day, hour):
    """Записывает контрактный день и час с проверкой."""

    if not 1 <= day <= DLT_CONTRACT_DAY_MAX or not 0 <= hour <= 23:
        raise ValueError("Invalid contract day or hour")

    password = bytes.fromhex("00000000")
    operator = bytes.fromhex("11111111")

    data = (
        DLT_CONTRACT_DATE_DI.to_bytes(4, "little")
        + password
        + operator
        + bytes.fromhex(f"{hour:02d}{day:02d}")
    )

    encoded_address = encode_address(address)

    response_address, control, response_data = exchange(
        instrument, encoded_address, 0x14, data
    )

    if response_address != encoded_address or control != 0x94:
        raise ValueError("Contract date write failed")

    if read_contract_date(instrument, address) != (day, hour):
        raise ValueError("Contract date verification failed")
