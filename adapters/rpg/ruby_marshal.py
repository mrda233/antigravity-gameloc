"""
Pure-Python Ruby Marshal 4.8 lossless bidirectional codec for RPG Maker RGSS (.rvdata2 / .rvdata / .rxdata).

Zero third-party dependencies (Python 3 stdlib only).
Preserves:
- All Ruby classes (RPG::Map, RPG::Event, RPG::EventCommand, RPG::Item, etc.)
- UserDef binary blobs (Table, Tone, Color) byte-for-byte
- Object references (@) and Symbol references (;)
- String encoding IVARs (:E => true for UTF-8)
"""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

MARSHAL_MAJOR = 4
MARSHAL_MINOR = 8


@dataclass(frozen=True)
class RubySymbol:
    name: str

    def __repr__(self) -> str:
        return f":{self.name}"


@dataclass
class RubyString:
    """Ruby String with optional IVARs (typically {:E: True} for UTF-8)."""

    raw: bytes
    ivars: List[Tuple[RubySymbol, Any]] = field(default_factory=list)

    @property
    def encoding_name(self) -> str:
        for k, v in self.ivars:
            if k.name == "E":
                return "utf-8" if v is True else "ascii"
            if k.name == "encoding" and isinstance(v, RubyString):
                return v.raw.decode("ascii", errors="ignore") or "utf-8"
        return "utf-8"

    def text(self) -> str:
        enc = self.encoding_name
        try:
            return self.raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            return self.raw.decode("utf-8", errors="replace")

    @classmethod
    def from_utf8(cls, text: str) -> "RubyString":
        return cls(
            raw=text.encode("utf-8"),
            ivars=[(RubySymbol("E"), True)],
        )


@dataclass
class RubyObject:
    cls: RubySymbol
    ivars: Dict[str, Any] = field(default_factory=dict)
    # Preserves original ivar key order for clean serialization
    ivar_order: List[str] = field(default_factory=list)

    def get(self, key: str, default: Any = None) -> Any:
        return self.ivars.get(key, default)

    def set(self, key: str, value: Any) -> None:
        if key not in self.ivars:
            self.ivar_order.append(key)
        self.ivars[key] = value


@dataclass
class RubyUserDef:
    """Ruby _dump/_load binary object (e.g., Table, Tone, Color in RPG Maker)."""

    cls: RubySymbol
    data: bytes
    ivars: List[Tuple[RubySymbol, Any]] = field(default_factory=list)


@dataclass
class RubyUserMarshal:
    cls: RubySymbol
    data: Any


@dataclass
class RubyStruct:
    cls: RubySymbol
    members: List[Tuple[RubySymbol, Any]] = field(default_factory=list)


@dataclass
class RubyRegexp:
    pattern: bytes
    flags: int
    ivars: List[Tuple[RubySymbol, Any]] = field(default_factory=list)


@dataclass
class RubyClassRef:
    kind: str  # "c" | "m" | "M"
    name: bytes


@dataclass
class RubyHash:
    pairs: List[Tuple[Any, Any]] = field(default_factory=list)
    has_default: bool = False
    default: Any = None


@dataclass
class RubyExtended:
    module: RubySymbol
    obj: Any


@dataclass
class RubyFloat:
    raw: bytes


