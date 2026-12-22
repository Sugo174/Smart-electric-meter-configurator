"""DL/T 645-2007 framing and meter identification."""

from contextlib import contextmanager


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
