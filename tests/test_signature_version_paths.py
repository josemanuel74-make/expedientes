from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from disciplinarios.app import create_app
from disciplinarios.db import close_db
from disciplinarios.views import build_unsigned_pdf


class SignatureVersionPathsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        with patch('disciplinarios.app.init_app'):
            self.app = create_app()
        self.app.config.update(TESTING=True, DATABASE=str(self.root / 'db.sqlite3'), PROJECT_ROOT=self.root)
        self.app.teardown_appcontext(close_db)
        self.db = sqlite3.connect(self.app.config['DATABASE'])
        self.addCleanup(self.db.close)
        self.db.executescript(Path('disciplinarios/schema.sql').read_text())
        self.db.execute("insert into students (id,full_name,course_name,group_name,guardians_name) values (1,'Prueba','ESO','1A','Prueba')")
        self.db.commit()
        self.template = self.root / '03 - Plantilla.docx'
        self.template.write_bytes(b'template')
        self.source = self.root / 'generated_docs/case-1/03 - Plantilla - 08 - v02.docx'
        self.source.parent.mkdir(parents=True)
        self.source.write_bytes(b'immutable-version')
        self.document = {'id': 1, 'output_path': str(self.source), 'template_name': self.template.name, 'case_id': 1}
        self.signature = {'id': 1, 'signer_name': 'Profesor prueba', 'pdf_path': None}
        self.case = {'student_id': 1}

    def convert(self, source, destination, *args):
        destination.mkdir(parents=True, exist_ok=True)
        result = destination / (source.stem + '.pdf')
        result.write_bytes(b'%PDF-fixture')
        return result

    def test_new_pdf_has_the_docx_version_name(self):
        with self.app.app_context(), patch('disciplinarios.views.get_case', return_value=self.case), \
             patch('disciplinarios.views.build_document_data', return_value={}), \
             patch('disciplinarios.views.generate_document'), \
             patch('disciplinarios.views.convert_docx_to_pdf', side_effect=self.convert) as converter:
            result = build_unsigned_pdf(self.document, self.signature)
        self.assertEqual(result.stem, self.source.stem)
        self.assertEqual(converter.call_args.args[0].name, self.source.name)

    def test_reviewed_pdf_is_reused_without_rebuilding_from_changed_case(self):
        target = self.source.parent / 'pdf' / self.source.with_suffix('.pdf').name
        target.parent.mkdir()
        target.write_bytes(b'%PDF-reviewed')
        with self.app.app_context(), patch('disciplinarios.views.convert_docx_to_pdf') as converter:
            result = build_unsigned_pdf(self.document, {**self.signature, 'pdf_path': str(target)})
        self.assertEqual(result, target)
        self.assertEqual(result.read_bytes(), b'%PDF-reviewed')
        converter.assert_not_called()

    def test_shared_legacy_pdf_is_not_overwritten_or_reused(self):
        legacy = self.source.parent / 'pdf' / '03 - Plantilla.pdf'
        legacy.parent.mkdir()
        legacy.write_bytes(b'%PDF-keep-old')
        with self.app.app_context(), patch('disciplinarios.views.get_case', return_value=self.case), \
             patch('disciplinarios.views.build_document_data', return_value={}), \
             patch('disciplinarios.views.generate_document'), \
             patch('disciplinarios.views.convert_docx_to_pdf', side_effect=self.convert):
            result = build_unsigned_pdf(self.document, {**self.signature, 'pdf_path': str(legacy)})
        self.assertNotEqual(result, legacy)
        self.assertEqual(legacy.read_bytes(), b'%PDF-keep-old')


if __name__ == '__main__':
    unittest.main()
