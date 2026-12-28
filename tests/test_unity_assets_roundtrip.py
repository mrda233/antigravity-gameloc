"""Synthetic unit tests for UnityAssetsAdapter (UnityFS + SerializedFile + .NET #US)."""

from __future__ import annotations

import struct
import tempfile
import unittest
from pathlib import Path

from adapters.registry import create_default_registry
from adapters.rpg.unity_assets import (
    SerializedFile,
    UnityAssetsAdapter,
    UnityFSArchive,
    build_text_asset,
    extract_dotnet_us_strings,
    parse_text_asset,
    parse_ugui_text,
    patch_dotnet_us_strings,
    write_unity_string,
)
from core.workspace import GameWorkspace


def _make_ugui_text_obj(script_fid: int, script_pid: int, text: str) -> bytes:
    # m_GameObject(12) + m_Enabled(4) + m_Script(12) + m_Name("") + 36 + m_Calls(0) + m_FontData(56) + m_Text
    header = (
        struct.pack("<iq", 0, 100)
        + struct.pack("<I", 1)
        + struct.pack("<iq", script_fid, script_pid)
        + write_unity_string(b"")
        + (b"\x00" * 36)
        + struct.pack("<i", 0)
        + (b"\x00" * 56)
    )
    return header + write_unity_string(text.encode("utf-8"))


def _make_monoscript_obj(class_name: str, namespace: str, asm_name: str) -> bytes:
    return (
        write_unity_string(class_name.encode("utf-8"))
        + (b"\x00" * 20)
        + write_unity_string(class_name.encode("utf-8"))
        + write_unity_string(namespace.encode("utf-8"))
        + write_unity_string(asm_name.encode("utf-8"))
    )


def _build_serialized_file_v21(
    objects: list[tuple[int, int, bytes]],
    externals: list[str] | None = None,
) -> bytes:
    """Build a valid minimal Unity 2019.3 SerializedFile v21."""
    externals = externals or []
    # Unique class_ids
    class_ids = sorted({cid for _, cid, _ in objects})
    cid_to_idx = {cid: i for i, cid in enumerate(class_ids)}

    meta = bytearray()
    meta.extend(b"2019.3.15f1\x00")
    meta.extend(struct.pack("<i", 5))  # target_platform (Win)
    meta.append(0)  # enable_type_tree = False
    meta.extend(struct.pack("<i", len(class_ids)))
    for cid in class_ids:
        meta.extend(struct.pack("<iBh", cid, 0, -1))
        if cid == 114:
            meta.extend(b"\x00" * 16)
        meta.extend(b"\x00" * 16)

    # Object table (compute offsets first)
    data = bytearray()
    obj_entries = []
    for pid, cid, payload in objects:
        rem = len(data) % 8
        if rem:
            data.extend(b"\x00" * (8 - rem))
        start = len(data)
        data.extend(payload)
        obj_entries.append((pid, start, len(payload), cid_to_idx[cid]))

    meta.extend(struct.pack("<i", len(obj_entries)))
    for pid, start, sz, tidx in obj_entries:
        # Align to 4 bytes relative to file start (20 + len(meta))
        abs_pos = 20 + len(meta)
        if abs_pos % 4:
            meta.extend(b"\x00" * (4 - (abs_pos % 4)))
        meta.extend(struct.pack("<qIIi", pid, start, sz, tidx))

    # script_types (0)
    meta.extend(struct.pack("<i", 0))
    # externals
    meta.extend(struct.pack("<i", len(externals)))
    for ext in externals:
        meta.extend(b"\x00" + (b"\x00" * 16) + struct.pack("<i", 0) + ext.encode("utf-8") + b"\x00")
    # ref_types (0) + userInformation ("")
    meta.extend(struct.pack("<i", 0))
    meta.append(0)

    meta_size = len(meta)
    data_offset = 20 + meta_size
    if data_offset % 16:
        pad = 16 - (data_offset % 16)
        meta.extend(b"\x00" * pad)
        data_offset += pad
    file_size = data_offset + len(data)
    header = struct.pack(">IIII", meta_size, file_size, 21, data_offset) + bytes([0, 0, 0, 0])
    return header + bytes(meta) + bytes(data)


