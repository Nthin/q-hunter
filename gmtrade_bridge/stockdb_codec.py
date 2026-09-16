"""StockDB HTTP 返回体的解码器（纯标准库 MessagePack 子集）。

## 为什么需要它

`stockdb.exe` 的 HTTP 接口**默认返回 MessagePack**：

```text
GET http://127.0.0.1:7899/?cmd=vals&t=日k&k1=key:600633&k2=fwd:20260701,20260710
Content-Type: application/x-msgpack
```

加 `json=1` 查询参数才会返回 JSON（`Content-Type: application/json; charset=utf-8`）。
官方示例 `调用方式/http/http_api.py` 直接用 `z.json()` 解析，说明**历史上默认返回过 JSON**，
上游某次变更把默认编码改成了 MessagePack，导致按 JSON 解析的调用方全部静默失效
（bridge 表现为 502 `stockdb returned non-json payload`）。

bridge 的主路径固定请求 `json=1`，本模块只作为**兜底解析器**：当上游再次切换默认编码、
或 `json=1` 参数失效时，仍能解出结构化数据，而不是整条补源链路直接报错。
因此这里只求正确与可诊断，不追求极致性能（大响应走 JSON 主路径）。

## 支持的编码

nil / bool / 正负 fixint / uint8-64 / int8-64 / float32 / float64 /
fixstr / str8-32 / bin8-32 / fixarray / array16 / array32 / fixmap / map16 / map32 /
fixext1-16 / ext8-32（ext 原样保留为 :class:`ExtType`）。

字符串按 UTF-8 解码（StockDB 的 `name` 字段实测为 UTF-8，不是 GBK）。
"""

from __future__ import annotations

import struct
from typing import Any, NamedTuple

__all__ = ["ExtType", "StockDbCodecError", "loads", "loads_stream"]


class StockDbCodecError(ValueError):
    """MessagePack 返回体无法解码。"""


class ExtType(NamedTuple):
    """MessagePack ext 类型：原样保留 type code 与 payload，避免静默丢数据。"""

    code: int
    data: bytes


_STRUCT_U8 = struct.Struct(">B")
_STRUCT_U16 = struct.Struct(">H")
_STRUCT_U32 = struct.Struct(">I")
_STRUCT_U64 = struct.Struct(">Q")
_STRUCT_I8 = struct.Struct(">b")
_STRUCT_I16 = struct.Struct(">h")
_STRUCT_I32 = struct.Struct(">i")
_STRUCT_I64 = struct.Struct(">q")
_STRUCT_F32 = struct.Struct(">f")
_STRUCT_F64 = struct.Struct(">d")

_MISSING_HEAD = 32


