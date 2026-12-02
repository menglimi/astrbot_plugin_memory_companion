from __future__ import annotations

import base64
import importlib
import sys
import tempfile
import types
import unittest
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:  # pragma: no cover
    from package_bootstrap import bootstrap_package

bootstrap_package()

if "quart" not in sys.modules:
    _quart_stub = types.ModuleType("quart")
    _quart_stub.jsonify = lambda payload=None, **kwargs: payload or kwargs
    _quart_stub.request = SimpleNamespace(args={}, method="GET")
    _quart_stub.send_file = AsyncMock()
    sys.modules["quart"] = _quart_stub

brand_icon_module = importlib.import_module("astrbot_plugin_memory_companion.core.brand_icon")
page_api_module = importlib.import_module("astrbot_plugin_memory_companion.page_api")

BrandIconStore = brand_icon_module.BrandIconStore
BrandIconValidationError = brand_icon_module.BrandIconValidationError
BRAND_ICON_MAX_BYTES = brand_icon_module.BRAND_ICON_MAX_BYTES
decode_brand_icon_data_url = brand_icon_module.decode_brand_icon_data_url
detect_raster_magic = brand_icon_module.detect_raster_magic
validate_and_normalize_brand_icon = brand_icon_module.validate_and_normalize_brand_icon
PluginPageApi = page_api_module.PluginPageApi

try:
    from PIL import Image

    HAS_PIL = True
except Exception:
    Image = None
    HAS_PIL = False


# Minimal valid 1x1 PNG (67 bytes) and 1x1 GIF (43 bytes) for fallback without Pillow.
MINIMAL_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
MINIMAL_GIF = base64.b64decode(
    "R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"
)


def make_image_bytes(fmt: str, size: tuple[int, int] = (32, 32)) -> bytes:
    if HAS_PIL and Image is not None:
        mode = "RGB" if fmt == "JPEG" else "RGBA"
        color = (120, 90, 220) if mode == "RGB" else (120, 90, 220, 255)
        img = Image.new(mode, size, color)
        buf = BytesIO()
        img.save(buf, format=fmt)
        return buf.getvalue()
    if fmt == "PNG":
        return MINIMAL_PNG
    if fmt == "GIF":
        return MINIMAL_GIF
    if fmt == "JPEG":
        return b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
    if fmt == "WEBP":
        return b"RIFF\x1a\x00\x00\x00WEBPVP8L\x0e\x00\x00\x00\x2f\x00\x00\x00\x00\x00\x00\x00\x00\x00"
    raise ValueError(fmt)


def to_data_url(raw: bytes, mime: str) -> str:
    return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"


class _FakeJsonResponse:
    def __init__(self, payload, status_code=200):
        self.json = payload
        self.status_code = status_code
        self.headers = {}


class _FakeBinaryResponse:
    def __init__(self, data=b"", status=200, mimetype="application/octet-stream"):
        self.data = data
        self.status_code = status
        self.mimetype = mimetype
        self.headers = {"Content-Type": mimetype}


class _FakeRequest:
    def __init__(self, method="GET", args=None, headers=None, json_body=None):
        self.method = method
        self.args = args or {}
        self.headers = headers or {}
        self._json_body = json_body

    async def get_json(self, silent=True):
        return self._json_body


