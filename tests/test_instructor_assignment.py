from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from disciplinarios.app import create_app
from disciplinarios.db import close_db
from disciplinarios.views import get_case_field_overrides, save_case_field_overrides


NEW = {'name': 'Profesor Nuevo', 'raw_name': 'Nuevo, Profesor', 'email': 'new@example.test', 'search': 'profesor nuevo'}
OLD = {'name': 'Profesor Anterior', 'raw_name': 'Anterior, Profesor', 'email': 'old@example.test', 'search': 'profesor anterior'}


class InstructorAssignmentTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.template_name = 'Documento prueba.docx'
        (self.root / self.template_name).write_bytes(b'template-fixture')
        with patch('disciplinarios.app.init_app'):
            self.app = create_app()
        self.app.config.update(TESTING=True, SESSION_COOKIE_SECURE=False,
                               PROJECT_ROOT=self.root, DATABASE=str(self.root / 'test.sqlite3'),
                               GENERATED_DOCS_DIR=str(self.root / 'generated_docs'))
        self.app.teardown_appcontext(close_db)
        self.db = sqlite3.connect(self.app.config['DATABASE'])
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.db.executescript(Path('disciplinarios/schema.sql').read_text())
        self.db.executemany('INSERT INTO users (id, username, email, role) VALUES (?, ?, ?, ?)',
                            [(1, 'admin', 'admin@example.test', 'admin'),
                             (2, 'new', NEW['email'], 'instructor'), (3, 'old', OLD['email'], 'instructor')])
        self.db.execute("INSERT INTO students (id, full_name, course_name, group_name, guardians_name) VALUES (1, 'Alumno prueba', 'ESO', '1A', 'Familia prueba')")
        self.db.execute("""INSERT INTO cases (id, case_number, student_id, status, fact_known_date,
            facts_date, opening_date, facts_summary, instructor_name, instructor_email)
            VALUES (1, 'TEST', 1, 'iniciado', '2026-12-01', '2026-12-01', '2026-12-01', 'Prueba', ?, ?)""", (NEW['name'], NEW['email']))
        self.db.execute("INSERT INTO case_field_values (case_id,field_name,field_value) VALUES (1,'nombreInstructor',?)", (OLD['name'],))
        self.db.commit()
        self.client = self.app.test_client()
        self.login(1)
        self.mock('disciplinarios.views.load_instructors_from_excel', return_value=[NEW, OLD])
        self.mock('disciplinarios.views.find_instructor', side_effect=self.lookup)
        self.mock('disciplinarios.auth.find_instructor', side_effect=self.lookup)
        self.mock('disciplinarios.views.template_fields', return_value=['nombreInstructor'])
        self.document = self.mock('disciplinarios.views.generate_document')
        self.assignment_mail = self.mock('disciplinarios.views.send_instructor_assignment_email')
        self.login_mail = self.mock('disciplinarios.auth.send_email_message', return_value=True)
        self.mock('disciplinarios.views.ensure_signature_request', return_value=(None, None))

    def mock(self, target, **kwargs):
        item = patch(target, **kwargs)
        self.addCleanup(item.stop)
        return item.start()

    def lookup(self, root, key):
        return next((p for p in (NEW, OLD) if key in (p['name'], p['raw_name'], p['email'])), None)

    def login(self, user_id):
        with self.client.session_transaction() as session:
            session.clear()
            session.update(user_id=user_id, csrf_token='test')

    def generate(self, **fields):
        return self.client.post('/cases/1/generate', data={'csrf_token': 'test', 'template_name': self.template_name, **fields})

    def test_old_override_is_ignored_but_other_defaults_remain(self):
        self.db.execute("INSERT INTO case_field_values (case_id,field_name,field_value) VALUES (1,'propuesta','Conservar')")
        self.db.commit()
        with self.app.app_context():
            self.assertEqual(get_case_field_overrides(1), {'propuesta': 'Conservar'})
            save_case_field_overrides(1, {'nombreInstructor': 'No guardar', 'hechos': 'Hechos prueba'})
            self.assertNotIn('nombreInstructor', get_case_field_overrides(1))
            self.assertEqual(get_case_field_overrides(1)['hechos'], 'Hechos prueba')

    def test_document_uses_current_assignment_without_restoring_old_default(self):
        self.assertEqual(self.generate().status_code, 302)
        self.assertEqual(self.document.call_args.args[2]['nombreInstructor'], NEW['name'])
        self.assertEqual(self.db.execute('select instructor_email from cases where id=1').fetchone()[0], NEW['email'])
        self.assignment_mail.assert_not_called()

    def test_old_open_form_cannot_reassign_instructor(self):
        self.assertEqual(self.generate(nombreInstructor=OLD['name']).status_code, 302)
        self.assertEqual(self.document.call_args.args[2]['nombreInstructor'], NEW['name'])
        self.assertEqual(self.db.execute('select instructor_email from cases where id=1').fetchone()[0], NEW['email'])
        self.assignment_mail.assert_not_called()

    def test_empty_case_can_still_choose_first_instructor_in_document(self):
        self.db.execute("update cases set instructor_name='', instructor_email='' where id=1")
        self.db.commit()
        self.assertEqual(self.generate(nombreInstructor=NEW['name']).status_code, 302)
        self.assertEqual(self.db.execute('select instructor_email from cases where id=1').fetchone()[0], NEW['email'])
        self.assignment_mail.assert_called_once_with(NEW['name'], NEW['email'], 'TEST')

    def test_edit_assignment_removes_legacy_name_and_records_change(self):
        self.db.execute('update cases set instructor_name=?, instructor_email=? where id=1', (OLD['name'], OLD['email']))
        self.db.commit()
        response = self.client.post('/cases/1/edit', data={'csrf_token': 'test', 'case_number': 'TEST', 'student_id': '1',
            'status': 'iniciado', 'fact_known_date': '2026-12-01', 'opening_date': '2026-12-01',
            'facts_date': '2026-12-01', 'facts_summary': 'Prueba', 'notes': '', 'instructor_name': NEW['name']})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.db.execute("select count(*) from case_field_values where field_name='nombreInstructor'").fetchone()[0], 0)
        self.assignment_mail.assert_called_once_with(NEW['name'], NEW['email'], 'TEST')
        self.assertIn(NEW['email'], self.db.execute("select details from audit_logs where action='update'").fetchone()[0])

    def test_new_instructor_can_request_code_after_generating_document(self):
        self.generate()
        with self.client.session_transaction() as session:
            session.clear()
            session['csrf_token'] = 'test'
        response = self.client.post('/login', data={'csrf_token': 'test', 'email': NEW['email'], 'action': 'request'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.db.execute('select email from login_tokens').fetchone()[0], NEW['email'])
        self.login_mail.assert_called_once()
        self.assertEqual(self.login_mail.call_args.args[0], NEW['email'])

    def test_previous_instructor_cannot_generate_document_after_reassignment(self):
        self.login(3)
        self.assertEqual(self.generate().status_code, 302)
        self.document.assert_not_called()


if __name__ == '__main__':
    unittest.main()
