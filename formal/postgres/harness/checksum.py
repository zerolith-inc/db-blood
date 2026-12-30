"""Independent Castagnoli CRC for the persistent format probes."""


def crc32c(data):
    crc = 0xffffffff
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = crc >> 1 ^ (0x82f63b78 if crc & 1 else 0)
    return crc ^ 0xffffffff


if crc32c(b"123456789") != 0xe3069283:
    raise AssertionError("CRC32C known answer")