def _build_unityfs(nodes: list[tuple[str, bytes]]) -> bytes:
    """Build a valid uncompressed UnityFS v6 archive."""
    stream = bytearray()
    node_entries = []
    for name, payload in nodes:
        off = len(stream)
        stream.extend(payload)
        node_entries.append((off, len(payload), 4, name))

    info = bytearray(b"\x00" * 16)
    # Single uncompressed block
    info.extend(struct.pack(">I", 1))
    info.extend(struct.pack(">IIH", len(stream), len(stream), 0))
    info.extend(struct.pack(">I", len(node_entries)))
    for off, sz, flg, name in node_entries:
        info.extend(struct.pack(">QQI", off, sz, flg))
        info.extend(name.encode("utf-8") + b"\x00")

    prefix = b"UnityFS\x00" + struct.pack(">I", 6) + b"5.x.x\x002019.3.15f1\x00"
    total_size = len(prefix) + 20 + len(info) + len(stream)
    header = prefix + struct.pack(">QIII", total_size, len(info), len(info), 0x40)
    return header + bytes(info) + bytes(stream)


def _build_fake_dotnet_dll(strings: list[str]) -> bytes:
    """Build a minimal fake .NET metadata blob with a valid #US stream."""
    us = bytearray(b"\x00")
    for s in strings:
        utf16 = s.encode("utf-16le")
        body = utf16 + b"\x01"
        assert len(body) < 128
        us.append(len(body))
        us.extend(body)
    # Pad #US to 4-byte boundary
    while len(us) % 4:
        us.append(0)

    # BSJB header: magic(4) + maj(2) + min(2) + res(4) + verLen(4) + ver(4) + flags(2) + streams(2)
    # Stream header: offset(4) + size(4) + "#US\0"(4) = 12 bytes
    # Total before #US = 24 + 12 = 36
    bsjb = (
        b"BSJB"
        + struct.pack("<HHI", 1, 1, 0)
        + struct.pack("<I", 4)
        + b"v4.0"
        + struct.pack("<HH", 0, 1)
        + struct.pack("<II", 36, len(us))
        + b"#US\x00"
        + bytes(us)
    )
    return b"MZ" + (b"\x00" * 62) + bsjb


