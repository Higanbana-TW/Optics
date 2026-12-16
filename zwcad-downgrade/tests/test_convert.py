import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from converter import VERSION_CODE, VENDOR, convert, downgrade_dxf, sample_dxf_bytes

U_ESCAPE = re.compile(r"\\U\+([0-9A-Fa-f]{4})")


def decode_dxf(data: bytes) -> str:
    if b"\r\nUTF-8\r\n" in data[:800] or b"\nUTF-8\n" in data[:800]:
        text = data.decode("utf-8")
    elif b"ANSI_950" in data[:800]:
        text = data.decode("cp950")
    elif b"ANSI_936" in data[:800]:
        text = data.decode("gbk")
    else:
        text = data.decode("latin1")

    def repl(match: re.Match) -> str:
        return chr(int(match.group(1), 16))

    return U_ESCAPE.sub(repl, text)


def assert_drawing(text: str, version: str) -> None:
    for needle in ("中文標註", "第二行", "塊內文字", "圖紙A", "圖紙B", "牆", "gbcbig.shx", "txt.shx"):
        assert needle in text, f"{version} missing {needle}"
    assert f"\n{VERSION_CODE[version]}\n" in text.replace("\r\n", "\n")
    assert re.search(r"\nCIRCLE\n(?:.*\n){0,40} 40\n5(?:\.0+)?\n", text.replace("\r\n", "\n"))
    normalized = text.replace("\r\n", "\n")
    if version == "R12":
        assert "\nCLASSES\n" not in normalized
        assert "\nHATCH\n" not in normalized
        assert "\nELLIPSE\n" not in normalized
        assert "\nSPLINE\n" not in normalized
        assert "\nLWPOLYLINE\n" not in normalized
        assert "\nMTEXT\n" not in normalized
        assert re.search(r"\n 42\n1(?:\.0+)?\n", normalized)
    else:
        assert "ANSI31" in text
        assert "\nELLIPSE\n" in normalized
        assert "\nSPLINE\n" in normalized
        assert normalized.count("\nHATCH\n") >= 2
        assert "\nVIEWPORT\n" in normalized


def assert_dwg(data: bytes, version: str) -> None:
    assert data[:6] == VERSION_CODE[version].encode()
    with tempfile.TemporaryDirectory() as folder:
        src = Path(folder) / "in.dwg"
        dst = Path(folder) / "out.json"
        src.write_bytes(data)
        env = os.environ.copy()
        env["LD_LIBRARY_PATH"] = str(VENDOR) + os.pathsep + env.get("LD_LIBRARY_PATH", "")
        proc = subprocess.run(
            [str(VENDOR / "dwgread"), "-O", "JSON", "-o", str(dst), str(src)],
            cwd=folder,
            env=env,
            capture_output=True,
            timeout=60,
            check=False,
        )
        assert dst.is_file() and dst.stat().st_size > 100, proc.stderr.decode("utf-8", "replace")
        raw = dst.read_bytes()
        if version == "R12":
            blob = raw.decode("utf-8", "replace") + data.decode("latin1", "replace")
            assert "中文標註".encode("cp950") in data
            assert "CIRCLE" in blob or b"CIRCLE" in raw
            assert "gbcbig.shx" in blob
        else:
            blob = raw.decode("utf-8")
            for needle in ("中文標註", "第二行", "塊內文字", "圖紙A", "圖紙B"):
                assert needle in blob, f"DWG {version} lost {needle}"


class ConvertTests(unittest.TestCase):
    def test_sample_keeps_geometry_text_and_version(self):
        result = convert(
            sample_dxf_bytes(),
            "範例.dxf",
            ["R12", "R2000", "R2004", "R2007"],
            ["dxf", "dwg"],
        )
        self.assertEqual(len(result.files), 8)
        for item in result.files:
            if item.fmt == "dxf":
                if item.version == "R2007":
                    assert b"$DWGCODEPAGE\r\n  3\r\nUTF-8\r\n" in item.data
                assert_drawing(decode_dxf(item.data), item.version)
            else:
                assert_dwg(item.data, item.version)

    def test_browser_dxf_entry_keeps_text(self):
        result = downgrade_dxf(sample_dxf_bytes(), "範例.dxf", ["R12", "R2000", "R2004", "R2007"])
        self.assertEqual([item.fmt for item in result.files], ["dxf", "dxf", "dxf", "dxf"])
        for item in result.files:
            if item.version == "R2007":
                self.assertIn(b"$DWGCODEPAGE\r\n  3\r\nUTF-8\r\n", item.data)
            assert_drawing(decode_dxf(item.data), item.version)


if __name__ == "__main__":
    unittest.main()