class _Decoder:
    """基于游标的下标解码器；容器嵌套深度与 StockDB 结构一致（array -> map -> 标量）。"""

    __slots__ = ("data", "pos", "size")

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.pos = 0
        self.size = len(data)

    # ---------------------------------------------------------------- 基础读取

    def _take(self, count: int) -> bytes:
        end = self.pos + count
        if end > self.size:
            raise StockDbCodecError(
                f"msgpack truncated at offset {self.pos}: "
                f"need {count} byte(s), only {self.size - self.pos} left"
            )
        chunk = self.data[self.pos : end]
        self.pos = end
        return chunk

    def _number(self, spec: struct.Struct) -> int | float:
        return spec.unpack(self._take(spec.size))[0]

    def _length(self, size_bytes: int) -> int:
        spec = {1: _STRUCT_U8, 2: _STRUCT_U16, 4: _STRUCT_U32}[size_bytes]
        return int(self._number(spec))

    def _read_str(self, length: int) -> str:
        raw = self._take(length)
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise StockDbCodecError(
                f"msgpack str at offset {self.pos - length} is not valid utf-8: {exc}"
            ) from exc

    def _read_array(self, length: int) -> list[Any]:
        return [self.read_object() for _ in range(length)]

    def _read_map(self, length: int) -> dict[Any, Any]:
        result: dict[Any, Any] = {}
        for _ in range(length):
            key = self.read_object()
            if isinstance(key, (dict, list)):
                key = repr(key)
            result[key] = self.read_object()
        return result

    def _read_ext(self, length: int) -> ExtType:
        code = int(self._number(_STRUCT_I8))
        return ExtType(code=code, data=self._take(length))

    # ---------------------------------------------------------------- 主分派

    def read_object(self) -> Any:  # noqa: PLR0911 - 单字节分派表，逐分支返回最清晰
        head = self._take(1)[0]

        if head <= 0x7F:  # positive fixint
            return head
        if head >= 0xE0:  # negative fixint
            return head - 0x100
        if head <= 0x8F:  # fixmap
            return self._read_map(head & 0x0F)
        if head <= 0x9F:  # fixarray
            return self._read_array(head & 0x0F)
        if head <= 0xBF:  # fixstr
            return self._read_str(head & 0x1F)

        if head == 0xC0:
            return None
        if head == 0xC1:
            raise StockDbCodecError(
                f"msgpack 0xc1 is reserved (invalid) at offset {self.pos - 1}"
            )
        if head == 0xC2:
            return False
        if head == 0xC3:
            return True

        if head == 0xC4:
            return self._take(self._length(1))  # bin8
        if head == 0xC5:
            return self._take(self._length(2))  # bin16
        if head == 0xC6:
            return self._take(self._length(4))  # bin32

        if head == 0xC7:
            return self._read_ext(self._length(1))  # ext8
        if head == 0xC8:
            return self._read_ext(self._length(2))  # ext16
        if head == 0xC9:
            return self._read_ext(self._length(4))  # ext32

        if head == 0xCA:
            return self._number(_STRUCT_F32)
        if head == 0xCB:
            return self._number(_STRUCT_F64)

        if head == 0xCC:
            return self._number(_STRUCT_U8)
        if head == 0xCD:
            return self._number(_STRUCT_U16)
        if head == 0xCE:
            return self._number(_STRUCT_U32)
        if head == 0xCF:
            return self._number(_STRUCT_U64)

        if head == 0xD0:
            return self._number(_STRUCT_I8)
        if head == 0xD1:
            return self._number(_STRUCT_I16)
        if head == 0xD2:
            return self._number(_STRUCT_I32)
        if head == 0xD3:
            return self._number(_STRUCT_I64)

        if 0xD4 <= head <= 0xD8:  # fixext1/2/4/8/16
            return self._read_ext(1 << (head - 0xD4))

        if head == 0xD9:
            return self._read_str(self._length(1))
        if head == 0xDA:
            return self._read_str(self._length(2))
        if head == 0xDB:
            return self._read_str(self._length(4))

        if head == 0xDC:
            return self._read_array(self._length(2))
        if head == 0xDD:
            return self._read_array(self._length(4))

        if head == 0xDE:
            return self._read_map(self._length(2))
        if head == 0xDF:
            return self._read_map(self._length(4))

        raise StockDbCodecError(
            f"msgpack unknown head byte 0x{head:02X} at offset {self.pos - 1}"
        )


def loads(data: bytes | bytearray | memoryview, *, allow_trailing: bool = False) -> Any:
    """解码单个 MessagePack 对象。

    Args:
        data: 原始响应体。
        allow_trailing: 为 True 时允许对象后跟多余字节（多对象流场景）。

    Raises:
        StockDbCodecError: 数据不是合法 MessagePack，或存在未消费的尾部字节。
    """
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError(f"expected bytes-like, got {type(data).__name__}")
    raw = bytes(data)
    if not raw:
        raise StockDbCodecError("empty payload")
    decoder = _Decoder(raw)
    value = decoder.read_object()
    if not allow_trailing and decoder.pos != decoder.size:
        raise StockDbCodecError(
            f"msgpack trailing bytes: consumed {decoder.pos} of {decoder.size}"
        )
    return value


def loads_stream(data: bytes | bytearray | memoryview) -> list[Any]:
    """解码由多个连续 MessagePack 对象组成的响应体。"""
    raw = bytes(data)
    decoder = _Decoder(raw)
    values: list[Any] = []
    while decoder.pos < decoder.size:
        values.append(decoder.read_object())
    return values


def head_hex(data: bytes | bytearray | memoryview, limit: int = _MISSING_HEAD) -> str:
    """返回响应体开头的十六进制摘要，用于错误详情与现场比对。"""
    return bytes(data[:limit]).hex().upper()
