"""End the first partition of a raw GPT image earlier, without changing the volume."""

import struct
import sys
import zlib

path, blocks = sys.argv[1], int(sys.argv[2])
with open(path, "r+b") as f:
    data = bytearray(f.read())
    first = 512
    for header in (first, struct.unpack_from("<Q", data, first + 32)[0] * 512):
        table = struct.unpack_from("<Q", data, header + 72)[0] * 512
        count, size = struct.unpack_from("<II", data, header + 80)
        start = struct.unpack_from("<Q", data, table + 32)[0]
        struct.pack_into("<Q", data, table + 40, start + blocks - 1)
        crc = zlib.crc32(data[table : table + count * size])
        struct.pack_into("<I", data, header + 88, crc)
        struct.pack_into("<I", data, header + 16, 0)
        length = struct.unpack_from("<I", data, header + 12)[0]
        struct.pack_into(
            "<I", data, header + 16, zlib.crc32(data[header : header + length])
        )
    f.seek(0)
    f.write(data)
