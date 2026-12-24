"""
Модуль работы с конфигуратором ЭМИС ModBus СКВТ.

Назначение: Низкоуровневое взаимодействие с устройством по протоколу ModBus RTU.  
Все функции возвращают кортеж (успех: bool, результат_или_ошибка: str/dict).

Примечание:
    Этот модуль не зависит от GUI. Его можно использовать в консольных скриптах,
    тестах или других интерфейсах.
"""

# =============================================================================
# 1. Импорты
# =============================================================================

import minimalmodbus
import dlt645
import serial
import time
from contextlib import contextmanager
from threading import Lock, local
import datetime

from virtual_meter import VirtualMeter

from constants import (
    max_modbus_address,
    MODBUS_DEFAULT_REQUEST_INTERVAL_MS,
    REG_EN_PROG,
    REG_LOCAL_ADDR,
    REG_BAUD_CODE,
    REG_TIME_START,
    REG_PULSE_CONSTANT_CH1,
    REG_PULSE_CONSTANT_CH2,
    PULSE_CONSTANT_VALUES,
    DEVICE_INFO_REGISTERS,
    DEVICE_INFO_REGISTER_COUNT,
    DEVICE_INFO_AUTOFILL_DEFAULTS,
    DEVICE_INFO_AUTOFILL_DATE_FORMAT,
    REG_VOLTAGE,
    REG_CURRENT,
    REG_POWER,
    REG_VOLTAGE_CH1,
    REG_VOLTAGE_CH2,
    REG_CURRENT_CH1,
    REG_CURRENT_CH2,
    REG_POWER_CH1,
    REG_POWER_CH2,
    VOLTAGE_FACTOR,
    CURRENT_FACTOR,
    POWER_FACTOR,
    BAUD_VALUES,
    BAUD_CODE_FROM_VAL,
    BAUD_VAL_FROM_CODE,
    PARITY_MAP,
    REG_PARITY,
    REG_TARIFF_SCHEDULE_START,
    REG_TARIFF_PERIOD_COUNT,
    TARIFF_SCHEDULE_RECORD_COUNT,
    TARIFF_NUMBER_MIN,
    TARIFF_NUMBER_MAX,
    PARITY_VAL_TO_STR,
    PARITY_STR_TO_VAL,
    ENERGY_FACTOR,
    ENERGY_DECIMAL_PLACES,
    REG_ENERGY_CLEAR,
    DLT_CONTRACT_DAY_MAX,
    ENERGY_TOTAL_REGISTERS,
    ENERGY_KWH_PER_UNIT, 
)


# =============================================================================
# 2. Вспомогательные утилиты
# =============================================================================

def list_com_ports():
    """Возвращает обнаруженные COM-порты, включая занятые."""
    import serial.tools.list_ports

    return sorted(
        port.device
        for port in serial.tools.list_ports.comports()
    )


MODBUS_MIN_REQUEST_INTERVAL_MS = 50
MODBUS_SCAN_INTERVAL_MS = 5
# The probe reply is seven bytes. Allow more receive time at lower baud rates.
MODBUS_SCAN_TIMEOUT_BY_BAUD = {
    1200: 0.100,
    2400: 0.070,
    4800: 0.050,
    9600: 0.040,
    19200: 0.035,
}
MODBUS_SCAN_CONFIRM_TIMEOUT = 0.150
_modbus_request_interval_ms = MODBUS_DEFAULT_REQUEST_INTERVAL_MS
_modbus_port_locks = {}
_modbus_port_locks_guard = Lock()
_modbus_completed_at = {}
_modbus_poll_context = local()


def set_modbus_request_interval_ms(interval_ms):
    if type(interval_ms) is not int or interval_ms < MODBUS_MIN_REQUEST_INTERVAL_MS:
        raise ValueError(f"Minimum Modbus interval is {MODBUS_MIN_REQUEST_INTERVAL_MS} ms")
    global _modbus_request_interval_ms
    _modbus_request_interval_ms = interval_ms


def set_modbus_poll_cancelled(cancelled, *, fast=False):
    """Provide a cancellation check for background reads on this thread."""
    _modbus_poll_context.cancelled = cancelled
    _modbus_poll_context.fast = fast


class _PacedInstrument(minimalmodbus.Instrument):
    request_interval_override_ms = None

    @contextmanager
    def _paced_transaction(self):
        """Keep a minimum gap between transactions on the same COM port."""
        port = self.serial.port.upper()
        with _modbus_port_locks_guard:
            if port not in _modbus_port_locks:
                _modbus_port_locks[port] = Lock()
            lock = _modbus_port_locks[port]

        with lock:
            cancelled = getattr(_modbus_poll_context, "cancelled", None)
            while True:
                if cancelled is not None and cancelled():
                    raise OSError("Background poll cancelled")
                interval_ms = self.request_interval_override_ms or (
                    MODBUS_DEFAULT_REQUEST_INTERVAL_MS
                    if getattr(_modbus_poll_context, "fast", False)
                    else _modbus_request_interval_ms
                )
                remaining = _modbus_completed_at.get(port, float("-inf")) + interval_ms / 1000 - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(remaining, 0.05))
            try:
                yield
            finally:
                _modbus_completed_at[port] = time.monotonic()

    def _communicate(self, request, number_of_bytes_to_read):
        with self._paced_transaction():
            return super()._communicate(request, number_of_bytes_to_read)

    def communicate_dlt_frame(self, request):
        with self._paced_transaction():
            if not self.serial.is_open:
                self.serial.open()
            self.serial.reset_input_buffer()
            self.serial.reset_output_buffer()
            self.serial.write(request)
            self.serial.flush()
            return dlt645.receive_frame(self.serial)


def make_instrument(port, slave, baud, parity_letter):
    """
    Создаёт и настраивает объект minimalmodbus.Instrument для работы с устройством.
    Параметры:
        port (str): Имя COM-порта (например, "COM3")
        slave (int): Адрес устройства ModBus (1–247)
        baud (int): Скорость передачи (1200, 2400, ..., 19200)
        parity_letter (str): Чётность — "E" (Even), "O" (Odd), "N" (None)

    Возвращает:
        minimalmodbus.Instrument: Настроенный объект для обмена данными.
    """
    if isinstance(port, VirtualMeter):
        return port.connect(slave, baud, parity_letter)
    dev = _PacedInstrument(port, slave, mode=minimalmodbus.MODE_RTU)
    dev.serial.baudrate = baud
    dev.serial.bytesize = 8
    dev.serial.parity = parity_letter  
    dev.serial.stopbits = 1
    dev.serial.timeout = 1.5
    dev.clear_buffers_before_each_transaction = True
    return dev

# =============================================================================
# 3. Работа с BCD (двоично-десятичный код)
# Устройство хранит дату/время в формате BCD: 1 байт = 2 десятичные цифры.
# =============================================================================

def validate_meter_serial_number(serial_number):
    """Проверяет номер перед сохранением: ровно 12 цифр 0–9."""
    value = str(serial_number).strip()

    if len(value) != 12 or not value.isascii() or not value.isdigit():
        return False, "Серийный номер должен содержать ровно 12 цифр (0–9)."

    return True, value


def decode_meter_serial_number(serial_number):
    """Расшифровывает серийный номер счётчика серии 977.

    Формат номера:
    977 C P YY MM SSS

    C   — число измерительных каналов: 1 или 2.
    P   — питание: 1 — DC, 2 — AC.
    YY  — последние две цифры года выпуска.
    MM  — месяц выпуска.
    SSS — номер счётчика в серии.
    """
    digits = "".join(
        character
        for character in str(serial_number)
        if character.isdigit()
    )

    if len(digits) != 12 or not digits.startswith("977"):
        return None

    channel_code = digits[3]
    power_code = digits[4]
    year = 2000 + int(digits[5:7])
    month = int(digits[7:9])
    sequence_number = digits[9:12]

    if channel_code not in ("1", "2"):
        return None

    if power_code not in ("1", "2"):
        return None

    if not 1 <= month <= 12:
        return None

    return {
        "series": digits[:3],
        "channel_code": channel_code,
        "power_code": power_code,
        "year": year,
        "month": month,
        "sequence_number": sequence_number,
    }


def validate_scanned_serial_number(serial_number):
    """Проверяет отсканированный номер перед автозаполнением."""
    valid, result = validate_meter_serial_number(serial_number)
    if not valid:
        return False, result

    details = decode_meter_serial_number(result)
    if details is None:
        return False, (
            "Номер не соответствует формату 977 C P YY MM SSS. "
            "Проверьте серию, коды каналов и питания, месяц выпуска."
        )

    return True, result


