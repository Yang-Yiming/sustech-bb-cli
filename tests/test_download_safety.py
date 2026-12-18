"""Offline unit tests for safe attachment downloads (Issue #2).

Run from the repository root:
    python -m unittest discover -s tests -v

All HTTP interactions go through ``httpx.MockTransport`` — no network access.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx
from click.testing import CliRunner

from bb_cli.client import BBClient
from bb_cli.commands.download import (
    _plan_filenames,
    _sanitize_filename,
    download,
)


class _ChunkStream(httpx.SyncByteStream):
    """Byte stream that yields chunks, optionally raising mid-transfer."""

    def __init__(self, chunks, exc=None, on_chunk=None):
        self._chunks = list(chunks)
        self._exc = exc
        self._on_chunk = on_chunk

    def __iter__(self):
        for chunk in self._chunks:
            if self._on_chunk is not None:
                self._on_chunk()
            yield chunk
        if self._exc is not None:
            raise self._exc

    def close(self):
        pass


def _make_client(handler) -> BBClient:
    client = BBClient([{"name": "sess", "value": "x", "domain": "bb.test"}])
    client._client.close()
    client._client = httpx.Client(
        base_url="http://bb.test/learn/api/public/v1",
        transport=httpx.MockTransport(handler),
        timeout=10,
    )
    return client


class DownloadFileAtomicTests(unittest.TestCase):
    """BBClient.download_file writes atomically and never truncates dest."""

    def test_read_error_preserves_existing_file_and_cleans_temp(self):
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "slides.pdf"
            dest.write_bytes(b"ORIGINAL")

            def handler(request):
                return httpx.Response(
                    200,
                    stream=_ChunkStream(
                        [b"x" * 8192], exc=httpx.ReadError("connection dropped")
                    ),
                    headers={"Content-Length": str(8 + 8192 + 1000)},
                )

            client = _make_client(handler)
            with self.assertRaises(httpx.ReadError):
                client.download_file(
                    "/courses/c/contents/i/attachments/a/download", dest
                )

            self.assertEqual(dest.read_bytes(), b"ORIGINAL")
            self.assertEqual([p.name for p in Path(td).iterdir()], ["slides.pdf"])

    def test_keyboard_interrupt_preserves_existing_file_and_cleans_temp(self):
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "slides.pdf"
            dest.write_bytes(b"ORIGINAL")

            def handler(request):
                return httpx.Response(
                    200,
                    stream=_ChunkStream([b"PARTIAL"], exc=KeyboardInterrupt()),
                )

            client = _make_client(handler)
            with self.assertRaises(KeyboardInterrupt):
                client.download_file("/x", dest)

            self.assertEqual(dest.read_bytes(), b"ORIGINAL")
            self.assertEqual([p.name for p in Path(td).iterdir()], ["slides.pdf"])

    def test_uses_unique_temp_file_in_same_dir_then_replaces_after_close(self):
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "slides.pdf"
            dest.write_bytes(b"OLD")
            observed = {}

            def on_chunk():
                names = sorted(p.name for p in Path(td).iterdir())
                if "names" not in observed:
                    observed["names"] = names
                    observed["dest_during"] = dest.read_bytes()

            def handler(request):
                return httpx.Response(
                    200, stream=_ChunkStream([b"NEW-", b"DATA"], on_chunk=on_chunk)
                )

            client = _make_client(handler)
            client.download_file("/x", dest)

            self.assertEqual(dest.read_bytes(), b"NEW-DATA")
            # While streaming: the original dest is untouched and a temp file
            # (.part) lives in the same directory as dest.
            self.assertEqual(observed["dest_during"], b"OLD")
            temp_names = [n for n in observed["names"] if n != "slides.pdf"]
            self.assertEqual(len(temp_names), 1)
            self.assertTrue(temp_names[0].endswith(".part"))
            # After completion: only the final file remains.
            self.assertEqual([p.name for p in Path(td).iterdir()], ["slides.pdf"])

    def test_creates_new_file_when_dest_missing(self):
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "sub" / "fresh.pdf"

            def handler(request):
                return httpx.Response(200, content=b"FRESH")

            client = _make_client(handler)
            client.download_file("/x", dest)

            self.assertEqual(dest.read_bytes(), b"FRESH")
            self.assertEqual([p.name for p in dest.parent.iterdir()], ["fresh.pdf"])

    def test_content_length_mismatch_is_failure_and_preserves_dest(self):
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "broken.pdf"
            dest.write_bytes(b"ORIGINAL")

            def handler(request):
                return httpx.Response(
                    200,
                    stream=_ChunkStream([b"short"]),
                    headers={"Content-Length": "100"},
                )

            client = _make_client(handler)
            with self.assertRaises(httpx.RemoteProtocolError):
                client.download_file("/x", dest)

            self.assertEqual(dest.read_bytes(), b"ORIGINAL")
            self.assertEqual([p.name for p in Path(td).iterdir()], ["broken.pdf"])


class FilenamePlanningTests(unittest.TestCase):
    def test_sanitize_replaces_invalid_chars_and_separators(self):
        self.assertEqual(_sanitize_filename("A:B.pdf"), "A_B.pdf")
        self.assertEqual(_sanitize_filename("A?B.pdf"), "A_B.pdf")
        self.assertEqual(_sanitize_filename("..\\..\\evil.txt"), ".._.._evil.txt")
        self.assertEqual(_sanitize_filename("../../evil.txt"), ".._.._evil.txt")
        self.assertEqual(_sanitize_filename("file.pdf. "), "file.pdf")
        self.assertEqual(_sanitize_filename(""), "unknown")
        self.assertEqual(_sanitize_filename("CON.pdf"), "_CON.pdf")

    def test_same_sanitized_name_gets_attachment_id_and_keeps_extension(self):
        planned = _plan_filenames([
            {"id": "att_1", "fileName": "A:B.pdf"},
            {"id": "att_2", "fileName": "A?B.pdf"},
        ])
        names = [name for _, name in planned]
        self.assertEqual(len(set(n.casefold() for n in names)), 2)
        self.assertTrue(all(n.endswith(".pdf") for n in names))
        self.assertIn("A_B_att_1.pdf", names)
        self.assertIn("A_B_att_2.pdf", names)

    def test_case_only_collision_gets_attachment_id_and_keeps_extension(self):
        planned = _plan_filenames([
            {"id": "att_a", "fileName": "Report.pdf"},
            {"id": "att_b", "fileName": "report.pdf"},
        ])
        names = [name for _, name in planned]
        self.assertEqual(len(set(n.casefold() for n in names)), 2)
        self.assertTrue(all(n.endswith(".pdf") for n in names))

    def test_unique_name_is_left_unchanged(self):
        planned = _plan_filenames([{"id": "att_1", "fileName": "slides.pdf"}])
        self.assertEqual([name for _, name in planned], ["slides.pdf"])


class DownloadCommandTests(unittest.TestCase):
    """End-to-end `bb download` behaviour against a mocked Blackboard API."""

    def _run(
        self,
        out_dir: Path,
        attachments,
        files,
        extra_args=(),
        *,
        target="_doc_1",
        course_id="course_1",
        content_id="_doc_1",
        context=None,
        requests=None,
    ):
        ctx = context if context is not None else {
            "course_id": course_id,
            "last_ls": [],
        }
        prefix = f"/learn/api/public/v1/courses/{course_id}/contents/{content_id}"

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if requests is not None:
                requests.append(path)
            if path == prefix:
                return httpx.Response(
                    200, json={"id": content_id, "title": "Week 1"}
                )
            if path == f"{prefix}/attachments":
                return httpx.Response(
                    200, json={"results": attachments, "paging": {}}
                )
            att_prefix = f"{prefix}/attachments/"
            if path.startswith(att_prefix) and path.endswith("/download"):
                att_id = path[len(att_prefix):-len("/download")]
                if att_id in files:
                    return httpx.Response(200, content=files[att_id])
                return httpx.Response(404)
            return httpx.Response(404)

        client = _make_client(handler)
        with mock.patch(
            "bb_cli.commands.download.ensure_authenticated",
            return_value=[{"name": "sess", "value": "x", "domain": "bb.test"}],
        ), mock.patch(
            "bb_cli.commands.download.BBClient", return_value=client
        ), mock.patch(
            "bb_cli.commands.download.load_context", return_value=ctx
        ):
            return CliRunner().invoke(
                download,
                [target, course_id, "-o", str(out_dir), *extra_args],
            )

    def test_sanitized_collisions_both_saved_with_extension(self):
        attachments = [
            {"id": "att_1", "fileName": "A:B.pdf"},
            {"id": "att_2", "fileName": "A?B.pdf"},
        ]
        files = {"att_1": b"ONE", "att_2": b"TWO"}
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            result = self._run(out, attachments, files)
            self.assertEqual(result.exit_code, 0, result.output)
            names = sorted(p.name for p in out.iterdir())
            self.assertEqual(len(names), 2)
            self.assertEqual(len(set(n.casefold() for n in names)), 2)
            self.assertTrue(all(n.endswith(".pdf") for n in names))
            by_content = {p.read_bytes(): p.name for p in out.iterdir()}
            self.assertEqual(
                set(by_content.values()),
                {"A_B_att_1.pdf", "A_B_att_2.pdf"},
            )
            self.assertEqual(by_content[b"ONE"], "A_B_att_1.pdf")
            self.assertEqual(by_content[b"TWO"], "A_B_att_2.pdf")
            self.assertIn("Downloaded 2 file(s)", result.output)

    def test_case_only_collisions_both_saved_with_extension(self):
        attachments = [
            {"id": "att_a", "fileName": "Report.pdf"},
            {"id": "att_b", "fileName": "report.pdf"},
        ]
        files = {"att_a": b"FIRST", "att_b": b"SECOND"}
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            result = self._run(out, attachments, files)
            self.assertEqual(result.exit_code, 0, result.output)
            names = [p.name for p in out.iterdir()]
            self.assertEqual(len(names), 2)
            self.assertEqual(len(set(n.casefold() for n in names)), 2)
            self.assertTrue(all(n.endswith(".pdf") for n in names))
            self.assertEqual(
                {p.read_bytes() for p in out.iterdir()}, {b"FIRST", b"SECOND"}
            )

    def test_existing_file_is_not_overwritten(self):
        attachments = [{"id": "att1", "fileName": "slides.pdf"}]
        files = {"att1": b"NEW-CONTENT"}
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            out.mkdir()
            (out / "slides.pdf").write_bytes(b"OLD-USER-FILE")
            result = self._run(out, attachments, files)
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertEqual((out / "slides.pdf").read_bytes(), b"OLD-USER-FILE")
            self.assertEqual([p.name for p in out.iterdir()], ["slides.pdf"])
            self.assertIn("Skipped existing file: slides.pdf", result.output)
            self.assertIn("Downloaded 0 file(s)", result.output)

    def test_existing_file_different_case_is_not_overwritten(self):
        attachments = [{"id": "att1", "fileName": "slides.pdf"}]
        files = {"att1": b"NEW-CONTENT"}
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            out.mkdir()
            (out / "Slides.PDF").write_bytes(b"OLD-USER-FILE")
            result = self._run(out, attachments, files)
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertEqual((out / "Slides.PDF").read_bytes(), b"OLD-USER-FILE")
            self.assertEqual([p.name for p in out.iterdir()], ["Slides.PDF"])
            self.assertIn("Downloaded 0 file(s)", result.output)

    def test_traversal_filename_stays_inside_output_dir(self):
        attachments = [{"id": "att1", "fileName": "..\\..\\evil.txt"}]
        files = {"att1": b"PAYLOAD"}
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            result = self._run(out, attachments, files)
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertEqual([p.name for p in Path(td).iterdir()], ["out"])
            self.assertEqual(
                [p.name for p in out.iterdir()], [".._.._evil.txt"]
            )
            self.assertEqual((out / ".._.._evil.txt").read_bytes(), b"PAYLOAD")

    def test_mixed_existing_and_new_colliding_attachments(self):
        attachments = [
            {"id": "att_1", "fileName": "A:B.pdf"},
            {"id": "att_2", "fileName": "A?B.pdf"},
        ]
        files = {"att_1": b"ONE", "att_2": b"TWO"}
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            out.mkdir()
            (out / "A_B_att_1.pdf").write_bytes(b"KEEP-ME")
            result = self._run(out, attachments, files)
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertEqual((out / "A_B_att_1.pdf").read_bytes(), b"KEEP-ME")
            self.assertEqual((out / "A_B_att_2.pdf").read_bytes(), b"TWO")
            self.assertIn("Downloaded 1 file(s)", result.output)
            self.assertIn("Skipped existing file: A_B_att_1.pdf", result.output)

    def test_att_id_uses_full_list_plan_for_colliding_names(self):
        # Regression: --att-id must be applied AFTER planning names against
        # all attachments; otherwise att_2 alone would map to "A_B.pdf".
        attachments = [
            {"id": "att_1", "fileName": "A:B.pdf"},
            {"id": "att_2", "fileName": "A?B.pdf"},
        ]
        files = {"att_1": b"ONE", "att_2": b"TWO"}
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            result = self._run(
                out, attachments, files, extra_args=("--att-id", "att_2")
            )
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertEqual([p.name for p in out.iterdir()], ["A_B_att_2.pdf"])
            self.assertEqual((out / "A_B_att_2.pdf").read_bytes(), b"TWO")

    def test_att_id_sequential_downloads_of_colliding_attachments_do_not_skip(self):
        # Regression: downloading the two colliding attachments in separate
        # --att-id calls must not skip the second one as "existing".
        attachments = [
            {"id": "att_1", "fileName": "A:B.pdf"},
            {"id": "att_2", "fileName": "A?B.pdf"},
        ]
        files = {"att_1": b"ONE", "att_2": b"TWO"}
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            first = self._run(
                out, attachments, files, extra_args=("--att-id", "att_1")
            )
            self.assertEqual(first.exit_code, 0, first.output)
            self.assertIn("Downloaded 1 file(s)", first.output)
            second = self._run(
                out, attachments, files, extra_args=("--att-id", "att_2")
            )
            self.assertEqual(second.exit_code, 0, second.output)
            self.assertIn("Downloaded 1 file(s)", second.output)
            self.assertNotIn("Skipped existing", second.output)
            names = sorted(p.name for p in out.iterdir())
            self.assertEqual(names, ["A_B_att_1.pdf", "A_B_att_2.pdf"])
            self.assertEqual((out / "A_B_att_1.pdf").read_bytes(), b"ONE")
            self.assertEqual((out / "A_B_att_2.pdf").read_bytes(), b"TWO")

    def test_att_id_sequential_in_reverse_order_also_works(self):
        attachments = [
            {"id": "att_1", "fileName": "A:B.pdf"},
            {"id": "att_2", "fileName": "A?B.pdf"},
        ]
        files = {"att_1": b"ONE", "att_2": b"TWO"}
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            for att_id, _ in (("att_2", b"TWO"), ("att_1", b"ONE")):
                result = self._run(
                    out, attachments, files, extra_args=("--att-id", att_id)
                )
                self.assertEqual(result.exit_code, 0, result.output)
                self.assertIn("Downloaded 1 file(s)", result.output)
            names = sorted(p.name for p in out.iterdir())
            self.assertEqual(names, ["A_B_att_1.pdf", "A_B_att_2.pdf"])
            self.assertEqual((out / "A_B_att_1.pdf").read_bytes(), b"ONE")
            self.assertEqual((out / "A_B_att_2.pdf").read_bytes(), b"TWO")

    def test_unknown_att_id_reports_no_attachments(self):
        attachments = [{"id": "att_1", "fileName": "slides.pdf"}]
        files = {"att_1": b"ONE"}
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            result = self._run(
                out, attachments, files, extra_args=("--att-id", "missing")
            )
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertIn("No attachments found", result.output)
            self.assertFalse(out.exists())

    def test_explicit_other_course_row_number_does_not_use_stale_last_ls(self):
        # Regression: cached last_ls belongs to course_1, explicit COURSE_ID
        # is course_2 -> row "1" must NOT resolve to course_1's cached item.
        attachments = [{"id": "att_2", "fileName": "slides.pdf"}]
        files = {"att_2": b"COURSE-TWO"}
        context = {
            "course_id": "course_1",
            "last_ls": [{"id": "_doc_1", "title": "Week 1", "type": ""}],
        }
        requests: list[str] = []
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            result = self._run(
                out,
                attachments,
                files,
                target="1",
                course_id="course_2",
                content_id="_doc_2",
                context=context,
                requests=requests,
            )
            self.assertNotEqual(result.exit_code, 0)
            self.assertIn("bb cd course_2", result.output)
            self.assertIn("bb ls", result.output)
            self.assertIn("explicit content ID", result.output)
            self.assertEqual(requests, [])
            self.assertFalse(out.exists())

    def test_explicit_other_course_name_does_not_use_stale_last_ls(self):
        attachments = [{"id": "att_2", "fileName": "slides.pdf"}]
        files = {"att_2": b"COURSE-TWO"}
        context = {
            "course_id": "course_1",
            "last_ls": [{"id": "_doc_1", "title": "Week 1", "type": ""}],
        }
        requests: list[str] = []
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            result = self._run(
                out,
                attachments,
                files,
                target="Week 1",
                course_id="course_2",
                content_id="_doc_2",
                context=context,
                requests=requests,
            )
            self.assertNotEqual(result.exit_code, 0)
            self.assertIn("bb cd course_2", result.output)
            self.assertIn("bb ls", result.output)
            self.assertEqual(requests, [])
            self.assertFalse(out.exists())

    def test_explicit_other_course_without_cache_prompts_cd_then_ls(self):
        attachments = [{"id": "att_2", "fileName": "slides.pdf"}]
        files = {"att_2": b"COURSE-TWO"}
        context = {"course_id": "course_1", "last_ls": []}
        requests: list[str] = []
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            result = self._run(
                out,
                attachments,
                files,
                target="1",
                course_id="course_2",
                content_id="_doc_2",
                context=context,
                requests=requests,
            )
            self.assertNotEqual(result.exit_code, 0)
            self.assertIn("bb cd course_2", result.output)
            self.assertIn("bb ls", result.output)
            self.assertEqual(requests, [])
            self.assertFalse(out.exists())

    def test_explicit_content_id_still_works_for_other_course(self):
        attachments = [{"id": "att_2", "fileName": "slides.pdf"}]
        files = {"att_2": b"COURSE-TWO"}
        context = {
            "course_id": "course_1",
            "last_ls": [{"id": "_doc_1", "title": "Week 1", "type": ""}],
        }
        requests: list[str] = []
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            result = self._run(
                out,
                attachments,
                files,
                target="_doc_2",
                course_id="course_2",
                content_id="_doc_2",
                context=context,
                requests=requests,
            )
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertEqual((out / "slides.pdf").read_bytes(), b"COURSE-TWO")
            self.assertIn(
                "/learn/api/public/v1/courses/course_2/contents/_doc_2",
                requests,
            )
            self.assertFalse(
                any("_doc_1" in path for path in requests), requests
            )

    def test_same_course_still_resolves_cached_row_number(self):
        attachments = [{"id": "att_1", "fileName": "slides.pdf"}]
        files = {"att_1": b"SAME-COURSE"}
        context = {
            "course_id": "course_1",
            "last_ls": [{"id": "_doc_1", "title": "Week 1", "type": ""}],
        }
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            result = self._run(
                out,
                attachments,
                files,
                target="1",
                course_id="course_1",
                content_id="_doc_1",
                context=context,
            )
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertEqual((out / "slides.pdf").read_bytes(), b"SAME-COURSE")

    def test_same_course_still_resolves_cached_name(self):
        attachments = [{"id": "att_1", "fileName": "slides.pdf"}]
        files = {"att_1": b"SAME-COURSE"}
        context = {
            "course_id": "course_1",
            "last_ls": [{"id": "_doc_1", "title": "Week 1", "type": ""}],
        }
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            result = self._run(
                out,
                attachments,
                files,
                target="Week 1",
                course_id="course_1",
                content_id="_doc_1",
                context=context,
            )
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertEqual((out / "slides.pdf").read_bytes(), b"SAME-COURSE")


if __name__ == "__main__":
    unittest.main()