class BrandIconStoreTests(unittest.TestCase):
    def test_magic_byte_validation_accepts_png_jpeg_webp_gif_and_rejects_svg_html_oversize(self) -> None:
        for fmt, expected_mime in (
            ("PNG", "image/png"),
            ("JPEG", "image/jpeg"),
            ("WEBP", "image/webp"),
            ("GIF", "image/gif"),
        ):
            raw = make_image_bytes(fmt)
            magic = detect_raster_magic(raw)
            self.assertIsNotNone(magic, fmt)
            self.assertEqual(expected_mime, magic[0], fmt)
            validated = validate_and_normalize_brand_icon(raw)
            self.assertTrue(len(validated.data) > 0, fmt)

        # Reject SVG / XML / HTML / script / fake header / empty / oversize
        bad_payloads = [
            b"",
            b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
            b'<?xml version="1.0"?><svg></svg>',
            b"<!DOCTYPE html><html><script>alert(1)</script></html>",
            b"not an image at all",
            b"\x89PNG\r\n\x1a\n<script>alert(1)</script>",
            MINIMAL_PNG + b"\x00" * (BRAND_ICON_MAX_BYTES + 16),
        ]
        for bad in bad_payloads:
            with self.assertRaises(BrandIconValidationError):
                validate_and_normalize_brand_icon(bad)

        # Reject SVG / HTML data URLs before base64 decoding
        svg_b64 = base64.b64encode(b"<svg></svg>").decode("ascii")
        for bad_url in (
            "",
            f"data:image/svg+xml;base64,{svg_b64}",
            f"data:text/html;base64,{svg_b64}",
            "data:image/png;base64,!!!not-base64!!!",
        ):
            with self.assertRaises(BrandIconValidationError):
                decode_brand_icon_data_url(bad_url)

    def test_pillow_resizes_oversized_dimensions_and_fallback_blocks_polyglot(self) -> None:
        if HAS_PIL and Image is not None:
            original_pixel_limit = Image.MAX_IMAGE_PIXELS
            big_png = make_image_bytes("PNG", size=(512, 384))
            normalized = validate_and_normalize_brand_icon(big_png, max_edge=256)
            with Image.open(BytesIO(normalized.data)) as out:
                self.assertLessEqual(max(out.size), 256)
                self.assertEqual("PNG", out.format)
            self.assertEqual(original_pixel_limit, Image.MAX_IMAGE_PIXELS)

        # Even without Pillow, polyglot script markers in raw bytes must be rejected
        polyglot = MINIMAL_PNG + b"<script>alert(1)</script>"
        with self.assertRaises(BrandIconValidationError):
            validate_and_normalize_brand_icon(polyglot, use_pillow=False)

    def test_atomic_save_replaces_old_extension_and_confined_inside_data_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "plugin_data"
            store = BrandIconStore(data_dir)
            base_url = "/api/plug/astrbot_plugin_memory_companion/page/brand-icon"

            self.assertFalse(store.read_meta(base_url)["custom"])

            meta_png = store.save_bytes(make_image_bytes("PNG"), icon_url_base=base_url)
            self.assertTrue(meta_png["custom"])
            self.assertEqual("image/png", meta_png["mime"])
            self.assertTrue((data_dir / "panel_brand_icon.png").is_file())

            # Saving JPEG cleans up old .png so only one canonical file remains
            meta_jpg = store.save_bytes(make_image_bytes("JPEG"), icon_url_base=base_url)
            self.assertTrue(meta_jpg["custom"])
            self.assertEqual("image/jpeg", meta_jpg["mime"])
            self.assertTrue((data_dir / "panel_brand_icon.jpg").is_file())
            self.assertFalse((data_dir / "panel_brand_icon.png").exists())

            # Delete cleans up cleanly and is idempotent
            deleted = store.delete()
            self.assertTrue(deleted["ok"])
            self.assertFalse(deleted["custom"])
            self.assertFalse((data_dir / "panel_brand_icon.jpg").exists())
            self.assertFalse(store.read_meta(base_url)["custom"])


