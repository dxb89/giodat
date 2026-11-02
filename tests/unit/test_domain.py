import pytest
from helpers import make_docx, make_pdf

from searchsvc.domain import (
    MIME_DOCX,
    MIME_MARKDOWN,
    MIME_PDF,
    MIME_TEXT,
    InitRequest,
    ValidationError,
    build_object_key,
    check_zip_limits,
    mime_compatible,
    parse_object_key,
    sanitize_filename,
    sniff_mime,
    validate_init,
)

SHA = "a" * 64


class TestSanitizeFilename:
    def test_strips_paths(self):
        assert sanitize_filename("../../etc/passwd") == "passwd"
        assert sanitize_filename("C:\\Users\\x\\report.pdf") == "report.pdf"

    def test_strips_control_chars_and_dots(self):
        assert sanitize_filename("re\x00po\nrt.pdf") == "report.pdf"
        assert sanitize_filename("  ..hidden.txt ") == "hidden.txt"

    def test_truncates_keeping_extension(self):
        name = sanitize_filename("a" * 500 + ".pdf", max_len=50)
        assert len(name) == 50 and name.endswith(".pdf")

    def test_empty_rejected(self):
        with pytest.raises(ValidationError):
            sanitize_filename("../")


class TestValidateInit:
    def ok(self, **kw):
        base: dict = dict(filename="r.pdf", size=10, mime=MIME_PDF, sha256=SHA)
        base.update(kw)
        return validate_init(InitRequest(**base), max_bytes=100)

    def test_valid(self):
        assert self.ok().filename == "r.pdf"

    @pytest.mark.parametrize("kw,code", [
        ({"size": 0}, "invalid_request"),
        ({"size": 101}, "too_large"),
        ({"mime": "application/x-msdownload", "filename": "a.exe"}, "unsupported_type"),
        ({"filename": "r.exe"}, "unsupported_type"),
        ({"sha256": "xyz"}, "invalid_request"),
    ])
    def test_invalid(self, kw, code):
        with pytest.raises(ValidationError) as exc:
            self.ok(**kw)
        assert exc.value.code == code

    def test_markdown_extensions(self):
        assert self.ok(filename="n.md", mime=MIME_MARKDOWN)

    def test_from_json_missing_field(self):
        with pytest.raises(ValidationError):
            InitRequest.from_json({"filename": "a.pdf"})


def test_object_key_roundtrip():
    key = build_object_key("acme", "0" * 32, 3)
    assert parse_object_key(key) == ("acme", "0" * 32, 3)


@pytest.mark.parametrize("key", ["acme/../x/v1", "acme/notahexid/v1", "x", "acme/" + "0" * 32 + "/1"])
def test_parse_object_key_rejects_foreign(key):
    with pytest.raises(ValidationError):
        parse_object_key(key)


class TestSniff:
    def test_pdf(self):
        assert sniff_mime(make_pdf(["hi"])[:100]) == MIME_PDF

    def test_docx_needs_whole_file(self):
        data = make_docx(["hello"])
        assert sniff_mime(data[:100]) is None
        assert sniff_mime(data[:100], data) == MIME_DOCX

    def test_plain_zip_is_not_docx(self):
        import io
        import zipfile
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("a.txt", "x")
        assert sniff_mime(buf.getvalue()[:10], buf.getvalue()) is None

    def test_text_and_binary(self):
        assert sniff_mime("héllo wörld".encode()) == MIME_TEXT
        assert sniff_mime(b"MZ\x90\x00\x03") is None

    def test_utf8_cut_at_window_end_still_text(self):
        data = ("x" * 10 + "é").encode()[:-1]
        assert sniff_mime(data) == MIME_TEXT

    def test_compatibility(self):
        assert mime_compatible(MIME_MARKDOWN, MIME_TEXT)
        assert not mime_compatible(MIME_PDF, MIME_TEXT)
        assert not mime_compatible(MIME_PDF, None)


class TestZipLimits:
    def _zip(self, files: dict[str, bytes]) -> bytes:
        import io
        import zipfile
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for n, d in files.items():
                zf.writestr(n, d)
        return buf.getvalue()

    def test_normal_docx_ok(self):
        assert check_zip_limits(make_docx(["hello world"])) is None

    def test_bomb_ratio(self):
        assert "ratio" in str(check_zip_limits(self._zip({"a": b"0" * 5_000_000})))

    def test_too_many_entries(self):
        data = self._zip({f"f{i}": b"x" for i in range(20)})
        assert "entries" in str(check_zip_limits(data, max_entries=10))

    def test_total_size(self):
        data = self._zip({"a": bytes(range(256)) * 400})
        assert "expands" in str(check_zip_limits(data, max_total=1000))

    def test_corrupt(self):
        assert check_zip_limits(b"PK\x03\x04garbage") == "corrupt archive"