class _MarshalReader:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.pos = 0
        self.symbols: List[RubySymbol] = []
        self.objects: List[Any] = []

    def _read_byte(self) -> int:
        b = self.data[self.pos]
        self.pos += 1
        return b

    def _read_bytes(self, n: int) -> bytes:
        end = self.pos + n
        if end > len(self.data):
            raise ValueError(f"Ruby Marshal 读取越界：{end} > {len(self.data)}")
        chunk = self.data[self.pos : end]
        self.pos = end
        return chunk

    def _read_fixnum(self) -> int:
        c = struct.unpack("b", self._read_bytes(1))[0]
        if c == 0:
            return 0
        if c > 4:
            return c - 5
        if c < -4:
            return c + 5
        if c > 0:
            val = 0
            for i in range(c):
                val |= self._read_byte() << (8 * i)
            return val
        else:
            n = -c
            val = -1
            for i in range(n):
                val &= ~(0xFF << (8 * i))
                val |= self._read_byte() << (8 * i)
            return val

    def _read_symbol(self) -> RubySymbol:
        tag = chr(self._read_byte())
        if tag == ":":
            n = self._read_fixnum()
            name = self._read_bytes(n).decode("utf-8", errors="replace")
            sym = RubySymbol(name)
            self.symbols.append(sym)
            return sym
        if tag == ";":
            idx = self._read_fixnum()
            return self.symbols[idx]
        raise ValueError(f"期望 Ruby Symbol (':' 或 ';')，实际收到 {tag!r} (pos={self.pos - 1})")

    def _reserve_object(self) -> int:
        idx = len(self.objects)
        self.objects.append(None)
        return idx

    def read_value(self, register_slot: Optional[int] = None) -> Any:
        tag = chr(self._read_byte())

        if tag == "0":
            return None
        if tag == "T":
            return True
        if tag == "F":
            return False
        if tag == "i":
            return self._read_fixnum()
        if tag == ":":
            n = self._read_fixnum()
            name = self._read_bytes(n).decode("utf-8", errors="replace")
            sym = RubySymbol(name)
            self.symbols.append(sym)
            return sym
        if tag == ";":
            idx = self._read_fixnum()
            return self.symbols[idx]
        if tag == "@":
            idx = self._read_fixnum()
            return self.objects[idx]

        # All types below occupy an object link slot unless already reserved by an outer IVAR ('I')
        slot = register_slot if register_slot is not None else self._reserve_object()

        if tag == "I":
            # IVAR wraps an inner object while sharing the SAME single link slot
            inner = self.read_value(register_slot=slot)
            ivar_cnt = self._read_fixnum()
            ivars: List[Tuple[RubySymbol, Any]] = []
            for _ in range(ivar_cnt):
                k = self._read_symbol()
                v = self.read_value()
                ivars.append((k, v))
            if isinstance(inner, (RubyString, RubyUserDef, RubyRegexp)):
                inner.ivars = ivars
            elif isinstance(inner, RubyObject):
                for k, v in ivars:
                    inner.set(k.name, v)
            self.objects[slot] = inner
            return inner

        if tag == '"':
            n = self._read_fixnum()
            raw = self._read_bytes(n)
            obj = RubyString(raw=raw)
            self.objects[slot] = obj
            return obj

        if tag == "[":
            n = self._read_fixnum()
            arr: List[Any] = []
            self.objects[slot] = arr
            for _ in range(n):
                arr.append(self.read_value())
            return arr

        if tag in ("{", "}"):
            n = self._read_fixnum()
            h = RubyHash(has_default=(tag == "}"))
            self.objects[slot] = h
            for _ in range(n):
                k = self.read_value()
                v = self.read_value()
                h.pairs.append((k, v))
            if tag == "}":
                h.default = self.read_value()
            return h

        if tag == "o":
            cls = self._read_symbol()
            obj = RubyObject(cls=cls)
            self.objects[slot] = obj
            n = self._read_fixnum()
            for _ in range(n):
                k = self._read_symbol()
                v = self.read_value()
                obj.set(k.name, v)
            return obj

        if tag == "u":
            cls = self._read_symbol()
            n = self._read_fixnum()
            raw = self._read_bytes(n)
            obj = RubyUserDef(cls=cls, data=raw)
            self.objects[slot] = obj
            return obj

        if tag == "U":
            cls = self._read_symbol()
            obj = RubyUserMarshal(cls=cls, data=None)
            self.objects[slot] = obj
            obj.data = self.read_value()
            return obj

        if tag == "S":
            cls = self._read_symbol()
            obj = RubyStruct(cls=cls)
            self.objects[slot] = obj
            n = self._read_fixnum()
            for _ in range(n):
                k = self._read_symbol()
                v = self.read_value()
                obj.members.append((k, v))
            return obj

        if tag == "f":
            n = self._read_fixnum()
            raw = self._read_bytes(n)
            obj = RubyFloat(raw=raw)
            self.objects[slot] = obj
            return obj

        if tag == "l":
            sign = chr(self._read_byte())
            short_len = self._read_fixnum()
            raw = self._read_bytes(short_len * 2)
            val = int.from_bytes(raw, "little", signed=False)
            if sign == "-":
                val = -val
            self.objects[slot] = val
            return val

        if tag == "/":
            n = self._read_fixnum()
            pat = self._read_bytes(n)
            flags = self._read_byte()
            obj = RubyRegexp(pattern=pat, flags=flags)
            self.objects[slot] = obj
            return obj

        if tag in ("c", "m", "M"):
            n = self._read_fixnum()
            name = self._read_bytes(n)
            obj = RubyClassRef(kind=tag, name=name)
            self.objects[slot] = obj
            return obj

        if tag == "e":
            mod = self._read_symbol()
            inner = self.read_value(register_slot=slot)
            obj = RubyExtended(module=mod, obj=inner)
            self.objects[slot] = obj
            return obj

        raise ValueError(f"不支持的 Ruby Marshal 标签：{tag!r} (pos={self.pos - 1})")