def bcd_to_int(b):
    """Преобразует байт из BCD-формата в целое число.

    Пример: 0x25 → 25 (а не 37 в десятичной системе).

    Args:
        b (int): Байт в BCD-формате.

    Returns:
        int: Преобразованное десятичное число.

    Raises:
        ValueError: Если байт содержит недопустимые цифры (>9).
    """
    hi, lo = (b >> 4) & 0xF, b & 0xF # Распаковка кортежа, пишем сразу две перменные
    if hi > 9 or lo > 9:
        raise ValueError(f"Некорректный BCD-байт: 0x{b:02X}")
    return hi * 10 + lo


def int_to_bcd(x):
    """Преобразует целое число (0–99) в BCD-байт.

    Пример: 25 → 0x25.

    Args:
        x (int): Целое число в диапазоне 0–99.

    Returns:
        int: BCD-байт.

    Raises:
        ValueError: Если число вне диапазона 0–99.
    """
    if not (0 <= x <= 99):
        raise ValueError("BCD поддерживает только числа от 0 до 99")
    return ((x // 10) << 4) | (x % 10) # Склеиваем старший и младший байты и возвращаем BCD


def registers_to_i32(registers):
    """Преобразует два 16-битных регистра Modbus в число I32.

    Прибор передаёт старший регистр первым. Если старший бит установлен,
    число является отрицательным и записано в дополнительном коде.

    Args:
        registers (list[int]): Два регистра Modbus: старший и младший.

    Returns:
        int: Знаковое 32-битное целое число.

    Raises:
        ValueError: Если передано не два регистра.
    """
    if len(registers) != 2:
        raise ValueError("Для I32 требуется ровно два регистра")

    raw_value = (registers[0] << 16) | registers[1]

    if raw_value & 0x80000000:
        return raw_value - 0x100000000

    return raw_value


# =============================================================================
# 4. Основные функции взаимодействия с устройством
# Все функции изолированы, не имеют побочных эффектов и безопасны для вызова.
# =============================================================================

def scan_device(port, preferred_slave, preferred_baud, preferred_parity, *, cancelled=None, progress=None, selected_only=False):
    """Сканирует COM-порт. Возвращает РЕАЛЬНЫЕ параметры, читая 0xA004."""    
    maximum_address = max_modbus_address()
    if not 1 <= preferred_slave <= maximum_address:
        return False, f"Modbus address must be between 1 and {maximum_address}."
    if not port or port == "(нет портов)":
        return False, "COM-порт не выбран"

    try:
        test = serial.Serial(port, baudrate=9600, timeout=0.05)
        test.close()
    except (OSError, serial.SerialException, FileNotFoundError, serial.PortNotOpenError):
        return False, f"Порт {port} недоступен. Проверьте подключение."
    except Exception as e:
        return False, f"Ошибка доступа к порту: {e}" 

    try_bauds = [preferred_baud] + [b for b in BAUD_VALUES if b != preferred_baud]
    parities = [preferred_parity] + [p for p in PARITY_MAP if p != preferred_parity]
    pairs = [(baud, parity) for parity in parities for baud in try_bauds]

    def candidates():
        if selected_only:
            yield preferred_baud, preferred_parity, preferred_slave
            return
        priority_addresses = tuple(dict.fromkeys((preferred_slave, 1, 254, maximum_address)))
        for address in priority_addresses:
            for baud, parity in pairs:
                yield baud, parity, address
        for baud, parity in pairs:
            for address in range(1, maximum_address + 1):
                if address not in priority_addresses:
                    yield baud, parity, address

    best_match = None
    dev = None
    try:
        dev = make_instrument(port, preferred_slave, preferred_baud, PARITY_MAP[preferred_parity])
        dev.request_interval_override_ms = (
            MODBUS_DEFAULT_REQUEST_INTERVAL_MS if selected_only else MODBUS_SCAN_INTERVAL_MS
        )
        current_pair = (preferred_baud, preferred_parity)
        for attempt, (baud, parity, address) in enumerate(candidates(), start=1):
            if cancelled is not None and cancelled.is_set():
                return False, ""
            if (baud, parity) != current_pair:
                dev.serial.baudrate = baud
                dev.serial.parity = PARITY_MAP[parity]
                current_pair = baud, parity
            dev.address = address
            dev.serial.timeout = (
                MODBUS_SCAN_CONFIRM_TIMEOUT
                if selected_only
                else MODBUS_SCAN_TIMEOUT_BY_BAUD.get(baud, MODBUS_SCAN_CONFIRM_TIMEOUT)
            )
            if progress is not None:
                progress(baud, parity, address, attempt, 1 if selected_only else len(pairs) * maximum_address)
            try:
                dev.read_register(REG_LOCAL_ADDR, 0, functioncode=3)
                if cancelled is not None and cancelled.is_set():
                    return False, ""
                dev.serial.timeout = MODBUS_SCAN_CONFIRM_TIMEOUT
                dev.read_register(REG_LOCAL_ADDR, 0, functioncode=3)
            except (minimalmodbus.ModbusException, ValueError):
                continue
            best_match = (baud, address, parity)
            break
    except (OSError, ValueError) as error:
        return False, str(error)
    finally:
        if dev is not None:
            dev.serial.close()

    if not best_match:
        if selected_only:
            return False, None
        return False, "Устройство не отвечает. Проверьте питание и подключение."

    found_baud, found_slave, found_parity_txt = best_match
    actual_slave = found_slave
    actual_baud = found_baud
    actual_parity = found_parity_txt # fallback
    
    try:
        dev = make_instrument(port, found_slave, found_baud, PARITY_MAP[found_parity_txt])
        dev.request_interval_override_ms = (
            MODBUS_DEFAULT_REQUEST_INTERVAL_MS if selected_only else MODBUS_SCAN_INTERVAL_MS
        )
        dev.serial.timeout = 0.2
        
        try: actual_slave = dev.read_register(REG_LOCAL_ADDR, 0, functioncode=3)
        except: pass
        
        try:
            code = dev.read_register(REG_BAUD_CODE, 0, functioncode=3)
            actual_baud = BAUD_VAL_FROM_CODE.get(code, found_baud)
        except: pass

        # Читаем реальную четность 
        try:
            parity_reg_val = dev.read_register(0xA003, 0, functioncode=3)
            actual_parity = PARITY_VAL_TO_STR.get(parity_reg_val, found_parity_txt)
        except Exception:
            pass  # Игнорируем ошибку чтения, используем найденную чётность
            
        dev.serial.close()
    except: pass

    return True, {
        "port": port,
        "slave": actual_slave,
        "baud": actual_baud,
        "parity": actual_parity,
    }


def detect_device_type(port, slave, baud, parity):
    """Определяет исполнение по импульсной постоянной и номинальному напряжению канала B."""
    dev = make_instrument(port, slave, baud, PARITY_MAP[parity])
    try:
        pulse_high, pulse_low = dev.read_registers(REG_PULSE_CONSTANT_CH2, 2, functioncode=3)
        voltage_high, voltage_low = dev.read_registers(0x204A, 2, functioncode=3)
    finally:
        dev.serial.close()

    pulse_constant = (pulse_high << 16) | pulse_low
    nominal_voltage = (voltage_high << 16) | voltage_low
    if pulse_constant == 0 and nominal_voltage == 0:
        return "single"
    if pulse_constant in PULSE_CONSTANT_VALUES and nominal_voltage > 0:
        return "dual"
    raise ValueError(f"0xB00A–0xB00B: {pulse_constant}, 0x204A–0x204B: {nominal_voltage * 0.01:g} V")


def write_device_settings(port, slave, baud, parity, new_slave, new_baud, new_parity, *, device_type=None):
    """
    Записывает адрес (0xA001), скорость (0xA002) и четность (0xA003/40963).
    """
    maximum_address = max_modbus_address(device_type)
    if not 1 <= new_slave <= maximum_address:
        return False, f"Modbus address must be between 1 and {maximum_address}."

    parity_letter = PARITY_MAP.get(new_parity, "E")
    new_code = BAUD_CODE_FROM_VAL.get(new_baud, 3)
    current_parity_letter = PARITY_MAP.get(parity, "E")
    new_parity_val = PARITY_STR_TO_VAL.get(new_parity, 2)

    requested = [new_slave, new_code, new_parity_val]
    response_error = None
    verification_stage = f"проверка связи по новому адресу {new_slave} ({new_baud}, {new_parity})"
    stage = "открытие порта со старыми параметрами"
    try:
        dev_write = make_instrument(port, slave, baud, current_parity_letter)
        try:
            dev_write.serial.timeout = 1.0
            stage = "разблокировка записи по старому адресу"
            dev_write.write_register(0xA000, 0x5AA5, functioncode=6)
            time.sleep(0.15)

            stage = "отправка новых параметров"
            try:
                dev_write.write_registers(REG_LOCAL_ADDR, requested)
            except (minimalmodbus.NoResponseError, minimalmodbus.InvalidResponseError) as error:
                # Параметры могли примениться до получения ответа на старых настройках.
                response_error = error
        finally:
            dev_write.serial.close()

        time.sleep(3.0)
        stage = verification_stage
        dev_check = make_instrument(port, new_slave, new_baud, parity_letter)
        try:
            dev_check.serial.timeout = 1.5
            for attempt in range(3):
                try:
                    actual = dev_check.read_registers(0xA001, 3, functioncode=3)
                    break
                except (minimalmodbus.NoResponseError, minimalmodbus.InvalidResponseError):
                    if attempt == 2:
                        raise
                    time.sleep(0.5)
        finally:
            dev_check.serial.close()

        if actual != requested:
            return False, (
                f"Прибор ответил по адресу {new_slave}, но параметры не совпали. "
                f"Регистры 0xA001–0xA003: записывали {requested}, считали {actual}."
            )

        return True, {"slave": new_slave, "baud": new_baud, "parity": new_parity}

    except Exception as error:
        detail = f"Не удалось завершить смену параметров связи.\nЭтап: {stage}.\n{error}"
        if response_error is not None:
            detail += f"\nОтвет на запрос записи не получен или некорректен: {response_error}."
        if stage == verification_stage and (slave, baud, parity) != (new_slave, new_baud, new_parity):
            try:
                previous = make_instrument(port, slave, baud, current_parity_letter)
                try:
                    previous_address = previous.read_register(0xA001, functioncode=3)
                finally:
                    previous.serial.close()
            except Exception:
                detail += f"\nПо старым параметрам (адрес {slave}, {baud}, {parity}) ответа тоже нет."
            else:
                detail += (
                    f"\nСчётчик отвечает по старым параметрам (адрес {slave}, {baud}, {parity}). "
                    f"В регистре адреса 0xA001 сейчас {previous_address}."
                )
        return False, detail


def check_meter_connection(port, slave, baud, parity):
    """Check that the meter responds without reading a full tab."""
    dev = make_instrument(port, slave, baud, PARITY_MAP[parity])
    try:
        dev.read_register(REG_LOCAL_ADDR, functioncode=3)
    finally:
        dev.serial.close()


def read_device_time(port, slave, baud, parity):
    """Читает дату и время из регистров 0xB001–0xB004 (формат BCD).

    Структура регистров:
        - 0xB001: [YY][MM] → год (2 цифры), месяц
        - 0xB002: [DD][HH] → день, час
        - 0xB003: [mm][SS] → минуты, секунды

    Args:
        port (str): COM-порт.
        slave (int): Адрес устройства.
        baud (int): Скорость передачи.
        parity (str): Чётность.

    Returns:
        tuple: (успех, результат)
            - bool: True при успехе.
            - dict или str: При успехе — словарь с "formatted" и "data";
              при ошибке — описание.
    """
    try:
        dev = make_instrument(port, slave, baud, PARITY_MAP[parity])
        try:
            regs = dev.read_registers(REG_TIME_START, 4, functioncode=3)
            YY = bcd_to_int((regs[0] >> 8) & 0xFF)
            MM = bcd_to_int(regs[0] & 0xFF)
            DD = bcd_to_int((regs[1] >> 8) & 0xFF)
            HH = bcd_to_int(regs[1] & 0xFF)
            mm = bcd_to_int((regs[2] >> 8) & 0xFF)
            SS = bcd_to_int(regs[2] & 0xFF)
            year_full = 2000 + YY
            formatted = f"{year_full:04}-{MM:02}-{DD:02} {HH:02}:{mm:02}:{SS:02}"
            time_data = {
                "year": year_full,
                "month": MM,
                "day": DD,
                "hour": HH,
                "minute": mm,
                "second": SS,
                "weekday": regs[3] & 0xFF,
            }
            return True, {"formatted": formatted, "data": time_data}
        finally:
            dev.serial.close()
    except Exception as e:
        return False, str(e)

    
def write_device_time(port, slave, baud, parity, year, month, day, hour, minute, second):
    """Записывает дату и время в регистры 0xB001–0xB004 (в формате BCD).

    Args:
        port (str): COM-порт.
        slave (int): Адрес устройства.
        baud (int): Скорость передачи.
        parity (str): Чётность.
        year (int): Год (2025–2099).
        month (int): Месяц (1–12).
        day (int): День (1–31).
        hour (int): Час (0–23).
        minute (int): Минута (0–59).
        second (int): Секунда (0–59).

    Returns:
        tuple: (успех, результат)
            - bool: True при успехе.
            - str: "OK" или описание ошибки.
    """
    if not (2025 <= year <= 2099):
        return False, "Год должен быть в диапазоне 2025–2099 (устройство не поддерживает другие значения)"
    if not (1 <= month <= 12):
        return False, "Месяц должен быть от 1 до 12"
    if not (1 <= day <= 31):
        return False, "День должен быть от 1 до 31"
    if not (0 <= hour <= 23):
        return False, "Час должен быть от 0 до 23"
    if not (0 <= minute <= 59):
        return False, "Минута должна быть от 0 до 59"
    try:
        YY = year - 2000
        reg1 = (int_to_bcd(YY) << 8) | int_to_bcd(month)
        reg2 = (int_to_bcd(day) << 8) | int_to_bcd(hour)
        reg3 = (int_to_bcd(minute) << 8) | int_to_bcd(second)
        weekday = datetime.datetime(year, month, day, hour, minute, second).isoweekday()
        reg4 = int_to_bcd(weekday)
        dev = make_instrument(port, slave, baud, PARITY_MAP[parity])
        try:
            dev.write_register(REG_EN_PROG, 0x5AA5, functioncode=6)
            time.sleep(0.1)
            dev.write_registers(REG_TIME_START, [reg1, reg2, reg3, reg4])
            return True, "OK"
        finally:
            dev.serial.close()
    except Exception as e:
        return False, str(e)


def sync_device_with_pc_time(port, slave, baud, parity):
    """Синхронизирует время устройства с текущим временем ПК.

    Returns:
        tuple: (успех, результат)
            - bool: True при успехе.
            - str: Время в формате "ГГГГ-ММ-ДД ЧЧ:ММ:СС" или описание ошибки.
    """
    now = datetime.datetime.now()
    success, msg = write_device_time(
        port, slave, baud, parity,
        now.year, now.month, now.day,
        now.hour, now.minute, now.second,
    )
    if success:
        return True, now.strftime("%Y-%m-%d %H:%M:%S")
    else:
        return False, msg


def _read_energy_row(dev, offset=0):
    """Читает абсолютную, прямую и обратную энергию одного тарифа или итога."""
    values = {}
    for field, address in ENERGY_TOTAL_REGISTERS:
        words = dev.read_registers(address + offset, 2, functioncode=3)
        if field == "energy_abs":
            raw = registers_to_i32(words)
        else:
            raw = (words[0] << 16) | words[1]
        values[field] = raw * ENERGY_KWH_PER_UNIT
    return values


def read_tariff_energy(port, slave, baud, parity, device_type, *, include_total=False):
    """Читает Т1–Т4 по доступным каналам."""
    if isinstance(port, VirtualMeter):
        return {key: rows if include_total else rows[:4]
                for key, rows in port.tariff_energy.items()}

    dev = make_instrument(port, slave, baud, PARITY_MAP[parity])
    try:
        readings = {}
        channels = (("ch1", slave),)
        if device_type == "dual":
            channels += (("ch2", slave + 1),)

        for channel, address in channels:
            dev.address = address
            try:
                readings[channel] = [
                    _read_energy_row(dev, offset)
                    for offset in ((2, 4, 6, 8, 0) if include_total else (2, 4, 6, 8))
                ]
            except minimalmodbus.ModbusException:
                continue

        return readings
    finally:
        dev.serial.close()


def read_device_parameters(port, slave, baud, parity):
    """Чтение параметров одноканального счётчика."""
    try:
        dev = make_instrument(port, slave, baud, PARITY_MAP[parity])
        try:
            # Напряжение
            voltage_regs = dev.read_registers(REG_VOLTAGE, 2, functioncode=3)
            voltage_raw = registers_to_i32(voltage_regs)
            voltage = voltage_raw * VOLTAGE_FACTOR

            # Ток
            current_regs = dev.read_registers(REG_CURRENT, 2, functioncode=3)
            current_raw = registers_to_i32(current_regs)
            current = current_raw * CURRENT_FACTOR

            # Мощность
            power_regs = dev.read_registers(REG_POWER, 2, functioncode=3)
            power_raw = registers_to_i32(power_regs)
            power = power_raw * POWER_FACTOR

            # Энергия
            energy = _read_energy_row(dev)
            captured = port.measurements.get("ch1", {}) if isinstance(port, VirtualMeter) else {}

            # Номинальное напряжение (0x001A)
            nom_v_regs = dev.read_registers(0x001A, 2, functioncode=3)
            nom_v_raw = (nom_v_regs[0] << 16) | nom_v_regs[1]
            nom_voltage = nom_v_raw * 0.01

            # Номинальный ток (0x001C)
            nom_i_regs = dev.read_registers(0x001C, 2, functioncode=3)
            nom_i_raw = (nom_i_regs[0] << 16) | nom_i_regs[1]
            nom_current = nom_i_raw * 0.01

            return True, {
                "voltage": voltage,
                "current": current,
                "power": power,
                **energy,
                "nom_voltage": nom_voltage,
                "nom_current": nom_current,
                **captured,
            }
        finally:
            dev.serial.close()
    except Exception as e:
        return False, str(e)


def read_device_parameters_dual(port, slave, baud, parity):
    """Чтение параметров двухканального счётчика.

    Returns:
        tuple: (успех, результат)
            - bool: True при успехе.
            - dict или str: При успехе — словарь с данными по ch1 и ch2;
              при ошибке — описание.
    """
    try:
        dev = make_instrument(port, slave, baud, PARITY_MAP[parity])
        try:
            # Вспомогательная функция для чтения 32-битного значения с коэф. 0.01
            def _read_u32(addr):
                """Читает 32-битное беззнаковое значение с коэффициентом 0.01."""
                regs = dev.read_registers(addr, 2, functioncode=3)
                return ((regs[0] << 16) | regs[1]) * 0.01

            def _read_i32(addr):
                """Читает 32-битное знаковое значение с коэффициентом 0.01."""
                regs = dev.read_registers(addr, 2, functioncode=3)
                return registers_to_i32(regs) * 0.01

            # --- КАНАЛ 1 ---
            # Текущие параметры 
            v1_regs = dev.read_registers(REG_VOLTAGE_CH1, 2, functioncode=3)
            v1 = registers_to_i32(v1_regs) * VOLTAGE_FACTOR

            i1_regs = dev.read_registers(REG_CURRENT_CH1, 2, functioncode=3)
            i1 = registers_to_i32(i1_regs) * CURRENT_FACTOR

            p1_regs = dev.read_registers(REG_POWER_CH1, 2, functioncode=3)
            p1 = registers_to_i32(p1_regs) * POWER_FACTOR

            # Номиналы
            ch1_nom_v = _read_u32(0x2048)
            ch1_nom_i = _read_u32(0x204C)

            # --- КАНАЛ 2 ---
            # Текущие параметры
            v2_regs = dev.read_registers(REG_VOLTAGE_CH2, 2, functioncode=3)
            v2 = registers_to_i32(v2_regs) * VOLTAGE_FACTOR

            i2_regs = dev.read_registers(REG_CURRENT_CH2, 2, functioncode=3)
            i2 = registers_to_i32(i2_regs) * CURRENT_FACTOR

            p2_regs = dev.read_registers(REG_POWER_CH2, 2, functioncode=3)
            p2 = registers_to_i32(p2_regs) * POWER_FACTOR

            # Номиналы
            ch2_nom_v = _read_u32(0x204A)
            ch2_nom_i = _read_u32(0x204E)
            def read_channel_energy(address, legacy_abs, legacy_pos, legacy_neg):
                if not isinstance(port, VirtualMeter):
                    dev.address = address
                    try:
                        return _read_energy_row(dev)
                    except minimalmodbus.ModbusException:
                        pass
                    finally:
                        dev.address = slave

                return {
                    "energy_abs": _read_i32(legacy_abs),
                    "energy_pos": _read_u32(legacy_pos),
                    "energy_neg": _read_u32(legacy_neg),
                }

            ch1_energy = read_channel_energy(slave, 0x2000, 0x2014, 0x2028)
            ch2_energy = read_channel_energy(slave + 1, 0x2002, 0x2016, 0x202A)
            return True, {
                "ch1": {
                    "voltage": v1, "current": i1, "power": p1,
                    **ch1_energy,
                    "nom_voltage": ch1_nom_v, "nom_current": ch1_nom_i,
                    **(port.measurements.get("ch1", {}) if isinstance(port, VirtualMeter) else {}),
                },
                "ch2": {
                    "voltage": v2, "current": i2, "power": p2,
                    **ch2_energy,
                    "nom_voltage": ch2_nom_v, "nom_current": ch2_nom_i,
                    **(port.measurements.get("ch2", {}) if isinstance(port, VirtualMeter) else {}),
                }
            }
        finally:
            dev.serial.close()
    except Exception as e:
        return False, str(e)


def clear_device_energy(port, slave, baud, parity):
    """
    Очищает значения накопленной электроэнергии (Табл. 5.2 и 5.3).
    Записывает 23041 (0x5A01) в регистр 0xB000.
    """
    if isinstance(port, VirtualMeter):
        for reading in port.measurements.values():
            for field in ("energy_abs", "energy_pos", "energy_neg"):
                reading[field] = 0
        for rows in port.tariff_energy.values():
            for row in rows:
                for field in ("energy_abs", "energy_pos", "energy_neg"):
                    row[field] = 0
        for archive in port.archives.values():
            for record in archive["records"]:
                for values in (record["values"], record["consumption"]):
                    if values is not None:
                        for tariff in values:
                            values[tariff] = 0
        return True, "OK"
    try:
        dev = make_instrument(port, slave, baud, PARITY_MAP[parity])
        try:
            # Шаг 1: Запись ключа разрешения программирования
            dev.write_register(REG_EN_PROG, 0x5AA5, functioncode=6)
            time.sleep(0.1)

            # Шаг 2: Запись значения сброса в регистр B000
            dev.write_register(REG_ENERGY_CLEAR, 23041, functioncode=6)
            time.sleep(0.2)

            return True, "OK"
        finally:
            dev.serial.close()
    except Exception as e:
        return False, str(e)


def read_device_settings_params(port, slave, baud, parity, device_type):
    """Чтение параметров настроек прибора."""
    try:
        dev = make_instrument(port, slave, baud, PARITY_MAP[parity])
        try:
            # Максимальный ток канала А (0xA007)
            max_i_a_regs = dev.read_registers(0xA007, 2, functioncode=3)
            max_i_a_raw = (max_i_a_regs[0] << 16) | max_i_a_regs[1]
            max_i_a = max_i_a_raw * 0.01

            # Максимальный ток канала B (0xA009)
            max_i_b = None
            if device_type == "dual":
                max_i_b_regs = dev.read_registers(0xA009, 2, functioncode=3)
                max_i_b_raw = (max_i_b_regs[0] << 16) | max_i_b_regs[1]
                max_i_b = max_i_b_raw * 0.01

            # Порог чувствительности напряжения (0xA00D)
            sens_v_reg = dev.read_register(0xA00D, functioncode=3)
            sens_v = sens_v_reg / 100

            # Порог чувствительности тока (0xA00E)
            sens_i_reg = dev.read_register(0xA00E, functioncode=3)
            sens_i = sens_i_reg / 100

            # Отображение десятичных знаков (0xA011)
            decimal_places = dev.read_register(0xA011, functioncode=3)

            result = {
                "max_current_a": max_i_a,
                "sens_voltage": sens_v,
                "sens_current": sens_i,
                "decimal_places": decimal_places
            }
            
            if device_type == "dual":
                result["max_current_b"] = max_i_b

            voltage_addresses = (
                (("nom_voltage_a", 0x2048), ("nom_voltage_b", 0x204A))
                if device_type == "dual" else (("nom_voltage_a", 0x001A),)
            )
            for field, address in voltage_addresses:
                try:
                    high, low = dev.read_registers(address, 2, functioncode=3)
                except minimalmodbus.ModbusException:
                    continue
                result[field] = ((high << 16) | low) / 100

            # Постоянная импульсного выхода первого канала, U32.
            pulse_regs = dev.read_registers(
                REG_PULSE_CONSTANT_CH1,
                2,
                functioncode=3,
            )
            result["pulse_constant_ch1"] = (
                (pulse_regs[0] << 16) | pulse_regs[1]
            )

            # Второй канал читаем только у двухканального прибора.
            if device_type == "dual":
                pulse_regs = dev.read_registers(
                    REG_PULSE_CONSTANT_CH2,
                    2,
                    functioncode=3,
                )
                result["pulse_constant_ch2"] = (
                    (pulse_regs[0] << 16) | pulse_regs[1]
                )

            try:
                result["sign_word"] = dev.read_register(0xA00B, functioncode=3)
            except minimalmodbus.ModbusException:
                result["sign_word"] = None

            return True, result
        finally:
            dev.serial.close()
    except Exception as e:
        return False, str(e)


def _read_device_info_string(dev, address, register_count=DEVICE_INFO_REGISTER_COUNT):
    registers = dev.read_registers(address, register_count, functioncode=3)
    data = b"".join(register.to_bytes(2, "big") for register in registers)
    return "".join(chr(byte) for byte in data.split(b"\x00", 1)[0] if 32 <= byte < 127).rstrip()


def read_device_service_info(port, slave, baud, parity):
    """Читает служебные поля Modbus и отдельный номер DL/T 645."""
    values = {}
    try:
        dev = make_instrument(port, slave, baud, PARITY_MAP[parity])
        try:
            for field, address, count in (
                ("technical_model", 0xAB80, 16),
                ("firmware_version", 0xAB90, 8),
                ("firmware_build_date", 0xABA0, 8),
                ("protocol_version", 0xABA8, 8),
                ("device_tag", 0xABF0, 16),
            ):
                try:
                    values[field] = _read_device_info_string(dev, address, count)
                except (OSError, minimalmodbus.ModbusException):
                    continue
            if not isinstance(port, VirtualMeter):
                number = _read_meter_number(dev, port)
                values["dlt_serial_number"] = number
                values["dlt_channel_a_number"] = number
                if number:
                    try:
                        values["dlt_channel_b_number"] = dlt645.verify_second_channel(dev, number)
                    except (OSError, ValueError, minimalmodbus.ModbusException):
                        pass
                    try:
                        page = dlt645.read_active_tariff_page(dev, number)
                        values["dlt_active_tariff_page"] = page
                        switch_time = dlt645.read_tariff_switch_time(dev, number)
                        values["dlt_switch_time"] = switch_time.hex()
                        values["dlt_switch_time_display"] = dlt645.format_tariff_switch_time(switch_time)
                    except (OSError, ValueError, minimalmodbus.ModbusException):
                        pass
            else:
                values.update(port.service_info())
                values["dlt_switch_time"] = values.get("dlt_switch_time_display") or "0000000000"
                values["dlt_serial_number"] = port.dlt_serial_number
        finally:
            dev.serial.close()
    except (OSError, minimalmodbus.ModbusException):
        pass
    return values


def schedule_device_first_tariff_page(port, slave, baud, parity, expected_switch_time):
    """Schedule page 2 -> page 1 on the selected physical meter."""
    if isinstance(port, VirtualMeter):
        if port.service_info().get("dlt_active_tariff_page") != 2 or port.pending_page_switch:
            raise ValueError("Tariff page 2 is no longer active")
        target = port.current_time().replace(second=0, microsecond=0) + datetime.timedelta(minutes=2)
        port.pending_page_switch = target
        port.dlt_service["dlt_switch_time_display"] = target.strftime("%Y-%m-%d %H:%M")
        return target
    dev = make_instrument(port, slave, baud, PARITY_MAP[parity])
    try:
        number = _read_meter_number(dev, port)
        if not number:
            raise ValueError("DL/T meter number is unavailable")
        return dlt645.schedule_first_tariff_page(
            dev, number, bytes.fromhex(expected_switch_time)
        )
    finally:
        dev.serial.close()


_selected_meter_numbers = {}


def select_meter_number(port, slave, baud, parity, number=None):
    """Select and verify the independent DL/T 645 meter number."""
    key = str(port).upper()
    _selected_meter_numbers[key] = None
    dev = None
    try:
        dev = make_instrument(port, slave, baud, PARITY_MAP[parity])
        if number is None:
            number = dlt645.read_address(dev)
        verified = dlt645.verify_address(dev, number)
        _selected_meter_numbers[key] = verified
        return True, verified
    except Exception as error:
        return False, str(error)
    finally:
        if dev is not None:
            dev.serial.close()


def _read_meter_number(dev, port):
    key = str(port).upper()
    try:
        if not _selected_meter_numbers.get(key):
            _selected_meter_numbers[key] = dlt645.read_address(dev)
        number = _selected_meter_numbers[key]
        return dlt645.verify_address(dev, number) if number else ""
    except (OSError, ValueError, minimalmodbus.ModbusException):
        _selected_meter_numbers.pop(key, None)
        try:
            number = dlt645.read_address(dev)
            _selected_meter_numbers[key] = dlt645.verify_address(dev, number)
            return number
        except (OSError, ValueError, minimalmodbus.ModbusException):
            return ""


def read_device_monthly_archive(
    port, slave, baud, parity, energy_type, channel="a"
):
    """Читает месячный архив выбранного канала."""

    if isinstance(port, VirtualMeter):
        archive = port.archives.get((channel, energy_type))
        return (True, archive) if archive is not None else (False, "Архив отсутствует в выгрузке.")

    dev = None

    try:
        success, result = read_device_time(
            port, slave, baud, parity
        )

        if not success:
            return False, result

        meter_time = datetime.datetime.strptime(
            result["formatted"], "%Y-%m-%d %H:%M:%S"
        )

        dev = make_instrument(
            port, slave, baud, PARITY_MAP[parity]
        )

        address = _read_meter_number(dev, port)

        if not address:
            return False, "Не удалось прочитать адрес DL/T 645."

        if channel == "b":
            address = dlt645.verify_second_channel(dev, address)

        archive = dlt645.get_monthly_archive(
            dev, address, energy_type, meter_time
        )

        return True, archive

    except Exception as error:
        return False, str(error)

    finally:
        if dev is not None:
            dev.serial.close()


def read_device_contract_dates(port, slave, baud, parity, device_type):
    """Reads the contract day/hour for each meter channel without reading archives."""
    if isinstance(port, VirtualMeter):
        return {
            channel: {"contract_day": date["Контрактный день"], "contract_hour": date["Контрактный час"]}
            for channel, date in port.contract_dates.items()
            if date.get("Контрактный день") is not None and date.get("Контрактный час") is not None
        }

    dev = None
    result = {}
    try:
        dev = make_instrument(port, slave, baud, PARITY_MAP[parity])
        number = _read_meter_number(dev, port)
        if not number:
            return result

        channels = ("A", "B") if device_type == "dual" else ("A",)
        for channel in channels:
            try:
                address = number if channel == "A" else dlt645.verify_second_channel(dev, number)
                day, hour = dlt645.read_contract_date(dev, address)
                result[channel] = {"contract_day": day, "contract_hour": hour}
            except (OSError, ValueError, minimalmodbus.ModbusException):
                result[channel] = None
        return result
    except (OSError, ValueError, minimalmodbus.ModbusException):
        return result
    finally:
        if dev is not None:
            dev.serial.close()


def change_device_contract_date(
    port, slave, baud, parity, day, hour, channel="a"
):
    """Changes the archive calculation date without clearing energy or archives."""

    if not 1 <= day <= DLT_CONTRACT_DAY_MAX or not 0 <= hour <= 23:
        return False, "Некорректный контрактный день или час."

    if isinstance(port, VirtualMeter):
        if channel not in ("a", "b") or (channel == "b" and port.device_type != "dual"):
            return False, "Недоступный канал."
        dates = dlt645.get_archive_dates(port.current_time(), day, hour)
        port.contract_dates[channel.upper()] = {"Контрактный день": day, "Контрактный час": hour}
        for (key, _), archive in port.archives.items():
            if key == channel:
                archive.update(contract_day=day, contract_hour=hour)
                for record in archive["records"]:
                    record["date"] = dates[record["position"]]
        return True, "OK"

    dev = None

    try:
        dev = make_instrument(
            port, slave, baud, PARITY_MAP[parity]
        )

        address = _read_meter_number(dev, port)

        if not address:
            return False, "Не удалось прочитать адрес DL/T 645."

        if channel == "b":
            address = dlt645.verify_second_channel(dev, address)

        current_date = dlt645.read_contract_date(dev, address)

        if current_date == (day, hour):
            return True, "Расчётная дата уже установлена."

        dlt645.write_contract_date(dev, address, day, hour)
        return True, "Расчётная дата изменена. Накопленная энергия и существующие архивы сохранены."

    except Exception as error:
        return False, str(error)

    finally:
        if dev is not None:
            dev.serial.close()


def _write_meter_number(port, slave, baud, parity, number):
    if isinstance(port, VirtualMeter):
        valid, number = validate_meter_serial_number(number)
        if not valid:
            return False, number
        if number in ("000000000000", "999999999999"):
            return False, "Зарезервированный номер DL/T."
        port.dlt_serial_number = number
        port.dlt_service["dlt_channel_a_number"] = number
        if port.device_type == "dual":
            port.dlt_service["dlt_channel_b_number"] = f"{int(number) + 1:012d}"
        return True, "OK"
    key = str(port).upper()
    dev = None
    try:
        dev = make_instrument(port, slave, baud, PARITY_MAP[parity])
        old = _selected_meter_numbers.get(key)
        if not old:
            return False, "Meter number has not been verified"
        dlt645.write_point_to_point_address(dev, old, number)
        _selected_meter_numbers[key] = number
        return True, "OK"
    except Exception as error:
        return False, str(error)
    finally:
        if dev is not None:
            dev.serial.close()


def read_device_info(port, slave, baud, parity):
    """Чтение информации о приборе."""
    try:
        dev = make_instrument(port, slave, baud, PARITY_MAP[parity])
        try:
            # Читаем до 16 байт для каждого поля
            serial_number = _read_device_info_string(dev, 0xABB0)
            manufacturer = _read_device_info_string(dev, 0xABB8)
            meter_type = _read_device_info_string(dev, 0xABC0)
            sw_version = _read_device_info_string(dev, 0xABC8)
            release_date = _read_device_info_string(dev, 0xABD0)
            
            return True, {
                "serial_number": serial_number,
                "manufacturer": manufacturer,
                "meter_type": meter_type,
                "sw_version": sw_version,
                "release_date": release_date
            }
        finally:
            dev.serial.close()
    except Exception as e:
        return False, str(e)


def write_device_info_field(port, slave, baud, parity, field, value):
    if field == "dlt_serial_number":
        return _write_meter_number(port, slave, baud, parity, value)
    return _write_legacy_info_field(port, slave, baud, parity, field, value)


def _write_legacy_info_field(port, slave, baud, parity, field, value):
    """Записывает информационное поле и проверяет результат."""
    if field not in DEVICE_INFO_REGISTERS:
        return False, "Неизвестное информационное поле."

    if not isinstance(value, str):
        return False, "Значение должно быть строкой."

    text = value.strip()

    if field == "serial_number":
        valid, result = validate_meter_serial_number(text)
        if not valid:
            return False, result
        text = result

    # Разрешаем только печатные ASCII-символы.
    if not text or any(not 32 <= ord(char) <= 126 for char in text):
        return False, "Введите непустое значение латиницей, цифрами и знаками ASCII."

    byte_count = DEVICE_INFO_REGISTER_COUNT * 2
    if len(text) > byte_count:
        return False, f"Допускается не более {byte_count} символов."

    # Заполняем остаток поля нулями, убирая хвост прежней строки.
    data = text.encode("ascii").ljust(byte_count, b"\x00")
    registers = [
        int.from_bytes(data[index:index + 2], "big")
        for index in range(0, byte_count, 2)
    ]
    address = DEVICE_INFO_REGISTERS[field]
    dev = None

    try:
        dev = make_instrument(port, slave, baud, PARITY_MAP[parity])

        dev.write_register(REG_EN_PROG, 0x5AA5, functioncode=6)
        time.sleep(0.2)

        dev.write_registers(address, registers)
        time.sleep(0.2)

        actual_registers = dev.read_registers(
            address,
            DEVICE_INFO_REGISTER_COUNT,
            functioncode=3,
        )
        actual_data = b"".join(
            register.to_bytes(2, "big")
            for register in actual_registers
        )
        actual_text = actual_data.split(b"\x00", 1)[0].decode("ascii").rstrip()

        if actual_text != text:
            return False, (
                f"Проверка записи: ожидалось '{text}', "
                f"прибор вернул '{actual_text}'."
            )

        return True, "OK"

    except Exception as error:
        return False, str(error)

    finally:
        if dev is not None:
            try:
                dev.serial.close()
            except Exception:
                pass


def autofill_device_info(
    port, slave, baud, parity, serial_number, scanned_at=None
):
    """Синхронизирует часы и заполняет информацию по номеру прибора."""
    if serial_number is None:
        if isinstance(port, VirtualMeter):
            serial_number = port.dlt_serial_number
            if not serial_number:
                return False, "В выгрузке отсутствует номер DL/T."
        else:
            selected = _selected_meter_numbers.get(str(port).upper())
            success, result = select_meter_number(port, slave, baud, parity, selected)
            if not success:
                return False, "Не удалось прочитать номер DL/T: " + str(result)
            serial_number = result
    valid, result = validate_scanned_serial_number(serial_number)
    if not valid:
        return False, result

    number = result

    try:
        # Фиксируем дату принятого сканирования до начала записи.
        if scanned_at is None:
            scanned_at = datetime.datetime.now()

        fields = (
            ("serial_number", number),
            ("manufacturer", DEVICE_INFO_AUTOFILL_DEFAULTS["manufacturer"]),
            ("meter_type", DEVICE_INFO_AUTOFILL_DEFAULTS["meter_type"]),
            ("sw_version", DEVICE_INFO_AUTOFILL_DEFAULTS["sw_version"]),
            (
                "release_date",
                scanned_at.strftime(DEVICE_INFO_AUTOFILL_DATE_FORMAT),
            ),
        )

        # Проверяем все подготовленные значения до обращения к прибору.
        max_length = DEVICE_INFO_REGISTER_COUNT * 2
        for field, value in fields:
            if (
                not isinstance(value, str)
                or not value
                or len(value) > max_length
                or any(not 32 <= ord(char) <= 126 for char in value)
            ):
                return False, f"Некорректное значение поля: {field}."

        # Синхронизация выполняется без отдельных окон интерфейса.
        success, result = sync_device_with_pc_time(
            port, slave, baud, parity,
        )
        if not success:
            return False, (
                "Автозаполнение остановлено на синхронизации часов: "
                + str(result)
            )

        # Каждая функция записи сама проверяет результат чтением.
        for field, value in fields:
            success, result = write_device_info_field(
                port, slave, baud, parity, field, value,
            )
            if not success:
                return False, (
                    f"Не удалось записать поле {field}: {result}. "
                    "Автозаполнение выполнено не полностью."
                )

        success, info = read_device_info(port, slave, baud, parity)
        if not success:
            return False, (
                "Поля записаны, но прочитать информацию о приборе "
                "не удалось: " + str(info)
            )

        return True, info

    except Exception as error:
        return False, "Автозаполнение прервано: " + str(error)


def write_max_current(port, slave, baud, parity, channel, value):
    """Записывает максимальный ток выбранного канала."""
    dev = None

    try:
        addr = 0xA007 if channel == "a" else 0xA009
        raw_value = int(value / 0.01)

        dev = make_instrument(port, slave, baud, PARITY_MAP[parity])

        dev.write_register(0xA000, 0x5AA5, functioncode=6)
        time.sleep(0.2)

        dev.write_registers(
            addr,
            [
                (raw_value >> 16) & 0xFFFF,
                raw_value & 0xFFFF,
            ],
        )
        time.sleep(0.2)

        return True, "OK"

    except Exception as error:
        return False, str(error)

    finally:
        if dev is not None:
            try:
                dev.serial.close()
            except Exception:
                pass


def write_pulse_constant(port, slave, baud, parity, channel, value):
    """Записывает и проверяет постоянную импульсного выхода."""
    if channel not in ("a", "b"):
        return False, "Неизвестный канал."

    if not isinstance(value, int) or value not in PULSE_CONSTANT_VALUES:
        return False, "Недопустимое значение постоянной импульсного выхода."

    address = (
        REG_PULSE_CONSTANT_CH1
        if channel == "a"
        else REG_PULSE_CONSTANT_CH2
    )

    dev = None

    try:
        dev = make_instrument(port, slave, baud, PARITY_MAP[parity])

        # Разрешаем программирование, как при записи других настроек.
        dev.write_register(REG_EN_PROG, 0x5AA5, functioncode=6)
        time.sleep(0.2)

        # U32: сначала старшие 16 бит, затем младшие.
        dev.write_registers(
            address,
            [(value >> 16) & 0xFFFF, value & 0xFFFF],
        )
        time.sleep(0.2)

        # Проверяем, что прибор действительно сохранил значение.
        registers = dev.read_registers(address, 2, functioncode=3)
        actual_value = (registers[0] << 16) | registers[1]

        if actual_value != value:
            return False, (
                f"Проверка записи: ожидалось {value}, "
                f"прибор вернул {actual_value}."
            )

        return True, "OK"

    except Exception as error:
        return False, str(error)

    finally:
        if dev is not None:
            try:
                dev.serial.close()
            except Exception:
                pass


def write_sensitivity_voltage(port, slave, baud, parity, value):
    """Записывает порог чувствительности напряжения."""
    dev = None

    try:
        raw_value = round(value * 100)

        dev = make_instrument(port, slave, baud, PARITY_MAP[parity])

        dev.write_register(0xA000, 0x5AA5, functioncode=6)
        time.sleep(0.2)

        dev.write_register(0xA00D, raw_value, functioncode=6)
        time.sleep(0.2)

        return True, "OK"

    except Exception as error:
        return False, str(error)

    finally:
        if dev is not None:
            try:
                dev.serial.close()
            except Exception:
                pass


def write_sensitivity_current(port, slave, baud, parity, value):
    """Записывает порог чувствительности тока."""
    dev = None

    try:
        raw_value = round(value * 100)

        dev = make_instrument(port, slave, baud, PARITY_MAP[parity])

        dev.write_register(0xA000, 0x5AA5, functioncode=6)
        time.sleep(0.2)

        dev.write_register(0xA00E, raw_value, functioncode=6)
        time.sleep(0.2)

        return True, "OK"

    except Exception as error:
        return False, str(error)

    finally:
        if dev is not None:
            try:
                dev.serial.close()
            except Exception:
                pass


def write_measurement_sign(port, slave, baud, parity, bit, unsigned):
    """Update one sign bit while preserving the other register bits."""
    if bit not in (0, 1):
        return False, "Invalid sign bit"
    dev = None
    try:
        dev = make_instrument(port, slave, baud, PARITY_MAP[parity])
        previous = dev.read_register(0xA00B, functioncode=3)
        mask = 1 << bit
        value = previous | mask if unsigned else previous & ~mask
        if value != previous:
            dev.write_register(REG_EN_PROG, 0x5AA5, functioncode=6)
            time.sleep(0.2)
            dev.write_register(0xA00B, value, functioncode=6)
            time.sleep(0.2)
        actual = dev.read_register(0xA00B, functioncode=3)
        if actual != value:
            return False, "Modbus register 0xA00B verification failed"
        return True, actual
    except Exception as error:
        return False, str(error)
    finally:
        if dev is not None:
            dev.serial.close()


def write_decimal_places(port, slave, baud, parity, value):
    """Записывает количество знаков после запятой для энергии."""
    if value not in ENERGY_DECIMAL_PLACES:
        return False, (
            "Unsupported number of energy decimal places. "
            "Supported values: 0, 2 or 3."
        )

    dev = None

    try:
        dev = make_instrument(port, slave, baud, PARITY_MAP[parity])

        dev.write_register(0xA000, 0x5AA5, functioncode=6)
        time.sleep(0.2)

        dev.write_register(0xA011, value, functioncode=6)
        time.sleep(0.2)

        return True, "OK"

    except Exception as error:
        return False, str(error)

    finally:
        if dev is not None:
            try:
                dev.serial.close()
            except Exception:
                pass


def read_device_export(port, slave, baud, parity, device_type, *, on_archive=None):
    """Собирает данные счётчика для выгрузки без записи регистров."""
    connection = (port, slave, baud, parity)
    read_parameters = read_device_parameters_dual if device_type == "dual" else read_device_parameters
    readings = {}
    for key, reader, arguments in (
        ("дата и время", read_device_time, connection),
        ("сведения о приборе", read_device_info, connection),
        ("настройки прибора", read_device_settings_params, (*connection, device_type)),
        ("номинальные параметры", read_parameters, connection),
    ):
        success, result = reader(*arguments)
        if not success:
            raise ValueError(f"Не удалось прочитать «{key}»: {result}")
        readings[key] = result

    dev = make_instrument(port, slave, baud, PARITY_MAP[parity])
    try:
        service_info = {
            name: _read_device_info_string(dev, address, register_count) or None
            for name, address, register_count in (
                ("Тех. версия ПО", 0xAB90, 8),
                ("Дата компиляции тех. ПО", 0xABA0, 8),
                ("Тех. версия протокола", 0xABA8, 8),
                ("Тег прибора", 0xABF0, 16),
                ("Тех. модель счётчика", 0xAB80, 16),
            )
        }
        sign_word = dev.read_register(0xA00B, functioncode=3)
        tariff_count = dev.read_register(REG_TARIFF_PERIOD_COUNT, functioncode=3)
        tariff_registers = dev.read_registers(
            REG_TARIFF_SCHEDULE_START, TARIFF_SCHEDULE_RECORD_COUNT * 2, functioncode=3
        )
        if isinstance(port, VirtualMeter):
            dlt_number = port.dlt_serial_number
            contract_dates = port.contract_dates.copy()
        else:
            dlt_number = _read_meter_number(dev, port)
            contract_dates = {}
            if dlt_number:
                for channel in ("A", "B") if device_type == "dual" else ("A",):
                    try:
                        address = dlt_number if channel == "A" else dlt645.verify_second_channel(dev, dlt_number)
                        day, hour = dlt645.read_contract_date(dev, address)
                        contract_dates[channel] = {"Контрактный день": day, "Контрактный час": hour}
                    except (OSError, ValueError, minimalmodbus.ModbusException):
                        contract_dates[channel] = {"Контрактный день": None, "Контрактный час": None}
    finally:
        dev.serial.close()

    clock = readings["дата и время"]["formatted"]
    info = readings["сведения о приборе"]
    settings = readings["настройки прибора"]
    params = readings["номинальные параметры"]

    measurements = {}
    tariff_energy = read_tariff_energy(*connection, device_type, include_total=True)
    dlt_service = read_device_service_info(*connection)
    archive_data = {}
    channels = {}
    for letter, key, index in (("A", "a", 1), ("B", "b", 2)):
        if index == 2 and device_type != "dual":
            break
        channel_params = params[f"ch{index}"] if device_type == "dual" else params
        measurements[f"ch{index}"] = {
            field: channel_params[field]
            for field in ("voltage", "current", "power", "energy_abs", "energy_pos", "energy_neg")
        }
        if isinstance(port, VirtualMeter) and f"ch{index}" not in port.measurements:
            measurements.pop(f"ch{index}")
        archives = {}
        for direction, kind in enumerate(("energy_pos", "energy_neg"), start=1):
            if on_archive is not None:
                on_archive((index - 1) * 2 + direction)
            success, result = read_device_monthly_archive(*connection, kind, key)
            if success:
                archives[kind] = {
                    **result,
                    "records": [
                        {**record, "date": record["date"].isoformat()}
                        for record in result["records"]
                    ],
                }
        if archives:
            archive_data[key] = archives
        channels[letter] = {
            "Максимальный ток, А": settings[f"max_current_{key}"],
            "Номинальное напряжение, В": channel_params["nom_voltage"],
            "Постоянная импульсного выхода, имп/кВт·ч": settings[f"pulse_constant_ch{index}"],
        }

    tariff = {"Количество тарифных периодов": tariff_count, "Исходные регистры": tariff_registers}
    try:
        periods = parse_tariff_schedule_registers(tariff_registers)
        tariff["Периоды"] = [
            {"Начало": f"{hour:02d}:{minute:02d}", "Тариф": number}
            for hour, minute, number in periods
        ]
        tariff["Текущий тариф"] = get_tariff_at_time(periods, datetime.datetime.fromisoformat(clock))
    except ValueError as error:
        tariff["Ошибка расшифровки"] = str(error)

    return {
        "Версия формата": 2,
        "Подключение": {"Адрес Modbus": slave, "Скорость, бит/с": baud, "Чётность": parity},
        "Сведения о приборе": {
            "Серийный номер": info["serial_number"] or None,
            "Производитель": info["manufacturer"] or None,
            "Тип счётчика": info["meter_type"] or None,
            "Версия метрологического ПО": info["sw_version"] or None,
            "Дата": info.get("release_date") or None,
        },
        "Дата и время счётчика": clock,
        "День недели": readings["дата и время"]["data"].get("weekday"),
        "Настройки прибора": {
            "Число каналов": 2 if device_type == "dual" else 1,
            "Каналы": channels,
            "Единица порогов": "%",
            "Порог чувствительности напряжения, %": settings["sens_voltage"],
            "Порог чувствительности тока, %": settings["sens_current"],
            "Десятичные знаки энергии на дисплее": settings["decimal_places"],
        },
        "Тарифное расписание": tariff,
        "Сервисное инфо": service_info,
        "Текущие показания": measurements,
        "Энергия по тарифам": tariff_energy,
        "Месячные архивы": archive_data,
        "Регистры DL/T 645": {
            "Серийный номер": dlt_number or None,
            "Расчётные даты": contract_dates,
            "Серийный номер канала А": dlt_service.get("dlt_channel_a_number"),
            "Серийный номер канала Б": dlt_service.get("dlt_channel_b_number") if device_type == "dual" else None,
            "Активная страница": dlt_service.get("dlt_active_tariff_page"),
            "Время переключения": dlt_service.get("dlt_switch_time_display"),
        },
        "Дополнительные регистры": {
            "Знак действительных значений": {
                "Слово регистра": sign_word,
                "Напряжение со знаком": not bool(sign_word & 0x01),
                "Ток со знаком": not bool(sign_word & 0x02),
            },
        },
    }


def build_tariff_schedule_registers(periods):
    """Формирует 28 регистров для записи тарифного расписания.

    Каждый период задаётся кортежем:
    (час начала, минута начала, номер тарифа).

    Прибор всегда ожидает 14 записей. Если реальных периодов меньше,
    последняя запись повторяется до полного массива.
    """
    if not 1 <= len(periods) <= TARIFF_SCHEDULE_RECORD_COUNT:
        raise ValueError(
            "Количество тарифных периодов должно быть от 1 до 14."
        )

    registers = []
    previous_minutes = -1

    for index, (hour, minute, tariff_number) in enumerate(periods):
        if not 0 <= hour <= 23:
            raise ValueError(
                f"Некорректный час в периоде {index + 1}: {hour}"
            )

        if not 0 <= minute <= 59:
            raise ValueError(
                f"Некорректная минута в периоде {index + 1}: {minute}"
            )

        if not TARIFF_NUMBER_MIN <= tariff_number <= TARIFF_NUMBER_MAX:
            raise ValueError(
                f"Номер тарифа в периоде {index + 1} должен быть "
                f"от {TARIFF_NUMBER_MIN} до {TARIFF_NUMBER_MAX}."
            )

        start_minutes = hour * 60 + minute

        if index == 0 and start_minutes != 0:
            raise ValueError(
                "Первый тарифный период должен начинаться в 00:00."
            )

        if start_minutes <= previous_minutes:
            raise ValueError(
                "Время начала периодов должно строго возрастать."
            )

        time_word = (
            int_to_bcd(hour) << 8
        ) | int_to_bcd(minute)

        registers.extend([
            time_word,
            tariff_number,
        ])

        previous_minutes = start_minutes

    last_record = registers[-2:]

    while len(registers) < TARIFF_SCHEDULE_RECORD_COUNT * 2:
        registers.extend(last_record)

    return registers


def write_tariff_schedule(port, slave, baud, parity, periods):
    """Записывает и проверяет тарифное расписание и количество периодов."""
    device = None

    try:
        registers = build_tariff_schedule_registers(periods)

        device = make_instrument(
            port,
            slave,
            baud,
            PARITY_MAP[parity],
        )

        # Разблокировка программирования: A000 = 0x5AA5.
        device.write_register(
            REG_EN_PROG,
            0x5AA5,
            functioncode=6,
        )

        time.sleep(0.1)

        # Функция Modbus 16: 28 регистров, A013–A02E.
        device.write_registers(
            REG_TARIFF_SCHEDULE_START,
            registers,
        )

        time.sleep(0.2)

        written_registers = device.read_registers(
            REG_TARIFF_SCHEDULE_START,
            len(registers),
            functioncode=3,
        )

        if written_registers != registers:
            return (
                False,
                "Счётчик вернул данные, отличающиеся от отправленного "
                "тарифного расписания.",
            )

        device.write_register(
            REG_TARIFF_PERIOD_COUNT,
            TARIFF_SCHEDULE_RECORD_COUNT,
            functioncode=6,
        )
        time.sleep(0.2)

        written_count = device.read_register(
            REG_TARIFF_PERIOD_COUNT,
            functioncode=3,
        )
        if written_count != TARIFF_SCHEDULE_RECORD_COUNT:
            return False, "Счётчик не подтвердил запись 14 тарифных периодов."

        return True, "Тарифное расписание записано и проверено."

    except Exception as error:
        return False, str(error)

    finally:
        if device is not None:
            try:
                device.serial.close()
            except Exception:
                pass


def parse_tariff_schedule_registers(registers):
    """Преобразует 28 регистров счётчика в список тарифных периодов."""
    expected_length = TARIFF_SCHEDULE_RECORD_COUNT * 2

    if len(registers) != expected_length:
        raise ValueError(
            f"Ожидалось {expected_length} регистров, "
            f"получено {len(registers)}."
        )

    periods = []
    previous_start_minutes = -1

    for index in range(TARIFF_SCHEDULE_RECORD_COUNT):
        time_word = registers[index * 2]
        tariff_number = registers[index * 2 + 1]

        # Пустые регистры означают не настроенное расписание.
        if time_word == 0 and tariff_number == 0:
            continue

        hour = bcd_to_int((time_word >> 8) & 0xFF)
        minute = bcd_to_int(time_word & 0xFF)

        if not 0 <= hour <= 23 or not 0 <= minute <= 59:
            raise ValueError(
                f"Некорректное время в записи {index + 1}."
            )

        if not TARIFF_NUMBER_MIN <= tariff_number <= TARIFF_NUMBER_MAX:
            raise ValueError(
                f"Некорректный тариф в записи {index + 1}: "
                f"{tariff_number}"
            )

        start_minutes = hour * 60 + minute
        period = (hour, minute, tariff_number)

        # Повтор последней записи — техническое заполнение до 14 строк.
        if periods and start_minutes == previous_start_minutes:
            if period != periods[-1]:
                raise ValueError(
                    "Повторяющиеся периоды содержат разные тарифы."
                )

            continue

        if start_minutes <= previous_start_minutes:
            raise ValueError(
                "Время начала периодов должно строго возрастать."
            )

        periods.append(period)
        previous_start_minutes = start_minutes

    return periods


def get_tariff_at_time(periods, meter_time):
    """Возвращает номер тарифа по суточному расписанию."""
    if not periods or meter_time is None:
        return None

    current_minute = meter_time.hour * 60 + meter_time.minute

    for hour, minute, tariff in reversed(periods):
        if hour * 60 + minute <= current_minute:
            return tariff

    return periods[-1][2]


def read_tariff_schedule(port, slave, baud, parity):
    """Читает и расшифровывает тарифное расписание счётчика."""
    device = None

    try:
        device = make_instrument(
            port,
            slave,
            baud,
            PARITY_MAP[parity],
        )

        registers = device.read_registers(
            REG_TARIFF_SCHEDULE_START,
            TARIFF_SCHEDULE_RECORD_COUNT * 2,
            functioncode=3,
        )

        return True, parse_tariff_schedule_registers(registers)

    except Exception as error:
        return False, str(error)

    finally:
        if device is not None:
            try:
                device.serial.close()
            except Exception:
                pass