class BrandIconApiEndpointTests(unittest.IsolatedAsyncioTestCase):
    async def test_full_csrf_upload_get_etag_nosniff_and_delete_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "mc_data"
            plugin = SimpleNamespace(service=SimpleNamespace(data_dir=str(data_dir)))
            api = PluginPageApi(plugin)

            wrapped_meta = api._wrap_route("/brand-icon/meta", api.brand_icon_meta)
            wrapped_icon = api._wrap_route("/brand-icon", api.brand_icon)
            wrapped_csrf = api._wrap_route("/ui/csrf", api.ui_csrf)

            fake_jsonify = lambda payload=None, **kw: _FakeJsonResponse(payload if payload is not None else kw)

            with (
                patch.object(page_api_module, "jsonify", fake_jsonify),
                patch.object(page_api_module, "QuartResponse", _FakeBinaryResponse),
            ):
                # 1. Default GET /brand-icon/meta returns 200 custom=False (no 404 noise)
                with patch.object(page_api_module, "request", _FakeRequest("GET")):
                    resp_meta = await wrapped_meta()
                self.assertEqual(200, resp_meta.status_code)
                self.assertFalse(resp_meta.json["custom"])
                self.assertEqual("", resp_meta.json["url"])

                # 2. Default GET /brand-icon returns clean 404 JSON
                with patch.object(page_api_module, "request", _FakeRequest("GET")):
                    resp_missing = await wrapped_icon()
                self.assertEqual(404, resp_missing.status_code)

                # 3. Browser POST without CSRF is strictly blocked (403)
                png_bytes = make_image_bytes("PNG", size=(48, 48))
                png_data_url = to_data_url(png_bytes, "image/png")
                with patch.object(
                    page_api_module,
                    "request",
                    _FakeRequest(
                        "POST",
                        headers={"Origin": "http://127.0.0.1:6185"},
                        json_body={"data_url": png_data_url},
                    ),
                ):
                    resp_no_csrf = await wrapped_icon()
                self.assertEqual(403, resp_no_csrf.status_code)
                self.assertEqual("csrf_required", resp_no_csrf.json["error"])

                # 4. Issue CSRF token, reject SVG payload even with valid CSRF
                with patch.object(page_api_module, "request", _FakeRequest("GET")):
                    resp_csrf = await wrapped_csrf()
                token = resp_csrf.json["token"]
                self.assertTrue(bool(token))

                svg_url = to_data_url(b"<svg xmlns='http://www.w3.org/2000/svg'></svg>", "image/svg+xml")
                with patch.object(
                    page_api_module,
                    "request",
                    _FakeRequest(
                        "POST",
                        headers={"Origin": "http://127.0.0.1:6185", "X-CSRF-Token": token},
                        json_body={"data_url": svg_url},
                    ),
                ):
                    resp_svg = await wrapped_icon()
                self.assertEqual(400, resp_svg.status_code)
                self.assertEqual("brand_icon_unsupported_format", resp_svg.json["code"])

                # 5. Valid PNG upload persists atomically inside data_dir
                with patch.object(
                    page_api_module,
                    "request",
                    _FakeRequest(
                        "POST",
                        headers={"Origin": "http://127.0.0.1:6185", "X-CSRF-Token": token},
                        json_body={"data_url": png_data_url},
                    ),
                ):
                    resp_save = await wrapped_icon()
                self.assertEqual(200, resp_save.status_code)
                self.assertTrue(resp_save.json["custom"])
                self.assertEqual("image/png", resp_save.json["mime"])
                self.assertIn("/brand-icon?v=", resp_save.json["url"])

                # 6. GET /brand-icon streams binary with nosniff, Cache-Control, ETag, and 304
                with patch.object(page_api_module, "request", _FakeRequest("GET")):
                    resp_bin = await wrapped_icon()
                self.assertEqual(200, resp_bin.status_code)
                self.assertEqual("image/png", resp_bin.mimetype)
                self.assertEqual("nosniff", resp_bin.headers["X-Content-Type-Options"])
                self.assertEqual("private, max-age=0, must-revalidate", resp_bin.headers["Cache-Control"])
                etag = resp_bin.headers["ETag"]
                self.assertTrue(bool(etag))
                self.assertEqual(b"\x89PNG\r\n\x1a\n", resp_bin.data[:8])

                with patch.object(
                    page_api_module,
                    "request",
                    _FakeRequest("GET", headers={"If-None-Match": etag}),
                ):
                    resp_304 = await wrapped_icon()
                self.assertEqual(304, resp_304.status_code)
                self.assertEqual("nosniff", resp_304.headers["X-Content-Type-Options"])

                # 7. GET /brand-icon/meta?include_data=1 includes data_url for WebView fallback
                with patch.object(
                    page_api_module,
                    "request",
                    _FakeRequest("GET", args={"include_data": "1"}),
                ):
                    resp_meta_data = await wrapped_meta()
                self.assertEqual(200, resp_meta_data.status_code)
                self.assertTrue(resp_meta_data.json["data_url"].startswith("data:image/png;base64,"))

                # 8. Browser DELETE without CSRF is blocked (403)
                with patch.object(
                    page_api_module,
                    "request",
                    _FakeRequest("DELETE", headers={"Origin": "http://127.0.0.1:6185"}),
                ):
                    resp_del_no_csrf = await wrapped_icon()
                self.assertEqual(403, resp_del_no_csrf.status_code)

                # 9. Authorized DELETE removes custom icon cleanly
                with patch.object(
                    page_api_module,
                    "request",
                    _FakeRequest(
                        "DELETE",
                        headers={"Origin": "http://127.0.0.1:6185", "X-CSRF-Token": token},
                    ),
                ):
                    resp_del = await wrapped_icon()
                self.assertEqual(200, resp_del.status_code)
                self.assertFalse(resp_del.json["custom"])

                with patch.object(page_api_module, "request", _FakeRequest("GET")):
                    resp_meta_after = await wrapped_meta()
                self.assertFalse(resp_meta_after.json["custom"])

                # 10. Re-upload and verify bridge-compatible POST action="delete" also deletes cleanly
                with patch.object(
                    page_api_module,
                    "request",
                    _FakeRequest(
                        "POST",
                        headers={"Origin": "http://127.0.0.1:6185", "X-CSRF-Token": token},
                        json_body={"data_url": png_data_url},
                    ),
                ):
                    resp_reupload = await wrapped_icon()
                self.assertEqual(200, resp_reupload.status_code)
                self.assertTrue(resp_reupload.json["custom"])

                with patch.object(
                    page_api_module,
                    "request",
                    _FakeRequest(
                        "POST",
                        headers={"Origin": "http://127.0.0.1:6185"},
                        json_body={"action": "delete", "csrf_token": token},
                    ),
                ):
                    resp_post_del = await wrapped_icon()
                self.assertEqual(200, resp_post_del.status_code)
                self.assertFalse(resp_post_del.json["custom"])

                with patch.object(page_api_module, "request", _FakeRequest("GET")):
                    resp_meta_final = await wrapped_meta()
                self.assertFalse(resp_meta_final.json["custom"])


if __name__ == "__main__":
    unittest.main()
