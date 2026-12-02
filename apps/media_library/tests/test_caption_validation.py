"""Caption (.srt / .vtt) validation for YouTube caption tracks (DROIX).

Captions are accepted only by the YouTube caption endpoints; the general media
library keeps refusing them.
"""

from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase

from apps.media_library import validators
from apps.media_library.validators import (
    ALL_ALLOWED_EXTENSIONS,
    ALL_ALLOWED_MIMES,
    caption_extension,
    validate_caption_file,
    validate_file,
)

SRT = b"1\r\n00:00:01,000 --> 00:00:02,500\r\nHello <i>there</i>\r\n\r\n2\r\n00:00:03,000 --> 00:00:04,000\r\nBye\r\n"
VTT = b"WEBVTT\n\n00:01.000 --> 00:02.500\n<v Narrator>Hello\n"


def _upload(name, content):
    return SimpleUploadedFile(name, content, content_type="application/octet-stream")


class CaptionValidationTest(SimpleTestCase):
    def test_srt_and_vtt_are_accepted(self):
        for name, content in (("de.srt", SRT), ("en.VTT", VTT), ("bom.srt", b"\xef\xbb\xbf" + SRT)):
            with self.subTest(name=name):
                data, errors = validate_caption_file(_upload(name, content))
                self.assertEqual(errors, [])
                self.assertEqual(data, content)

    def test_other_extensions_are_refused(self):
        for name in ("captions.txt", "captions.html", "captions.srt.html", "captions"):
            with self.subTest(name=name):
                _data, errors = validate_caption_file(_upload(name, SRT))
                self.assertEqual(errors, ["Caption files must be .srt or .vtt."])

    def test_vtt_needs_its_header(self):
        _data, errors = validate_caption_file(_upload("en.vtt", b"00:01.000 --> 00:02.000\nHi\n"))
        self.assertIn("A .vtt file must start with WEBVTT.", errors)

    def test_a_file_without_timings_is_refused(self):
        _data, errors = validate_caption_file(_upload("en.srt", b"just some text\n"))
        self.assertTrue(any("No caption timings" in e for e in errors))

    def test_html_polyglot_is_refused(self):
        polyglot = SRT + b"<script>alert(document.cookie)</script>\n"
        _data, errors = validate_caption_file(_upload("en.srt", polyglot))
        self.assertIn("The caption file contains HTML that captions don't allow.", errors)
        _data, errors = validate_caption_file(_upload("en.vtt", b"<!DOCTYPE html>\n" + VTT))
        self.assertTrue(errors)

    def test_binary_utf16_and_non_utf8_are_refused(self):
        for content in (b"\x89PNG\r\n\x1a\n\x00\x00", SRT.decode().encode("utf-16"), "Größe".encode("latin-1") + SRT):
            with self.subTest(content=content[:8]):
                _data, errors = validate_caption_file(_upload("en.srt", content))
                self.assertEqual(len(errors), 1)
                self.assertIn("UTF-8", errors[0])

    def test_empty_file_is_refused(self):
        _data, errors = validate_caption_file(_upload("en.srt", b"  \n"))
        self.assertEqual(errors, ["The caption file is empty."])

    def test_size_limit(self):
        with patch.object(validators, "MAX_CAPTION_FILE_SIZE", 64):
            _data, errors = validate_caption_file(_upload("en.srt", SRT * 4))
        self.assertEqual(len(errors), 1)
        self.assertIn("too large", errors[0])

    def test_caption_extension(self):
        self.assertEqual(caption_extension("a/b/DE.SRT"), "srt")
        self.assertEqual(caption_extension("x.vtt"), "vtt")
        self.assertEqual(caption_extension("x.txt"), "")
        self.assertEqual(caption_extension(None), "")


class GeneralMediaStillRefusesCaptionsTest(SimpleTestCase):
    def test_srt_and_vtt_are_not_media_library_types(self):
        self.assertNotIn("srt", ALL_ALLOWED_EXTENSIONS)
        self.assertNotIn("vtt", ALL_ALLOWED_EXTENSIONS)
        self.assertFalse(any("vtt" in m or "subrip" in m or m.startswith("text/") for m in ALL_ALLOWED_MIMES))

    def test_validate_file_rejects_a_caption(self):
        for name, content in (("de.srt", SRT), ("en.vtt", VTT)):
            with self.subTest(name=name):
                file_type, errors = validate_file(_upload(name, content))
                self.assertIsNone(file_type)
                self.assertEqual(errors, ["Unsupported or unrecognised file type."])
