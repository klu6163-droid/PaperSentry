import io
import zipfile
import unittest

from papersentry.toc_workflow import (
    _extract_zip_entry_from_chunks,
    _figure_files,
    _first_figure_file,
    _image_suffix,
    _select_europe_pmc_record,
    is_science_advances_doi,
)


class _NonSeekableBytesIO(io.BytesIO):
    def seekable(self):
        return False

    def seek(self, *args, **kwargs):
        raise OSError("stream is not seekable")


def _streaming_zip(entries):
    target = _NonSeekableBytesIO()
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, payload in entries:
            archive.writestr(name, payload)
    return target.getvalue()


class AaasTocTests(unittest.TestCase):
    def test_science_advances_doi_is_strict(self):
        self.assertTrue(is_science_advances_doi("10.1126/sciadv.aef1962"))
        self.assertFalse(is_science_advances_doi("10.1126/science.aef1962"))

    def test_europe_pmc_match_requires_exact_open_access_doi(self):
        payload = {
            "resultList": {
                "result": [
                    {"doi": "10.1126/sciadv.wrong", "pmcid": "PMC1", "isOpenAccess": "Y", "inEPMC": "Y"},
                    {"doi": "10.1126/sciadv.aef1962", "pmcid": "PMC2", "isOpenAccess": "N", "inEPMC": "Y"},
                    {"doi": "10.1126/sciadv.aef1962", "pmcid": "PMC3", "isOpenAccess": "Y", "inEPMC": "Y"},
                ]
            }
        }
        self.assertEqual(_select_europe_pmc_record(payload, "10.1126/sciadv.aef1962")["pmcid"], "PMC3")

    def test_first_figure_uses_structured_graphic_href(self):
        xml = b'''<article xmlns:xlink="http://www.w3.org/1999/xlink"><body>
        <fig id="F1"><label>Fig. 1.</label><graphic xlink:href="sciadv.test-f1.jpg"/></fig>
        <fig id="F2"><graphic xlink:href="sciadv.test-f2.jpg"/></fig>
        </body></article>'''
        self.assertEqual(_first_figure_file(xml), "sciadv.test-f1.jpg")
        self.assertEqual(_figure_files(xml), ["sciadv.test-f1.jpg", "sciadv.test-f2.jpg"])

    def test_streaming_zip_stops_after_target_before_pdf(self):
        image = b"\xff\xd8\xff" + (b"image-data" * 300)
        archive = _streaming_zip([
            ("sciadv.test-f3.gif", b"GIF89a" + (b"x" * 100)),
            ("sciadv.test-f1.jpg", image),
            ("sciadv.test_sm.pdf", b"%PDF-1.7" + (b"private" * 2000)),
        ])
        chunks = (archive[index:index + 127] for index in range(0, len(archive), 127))
        payload, received, seen, selected = _extract_zip_entry_from_chunks(
            chunks,
            "sciadv.test-f1.jpg",
            accepted_stems={"sciadv.test-f1", "sciadv.test-f3"},
        )
        self.assertTrue(payload.startswith(b"GIF89a"))
        self.assertEqual(_image_suffix(payload), ".gif")
        self.assertEqual(seen, ["sciadv.test-f3.gif"])
        self.assertEqual(selected, "sciadv.test-f3.gif")
        self.assertLess(received, len(archive))

    def test_streaming_zip_accepts_same_figure_gif_thumbnail(self):
        gif = b"GIF89a" + (b"thumbnail" * 200)
        archive = _streaming_zip([
            ("sciadv.test-f1.gif", gif),
            ("paper.pdf", b"%PDF-1.7" + (b"pdf" * 5000)),
            ("sciadv.test-f1.jpg", bytes((0xFF, 0xD8, 0xFF)) + (b"image" * 300)),
        ])
        chunks = (archive[index:index + 64] for index in range(0, len(archive), 64))
        payload, received, seen, selected = _extract_zip_entry_from_chunks(
            chunks,
            "sciadv.test-f1.jpg",
        )
        self.assertEqual(payload, gif)
        self.assertEqual(selected, "sciadv.test-f1.gif")
        self.assertEqual(seen, ["sciadv.test-f1.gif"])
        self.assertLess(received, len(archive))

    def test_pdf_before_target_is_rejected_without_reading_payload(self):
        archive = _streaming_zip([
            ("paper.pdf", b"%PDF-1.7" + (b"pdf" * 5000)),
            ("figure.jpg", b"\xff\xd8\xff" + (b"image" * 300)),
        ])
        chunks = (archive[index:index + 64] for index in range(0, len(archive), 64))
        with self.assertRaisesRegex(ValueError, "PDF entry reached"):
            _extract_zip_entry_from_chunks(chunks, "figure.jpg")


if __name__ == "__main__":
    unittest.main()