class _MarshalWriter:
    def __init__(self) -> None:
        self.out = bytearray([MARSHAL_MAJOR, MARSHAL_MINOR])
        self.sym_map: Dict[str, int] = {}
        self.obj_map: Dict[int, int] = {}
        self.next_obj_id = 0

    def _write_fixnum(self, n: int) -> None:
        if n == 0:
            self.out.append(0)
            return
        if 0 < n < 123:
            self.out.append(n + 5)
            return
        if -123 <= n < 0:
            self.out.append((n - 5) & 0xFF)
            return
        if n > 0:
            if n <= 0xFF:
                size = 1
            elif n <= 0xFFFF:
                size = 2
            elif n <= 0xFFFFFF:
                size = 3
            else:
                size = 4
            self.out.append(size)
            for i in range(size):
                self.out.append((n >> (8 * i)) & 0xFF)
        else:
            if n >= -0x100:
                size = 1
            elif n >= -0x10000:
                size = 2
            elif n >= -0x1000000:
                size = 3
            else:
                size = 4
            self.out.append((-size) & 0xFF)
            for i in range(size):
                self.out.append((n >> (8 * i)) & 0xFF)

    def _write_symbol(self, sym: RubySymbol) -> None:
        if sym.name in self.sym_map:
            self.out.append(ord(";"))
            self._write_fixnum(self.sym_map[sym.name])
            return
        idx = len(self.sym_map)
        self.sym_map[sym.name] = idx
        raw = sym.name.encode("utf-8")
        self.out.append(ord(":"))
        self._write_fixnum(len(raw))
        self.out.extend(raw)

    def _try_write_link(self, obj: Any) -> bool:
        oid = id(obj)
        if oid in self.obj_map:
            self.out.append(ord("@"))
            self._write_fixnum(self.obj_map[oid])
            return True
        self.obj_map[oid] = self.next_obj_id
        self.next_obj_id += 1
        return False

    def write_value(self, val: Any) -> None:
        if val is None:
            self.out.append(ord("0"))
            return
        if val is True:
            self.out.append(ord("T"))
            return
        if val is False:
            self.out.append(ord("F"))
            return
        if isinstance(val, int):
            if -(1 << 30) <= val < (1 << 30):
                self.out.append(ord("i"))
                self._write_fixnum(val)
                return
            # Bignum
            if self._try_write_link(val):
                return
            self.out.append(ord("l"))
            self.out.append(ord("-") if val < 0 else ord("+"))
            mag = abs(val)
            byte_len = max(2, (mag.bit_length() + 7) // 8)
            if byte_len % 2 == 1:
                byte_len += 1
            self._write_fixnum(byte_len // 2)
            self.out.extend(mag.to_bytes(byte_len, "little"))
            return
        if isinstance(val, RubySymbol):
            self._write_symbol(val)
            return

        if self._try_write_link(val):
            return

        if isinstance(val, RubyString):
            if val.ivars:
                self.out.append(ord("I"))
            self.out.append(ord('"'))
            self._write_fixnum(len(val.raw))
            self.out.extend(val.raw)
            if val.ivars:
                self._write_fixnum(len(val.ivars))
                for k, v in val.ivars:
                    self._write_symbol(k)
                    self.write_value(v)
            return

        if isinstance(val, list):
            self.out.append(ord("["))
            self._write_fixnum(len(val))
            for item in val:
                self.write_value(item)
            return

        if isinstance(val, RubyHash):
            self.out.append(ord("}") if val.has_default else ord("{"))
            self._write_fixnum(len(val.pairs))
            for k, v in val.pairs:
                self.write_value(k)
                self.write_value(v)
            if val.has_default:
                self.write_value(val.default)
            return

        if isinstance(val, RubyObject):
            self.out.append(ord("o"))
            self._write_symbol(val.cls)
            keys = val.ivar_order if len(val.ivar_order) == len(val.ivars) else list(val.ivars.keys())
            self._write_fixnum(len(keys))
            for k in keys:
                self._write_symbol(RubySymbol(k))
                self.write_value(val.ivars[k])
            return

        if isinstance(val, RubyUserDef):
            if val.ivars:
                self.out.append(ord("I"))
            self.out.append(ord("u"))
            self._write_symbol(val.cls)
            self._write_fixnum(len(val.data))
            self.out.extend(val.data)
            if val.ivars:
                self._write_fixnum(len(val.ivars))
                for k, v in val.ivars:
                    self._write_symbol(k)
                    self.write_value(v)
            return

        if isinstance(val, RubyUserMarshal):
            self.out.append(ord("U"))
            self._write_symbol(val.cls)
            self.write_value(val.data)
            return

        if isinstance(val, RubyStruct):
            self.out.append(ord("S"))
            self._write_symbol(val.cls)
            self._write_fixnum(len(val.members))
            for k, v in val.members:
                self._write_symbol(k)
                self.write_value(v)
            return

        if isinstance(val, RubyFloat):
            self.out.append(ord("f"))
            self._write_fixnum(len(val.raw))
            self.out.extend(val.raw)
            return

        if isinstance(val, float):
            if math.isnan(val):
                raw = b"nan"
            elif math.isinf(val):
                raw = b"inf" if val > 0 else b"-inf"
            else:
                raw = repr(val).encode("ascii")
            self.out.append(ord("f"))
            self._write_fixnum(len(raw))
            self.out.extend(raw)
            return

        if isinstance(val, RubyRegexp):
            if val.ivars:
                self.out.append(ord("I"))
            self.out.append(ord("/"))
            self._write_fixnum(len(val.pattern))
            self.out.extend(val.pattern)
            self.out.append(val.flags)
            if val.ivars:
                self._write_fixnum(len(val.ivars))
                for k, v in val.ivars:
                    self._write_symbol(k)
                    self.write_value(v)
            return

        if isinstance(val, RubyClassRef):
            self.out.append(ord(val.kind))
            self._write_fixnum(len(val.name))
            self.out.extend(val.name)
            return

        if isinstance(val, RubyExtended):
            self.out.append(ord("e"))
            self._write_symbol(val.module)
            self.write_value(val.obj)
            return

        raise TypeError(f"无法序列化对象类型：{type(val)!r}")


def loads(data: bytes) -> Any:
    """Deserialize a Ruby Marshal 4.8 binary buffer."""
    if len(data) < 2 or data[0] != MARSHAL_MAJOR or data[1] != MARSHAL_MINOR:
        raise ValueError(
            f"不是有效的 Ruby Marshal 4.8 数据（头部={data[:2]!r}）"
        )
    reader = _MarshalReader(data)
    reader.pos = 2
    val = reader.read_value()
    if reader.pos != len(data):
        raise ValueError(f"Ruby Marshal 尾部存在未解析字节：{reader.pos} != {len(data)}")
    return val


def dumps(val: Any) -> bytes:
    """Serialize a Python/Ruby AST object back into Ruby Marshal 4.8 binary."""
    writer = _MarshalWriter()
    writer.write_value(val)
    return bytes(writer.out)
