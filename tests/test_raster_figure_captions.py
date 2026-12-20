from pathlib import Path
import tempfile
import unittest

import pymupdf as fitz

from paperlocale.safe_text import prepare_source_layer, safe_erase_rectangles
from paperlocale.source_layout import extract_layout, load_plan, save_json, units_from_plan


_FIGURE = [37, 70, 565, 466]
_DETECTIONS = [
    {'page': 1, 'kind': 'figure', 'rect': _FIGURE},
    {'page': 1, 'kind': 'figure_caption', 'rect': [39, 408, 291, 441]},
    {'page': 1, 'kind': 'figure_caption', 'rect': [306, 408, 563, 441]},
]


def _source(path, *, vector_tail=False, separate_text=False):
    with fitz.open() as document:
        page = document.new_page(width=600, height=800)
        image = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 520, 320), False)
        image.clear_with(215)
        page.insert_image((40, 82, 562, 407), pixmap=image, keep_proportion=False)
        page.insert_text((86, 172), 'Original panel label', fontsize=10)
        page.insert_text((40, 421), 'Extended Data Fig. 1 | Daily field measurements.', fontsize=8)
        page.insert_text((40, 433), 'Symbols indicate sampling locations.', fontsize=8)
        page.insert_text((308, 421), 'Shading continues the caption in this column.', fontsize=8)
        page.insert_text((308, 433), 'Basemap data cover all study sites.', fontsize=8)
        if vector_tail:
            page.draw_line((298, 404), (298, 445), width=.4)
        if separate_text:
            page.insert_text((42, 454), 'Separate panel note', fontsize=8)
        document.save(path)


class RasterFigureCaptionTests(unittest.TestCase):
    def test_two_caption_columns_recover_without_cropping_the_raster_or_panel_labels(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'raster-figure.pdf'
            _source(source)
            plan = extract_layout(source, _DETECTIONS, paragraph=True)
            self.assertEqual(plan['raster_figure_caption_revision'], 1)
            captions = [b for b in plan['blocks'] if b['kind'] == 'caption']
            self.assertEqual(len(captions), 2)
            units = units_from_plan(plan, paragraph=True)
            self.assertEqual(sum(len(u['frames']) for u in units), 2)
            self.assertIn('Shading continues', ' '.join(u['source'] for u in units))
            self.assertTrue(any(b['text'].startswith('Extended Data Fig. 1') for b in captions))
            self.assertTrue(any(b['text'].startswith('Shading continues') for b in captions))
            self.assertTrue(any(b['text'] == 'Original panel label' and b['kind'] == 'figure'
                                for b in plan['blocks']))
            protection = [p for p in plan['protected_regions'] if p['kind'] == 'figure']
            self.assertTrue(any(fitz.Rect(r['rect']).contains(fitz.Rect(40, 82, 562, 407))
                                for r in protection))
            self.assertFalse(any(fitz.Rect(r['rect']).intersects(fitz.Rect(b['rect']))
                                 for r in protection for b in captions))
            editable = [p for b in captions for p in b['parts']]
            erase = safe_erase_rectangles(editable, protection, source)
            clean = prepare_source_layer(source, editable, protection, erase)
            with fitz.open(stream=clean, filetype='pdf') as cleaned, fitz.open(source) as original:
                self.assertEqual(cleaned[0].get_text().strip(), 'Original panel label')
                bounds = fitz.Rect(40, 82, 562, 407)
                self.assertEqual(cleaned[0].get_pixmap(clip=bounds).digest,
                                 original[0].get_pixmap(clip=bounds).digest)

            legacy = extract_layout(source, _DETECTIONS, paragraph=True, raster_figure_captions=False)
            self.assertFalse(any(b['kind'] == 'caption' for b in legacy['blocks']))
            self.assertNotIn('raster_figure_caption_revision', legacy)
            for name, current in (('legacy', legacy), ('current', plan)):
                path = Path(directory) / f'{name}.json'
                save_json(path, current)
                self.assertEqual(load_plan(source, path, _DETECTIONS, paragraph=True)[0], current)

    def test_vector_art_or_unmatched_text_prevents_trimming(self):
        for evidence in ('vector_tail', 'separate_text'):
            with self.subTest(evidence=evidence), tempfile.TemporaryDirectory() as directory:
                source = Path(directory) / 'mixed-figure.pdf'
                _source(source, **{evidence: True})
                plan = extract_layout(source, _DETECTIONS, paragraph=True)
                self.assertIn({'page': 1, 'kind': 'figure', 'rect': _FIGURE}, plan['protected_regions'])
                self.assertFalse(any(b['kind'] == 'caption' for b in plan['blocks']))