class TestUnityAssetsRoundtrip(unittest.TestCase):
    def test_full_extract_and_inject_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game_dir = root / "SampleUnityGame"
            data_dir = game_dir / "Sample_Data"
            (data_dir / "Managed").mkdir(parents=True)
            (game_dir / "UnityPlayer.dll").write_bytes(b"MZ")

            # Build 3 nodes inside data.unity3d
            ggm = _build_serialized_file_v21(
                [(361, 115, _make_monoscript_obj("Text", "UnityEngine.UI", "UnityEngine.UI.dll"))]
            )
            script1 = "#speaker=少女\r\n「おはよう、先輩！」\r\n#se=bell\r\n今日はいい天気だね。\r\n"
            res = _build_serialized_file_v21(
                [(10, 49, build_text_asset("Ending_Good01", script1.encode("utf-8")))]
            )
            lvl0 = _build_serialized_file_v21(
                [
                    (20, 114, _make_ugui_text_obj(1, 361, "ゲーム終了")),
                    (21, 114, _make_ugui_text_obj(1, 361, "ゲーム終了")),
                    (22, 114, _make_ugui_text_obj(1, 361, "セーブしますか？\nはい")),
                ],
                externals=["globalgamemanagers.assets"],
            )
            (data_dir / "data.unity3d").write_bytes(
                _build_unityfs(
                    [
                        ("globalgamemanagers.assets", ggm),
                        ("level0", lvl0),
                        ("resources.assets", res),
                    ]
                )
            )
            (data_dir / "Managed" / "Assembly-CSharp.dll").write_bytes(
                _build_fake_dotnet_dll(
                    [
                        "System：アスペクト比の変更を検知",
                        "セーブが完了しました",
                        "残り {0}日",
                    ]
                )
            )

            # 1. Registry detection selects unity_assets when no XUnity tables exist
            reg = create_default_registry()
            best = reg.detect_best(game_dir)
            self.assertIsNotNone(best)
            assert best is not None
            self.assertEqual(best[0].name, "unity_assets")

            # 2. Extract
            ws = GameWorkspace(root / "ws")
            adapter = UnityAssetsAdapter()
            docs = adapter.extract(game_dir, ws)
            doc_ids = {d.doc_id for d in docs}
            self.assertIn("db_speakers", doc_ids)
            self.assertIn("db_ui_text", doc_ids)
            self.assertIn("db_assembly_strings", doc_ids)
            self.assertIn("sc_ending", doc_ids)

            # Verify DLL debug log filtered out
            dll_doc = next(d for d in docs if d.doc_id == "db_assembly_strings")
            self.assertEqual([u.source for u in dll_doc.units], ["セーブが完了しました", "残り {0}日"])

            # Verify UI text deduplicated (3 objects -> 2 unique units)
            ui_doc = next(d for d in docs if d.doc_id == "db_ui_text")
            self.assertEqual(len(ui_doc.units), 2)

            # 3. Inject translations
            translated = {
                "db_speakers": {"0001": "女孩"},
                "db_ui_text": {"0001": "退出游戏", "0002": "是否保存？\\n是"},
                "db_assembly_strings": {"0001": "保存完成", "0002": "剩余 {0}天"},
                "sc_ending": {"0001": "「早上好，前辈！」", "0002": "今天天气真好啊。"},
            }
            outputs = adapter.inject(ws, translated)
            self.assertEqual(len(outputs), 2)

            # 4. Re-parse patched data.unity3d and verify every single asset
            patched_bundle = ws.patch_output_dir / "Sample_Data" / "data.unity3d"
            fs2 = UnityFSArchive(patched_bundle)
            sf_res2 = SerializedFile(fs2.read_node("resources.assets"))
            ta_name, ta_body = parse_text_asset(sf_res2.get_object_bytes(sf_res2.objects_by_id[10]))
            self.assertEqual(ta_name, "Ending_Good01")
            self.assertEqual(
                ta_body.decode("utf-8"),
                "#speaker=女孩\r\n「早上好，前辈！」\r\n#se=bell\r\n今天天气真好啊。\r\n",
            )

            sf_lvl2 = SerializedFile(fs2.read_node("level0"))
            self.assertEqual(parse_ugui_text(sf_lvl2.get_object_bytes(sf_lvl2.objects_by_id[20]))[1], "退出游戏")
            self.assertEqual(parse_ugui_text(sf_lvl2.get_object_bytes(sf_lvl2.objects_by_id[21]))[1], "退出游戏")
            self.assertEqual(parse_ugui_text(sf_lvl2.get_object_bytes(sf_lvl2.objects_by_id[22]))[1], "是否保存？\n是")

            # 5. Re-parse patched Assembly-CSharp.dll
            patched_dll = (ws.patch_output_dir / "Sample_Data" / "Managed" / "Assembly-CSharp.dll").read_bytes()
            patched_us = [e["text"] for e in extract_dotnet_us_strings(patched_dll)]
            self.assertEqual(patched_us, ["保存完成", "剩余 {0}天"])

    def test_dotnet_us_overflow_is_skipped_safely(self) -> None:
        dll = _build_fake_dotnet_dll(["嘘つき"])
        entries = extract_dotnet_us_strings(dll)
        self.assertEqual(len(entries), 1)
        new_dll, patched, skipped = patch_dotnet_us_strings(
            dll, [(entries[0]["us_abs_offset"], entries[0]["slot_len"], "这是一段远远超过原槽位长度的超长译文")]
        )
        self.assertEqual(patched, 0)
        self.assertEqual(skipped, 1)
        self.assertEqual(new_dll, dll)


if __name__ == "__main__":
    unittest.main()
