from __future__ import annotations

import base64
import hashlib
from datetime import date, datetime, timedelta
import io
from itertools import zip_longest
import json
from pathlib import Path
import re
import secrets
import shutil
import tempfile
import zipfile

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
import xlrd
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired

from .auth import ACTIVE_INSTRUCTOR_STATUSES, admin_required, login_required, send_email_message
from .db import get_db
from .discipline import load_snapshot, matching_reports, normalized, person_key
from .redaction import RedactionError, minimal_reports, private_json, render_synthesis, validate_synthesis
from .directory import (
    find_instructor,
    format_person_name,
    load_instructors_from_excel,
    load_instructors_from_fenicia_xls,
    normalize_email,
    teacher_directory_issues,
)
from .documents import (
    FIELD_HELP_TEXTS,
    FIELD_LABELS,
    MONTH_NAMES,
    build_document_data,
    generate_document,
    merge_document_data,
    template_candidates,
    template_fields,
)
from .signatures import (
    SignatureIntegrationError,
    build_firma_visible_text,
    build_signature_extra_params,
    build_signed_pdf_path,
    convert_docx_to_pdf,
    document_requires_signature,
    infer_signer,
)

main_bp = Blueprint("main", __name__)

SPECIAL_TEMPLATE_DOC_NUMBERS = {
    "00 - Informe del instructor.docx": "INF",
}
INSTRUCTOR_REPORT_DOC_NUMBER = "INF"
FINAL_COORDINATION_EMAIL = "elisamaria.sanchez@educacion.gob.es"
TEAMS_AUTOMATION_EMAIL = "josemanuel.rodriguez@edumelilla.es"
DIRECTION_REMINDER_EMAIL = "josemanuel.rodriguez@edumelilla.es"
DIRECTION_APPOINTMENT_REMINDER_HOURS = 2
FAMILY_SIGNED_DOCUMENT_LABELS = {
    "07": "Vista y Audiencia",
    "11": "Notificacion familias",
}

CASE_STATUSES = [
    ("iniciado", "01. Inicio de expediente"),
    ("notificado_inicio", "02. Notificación de inicio"),
    ("medidas_provisionales_propuesta", "03. Propuesta de medidas provisionales"),
    ("medidas_provisionales", "04. Medidas provisionales"),
    ("citacion", "05. Citación"),
    ("pliego_cargos", "06. Pliego de cargos"),
    ("audiencia", "07. Vista y audiencia"),
    ("notificado_propuesta_resolucion", "08. Notificación propuesta de resolución"),
    ("propuesta_resolucion", "09. Propuesta de resolución"),
    ("acuerdo_consejo_escolar", "10. Acuerdo Consejo Escolar"),
    ("notificado_familias", "11. Notificación familias"),
    ("notificado_inspeccion", "12. Notificación inspección"),
]

CORRECTION_TYPES = [
    ("", "Selecciona una corrección"),
    ("tareas_reparadoras", "Tareas reparadoras"),
    ("suspension_extraescolares", "Suspensión extraescolares"),
    ("cambio_grupo", "Cambio de grupo"),
    ("suspension_determinadas_clases", "Suspensión de determinadas clases"),
    ("suspension_asistencia_centro", "Suspensión de asistencia al centro"),
    ("cambio_centro", "Cambio de centro"),
]

DATE_FIELD_GROUPS = {
    "facts_date": {
        "label": "Fecha de los hechos",
        "day_field": "diaHechos",
        "month_field": "mesHechos",
    },
    "opening_date": {
        "label": "Fecha de apertura",
        "day_field": "fechaApertura",
        "month_field": "mesApertura",
    },
    "school_board_date": {
        "label": "Fecha del Consejo Escolar",
        "day_field": "diaConsejoEscolar",
        "month_field": "mesConsejoEscolar",
    },
    "hearing_date": {
        "label": "Fecha de vista y audiencia",
        "day_field": "diaVisita",
        "month_field": "mesVisita",
    },
}

NUMERIC_DOCUMENT_FIELDS = {
    "diasSuspension": {"label": "Días de suspensión", "min": 1},
    "diasExpulsionCautelar": {"label": "Días de expulsión cautelar", "min": 1, "max": 5},
}

DATETIME_FIELD_PATTERNS = {
    "fechaHoraCita": {
        "label": "Fecha y hora de la citación",
        "pattern": re.compile(r"^\d{2}/\d{2}/\d{4}\s+a\s+las\s+\d{2}:\d{2}$", re.IGNORECASE),
        "example": "27/04/2026 a las 13:30",
    }
}

AUTO_MANAGED_DOCUMENT_FIELDS = {
    "firmaVisible",
    "fechaInforme",
    "numeroExpediente",
}


def parse_manual_file(path: Path) -> tuple[str, list[dict]]:
    title = "Manual"
    sections: list[dict] = []
    current_section: dict | None = None

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("# "):
            title = line[2:].strip()
            continue
        if line.startswith("## "):
            current_section = {"title": line[3:].strip(), "items": []}
            sections.append(current_section)
            continue
        if current_section is None:
            current_section = {"title": "Resumen", "items": []}
            sections.append(current_section)

        item_type = "text"
        value = line
        if re.match(r"^\d+\.\s+", line):
            item_type = "ordered"
            value = re.sub(r"^\d+\.\s+", "", line)
        elif line.startswith("- "):
            item_type = "bullet"
            value = line[2:].strip()

        current_section["items"].append({"type": item_type, "value": value})

    return title, sections


def load_manual_for_role(role: str) -> tuple[str, list[dict]]:
    project_root = Path(current_app.config["PROJECT_ROOT"])
    manual_path = project_root / ("MANUAL_ADMIN.md" if role == "admin" else "MANUAL_INSTRUCTOR.md")
    return parse_manual_file(manual_path)


def log_action(action: str, entity_type: str, entity_id: int | None = None, details: str = ""):
    db = get_db()
    db.execute(
        """
        INSERT INTO audit_logs (user_id, action, entity_type, entity_id, details)
        VALUES (?, ?, ?, ?, ?)
        """,
        (g.user["id"] if g.user else None, action, entity_type, entity_id, details),
    )
    db.commit()


def safe_filename(value: str) -> str:
    return re.sub(r'[^A-Za-z0-9._ -]+', "-", value).strip() or "documento"


def current_user_is_admin() -> bool:
    return bool(g.user and g.user["role"] == "admin")


def current_user_email() -> str:
    return normalize_email(g.user["email"]) if g.user else ""


def user_can_access_case(case_row) -> bool:
    if case_row is None:
        return False
    if current_user_is_admin():
        return True
    return normalize_email(case_row["instructor_email"] or "") == current_user_email()


def resolve_instructor_assignment(project_root: Path, instructor_name: str) -> tuple[str, str]:
    instructor = find_instructor(project_root, instructor_name)
    if not instructor:
        return format_person_name(instructor_name), ""
    return instructor["name"], instructor["email"]


def send_instructor_assignment_email(instructor_name: str, instructor_email: str, case_number: str) -> None:
    if not instructor_email:
        return
    login_url = f"{current_app.config['APP_BASE_URL'].rstrip('/')}{url_for('auth.login', email=instructor_email)}"
    send_email_message(
        instructor_email,
        "Nombramiento como instructor de expediente disciplinario",
        (
            f"Se te ha designado instructor del expediente {case_number}.\n\n"
            f"Puedes comenzar la instrucción desde esta dirección:\n{login_url}\n\n"
            "Solicita un código de acceso con tu correo y, una vez dentro, solo verás los expedientes en los que has sido designado instructor."
        ),
    )


def send_case_folder_request_email(case_row, student_row) -> bool:
    instructor_name = (case_row["instructor_name"] or "Sin instructor").strip()
    subject = (
        f"EXPEDIENTE_NUEVO|{case_row['case_number']}|"
        f"{student_row['full_name']}|{student_row['group_name']}|{instructor_name}"
    )
    return send_email_message(
        TEAMS_AUTOMATION_EMAIL,
        subject,
        (
            "Solicitud automática de creación de carpeta para Power Automate.\n\n"
            f"EXPEDIENTE={case_row['case_number']}\n"
            f"ALUMNO={student_row['full_name']}\n"
            f"GRUPO={student_row['group_name']}\n"
            f"INSTRUCTOR={instructor_name}\n"
            f"CORREO_INSTRUCTOR={case_row['instructor_email'] or ''}\n"
        ),
    )


def create_direction_appointment_token(case_id: int) -> str:
    token = secrets.token_urlsafe(24)
    payload = json.dumps({"type": "direction_appointment", "case_id": case_id}, ensure_ascii=False)
    db = get_db()
    db.execute(
        """
        INSERT INTO intermediate_store (id, payload, created_at)
        VALUES (?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(id) DO UPDATE SET payload = excluded.payload, created_at = CURRENT_TIMESTAMP
        """,
        (token, payload),
    )
    db.commit()
    return token


def load_direction_appointment_token(token: str):
    row = get_db().execute("SELECT payload FROM intermediate_store WHERE id = ?", (token,)).fetchone()
    if row is None:
        return None
    try:
        payload = json.loads(row["payload"])
    except json.JSONDecodeError:
        return None
    if payload.get("type") != "direction_appointment":
        return None
    case_id = payload.get("case_id")
    if not isinstance(case_id, int):
        return None
    return get_case(case_id)


def send_instruction_completed_email(instructor_name: str, instructor_email: str, case_number: str) -> None:
    if not instructor_email:
        return

    send_email_message(
        instructor_email,
        "Fin de la fase de instrucción del expediente disciplinario",
        (
            f"La fase de instrucción del expediente {case_number} ha quedado finalizada.\n\n"
            "Antes de salir, revisa que toda tu parte esté completa y lista para dirección.\n\n"
            "Podrás seguir entrando con tu correo y tu código de acceso cuando lo necesites."
        ),
    )


def send_final_coordination_email(case_row, student_row) -> None:
    token = create_direction_appointment_token(case_row["id"])
    appointment_url = (
        f"{current_app.config['APP_BASE_URL'].rstrip('/')}"
        f"{url_for('main.direction_appointment', token=token)}"
    )
    send_email_message(
        FINAL_COORDINATION_EMAIL,
        f"Expediente {case_row['case_number']} listo para cita con dirección",
        (
            "El instructor ha terminado y firmado el documento 09 del expediente disciplinario.\n\n"
            f"Alumno: {student_row['full_name']}\n"
            f"Grupo: {student_row['group_name']}\n"
            f"Expediente: {case_row['case_number']}\n\n"
            "Ya puede agendarse una cita con el director.\n\n"
            f"Para registrar la fecha y la hora de la cita, usa este enlace:\n{appointment_url}"
        ),
    )


def send_direction_signature_reminder_email(case_row, appointment_dt: datetime) -> None:
    recipient = current_app.config.get("SIGNATURE_ADMIN_EMAIL") or DIRECTION_REMINDER_EMAIL
    send_email_message(
        recipient,
        f"Recordatorio: firmar documento 11 del expediente {case_row['case_number']}",
        (
            "Hay una cita con dirección registrada y el documento 11 sigue pendiente de firma.\n\n"
            f"Alumno: {case_row['full_name']}\n"
            f"Grupo: {case_row['group_name']}\n"
            f"Expediente: {case_row['case_number']}\n"
            f"Cita: {appointment_dt.strftime('%d/%m/%Y a las %H:%M')}\n\n"
            "Conviene revisar y firmar el documento 11 antes de la cita."
        ),
    )


def send_instruction_deadline_reminder_email(case_row, days_remaining: int, deadline: date) -> None:
    instructor_email = normalize_email(case_row["instructor_email"] or "")
    if not instructor_email:
        return

    if days_remaining < 0:
        status_line = (
            f"El plazo orientativo de instrucción de 7 días venció el {deadline.strftime('%d/%m/%Y')}."
        )
    else:
        status_line = (
            f"Quedan {days_remaining} día(s) para el plazo orientativo de instrucción. Fecha límite: {deadline.strftime('%d/%m/%Y')}."
        )

    send_email_message(
        instructor_email,
        f"Recordatorio de instrucción del expediente {case_row['case_number']}",
        (
            f"Tienes pendiente la instrucción del expediente {case_row['case_number']}.\n\n"
            f"Alumno: {case_row['full_name']}\n"
            f"Grupo: {case_row['group_name']}\n"
            f"{status_line}\n\n"
            "Recuerda que debes completar la instrucción, recoger las declaraciones necesarias y firmar la documentación que corresponda."
        ),
    )


def maybe_send_instruction_deadline_reminders(cases_rows) -> None:
    today = date.today()
    db = get_db()

    for case in cases_rows:
        if case["status"] not in ACTIVE_INSTRUCTOR_STATUSES:
            continue
        instructor_email = normalize_email(case["instructor_email"] or "")
        if not instructor_email:
            continue
        opening_date = parse_iso_date(case["opening_date"])
        if not opening_date:
            continue

        deadline = opening_date + timedelta(days=7)
        days_remaining = (deadline - today).days
        if days_remaining > 2:
            continue

        reminder_kind = "overdue" if days_remaining < 0 else "warning"
        reminder_key = f"instruction_deadline_reminder:{reminder_kind}:{today.isoformat()}"
        already_sent = db.execute(
            """
            SELECT 1
            FROM audit_logs
            WHERE entity_type = 'case'
              AND entity_id = ?
              AND action = 'instruction_deadline_reminder'
              AND details = ?
            LIMIT 1
            """,
            (case["id"], reminder_key),
        ).fetchone()
        if already_sent:
            continue

        send_instruction_deadline_reminder_email(case, days_remaining, deadline)
        log_action("instruction_deadline_reminder", "case", case["id"], reminder_key)


def latest_document_is_signed(case_id: int, doc_number: str) -> bool:
    row = get_db().execute(
        """
        SELECT signature_requests.status AS signature_status
        FROM generated_documents
        LEFT JOIN signature_requests ON signature_requests.generated_document_id = generated_documents.id
        WHERE generated_documents.case_id = ?
          AND generated_documents.doc_number = ?
          AND generated_documents.is_latest = 1
        LIMIT 1
        """,
        (case_id, doc_number),
    ).fetchone()
    return bool(row and (row["signature_status"] or "") == "signed")


def maybe_send_direction_appointment_reminders(cases_rows) -> None:
    now = datetime.now()
    db = get_db()

    for case in cases_rows:
        appointment_raw = case["direction_appointment_at"] or ""
        if not appointment_raw:
            continue
        if latest_document_is_signed(case["id"], "11"):
            continue

        appointment_dt = None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M"):
            try:
                appointment_dt = datetime.strptime(appointment_raw, fmt)
                break
            except ValueError:
                continue
        if appointment_dt is None:
            continue

        reminder_at = appointment_dt - timedelta(hours=DIRECTION_APPOINTMENT_REMINDER_HOURS)
        if not (reminder_at <= now < appointment_dt):
            continue

        reminder_key = f"direction_appointment_reminder:{appointment_dt.isoformat()}"
        already_sent = db.execute(
            """
            SELECT 1
            FROM audit_logs
            WHERE entity_type = 'case'
              AND entity_id = ?
              AND action = 'direction_appointment_reminder'
              AND details = ?
            LIMIT 1
            """,
            (case["id"], reminder_key),
        ).fetchone()
        if already_sent:
            continue

        send_direction_signature_reminder_email(case, appointment_dt)
        db.execute(
            """
            UPDATE cases
            SET direction_appointment_reminder_sent_at = CURRENT_TIMESTAMP,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (case["id"],),
        )
        db.commit()
        log_action("direction_appointment_reminder", "case", case["id"], reminder_key)


def send_final_coordination_email_for_document(document) -> None:
    case = get_case(document["case_id"])
    student = get_db().execute(
        "SELECT * FROM students WHERE id = ?",
        (case["student_id"],),
    ).fetchone()
    if student is None:
        return
    send_final_coordination_email(case, student)
    get_db().execute(
        "UPDATE signature_requests SET coordination_email_sent_at = CURRENT_TIMESTAMP WHERE id = ?",
        (document["id"],),
    )
    get_db().commit()
    log_action("final_coordination_email", "document", document["case_id"], document["template_name"])


STATUS_LABELS = dict(CASE_STATUSES)
STATUS_LABELS.update(
    {
        "borrador": "01. Inicio de expediente",
        "cerrado": "Cerrado",
    }
)

FINAL_CASE_STATUS = "cerrado"

TEMPLATE_STATUS_MAP = {
    "01": "iniciado",
    "02": "notificado_inicio",
    "03": "medidas_provisionales_propuesta",
    "04": "medidas_provisionales",
    "05": "citacion",
    "06": "pliego_cargos",
    "07": "audiencia",
    "08": "notificado_propuesta_resolucion",
    "09": "propuesta_resolucion",
    "10": "acuerdo_consejo_escolar",
    "11": "notificado_familias",
    "12": "notificado_inspeccion",
}

DOCUMENT_FLOW = {
    "01": {"prev": []},
    "02": {"prev": ["01"]},
    "03": {"prev": ["02"]},
    "04": {"prev": ["03"]},
    "05": {"prev": ["02", "04"]},
    "06": {"prev": ["05"]},
    "07": {"prev": ["06"]},
    "08": {"prev": ["07"]},
    "09": {"prev": ["08"]},
    "10": {"prev": ["09"]},
    "11": {"prev": ["10"]},
    "12": {"prev": ["10"]},
}

ROLE_ALLOWED_DOCS = {
    "admin": {f"{number:02d}" for number in range(1, 13)} | {INSTRUCTOR_REPORT_DOC_NUMBER},
    "instructor": {f"{number:02d}" for number in range(1, 10)} | {INSTRUCTOR_REPORT_DOC_NUMBER},
}

AUDIT_ACTION_LABELS = {
    "create": "Alta",
    "update": "Edición",
    "generate": "Documento generado",
    "delete": "Borrado",
    "import": "Importación",
    "signature_request": "Firma solicitada",
    "sign": "Documento firmado",
    "download_docx": "DOCX descargado",
    "download_signed_pdf": "PDF firmado descargado",
    "download_zip": "ZIP descargado",
    "instruction_deadline_reminder": "Recordatorio de instrucción",
    "direction_appointment_reminder": "Recordatorio de firma previa a cita",
    "final_coordination_email": "Aviso a oficina",
    "upload_family_signed_pdf": "PDF de la familia aportado",
    "download_family_signed_pdf": "PDF de la familia descargado",
}


def full_guardians_name(row_values: list[str]) -> str:
    first = " ".join(
        part
        for part in [row_values[23], row_values[21], row_values[22]]
        if part
    ).strip()
    second = " ".join(
        part
        for part in [row_values[31], row_values[28], row_values[29]]
        if part
    ).strip()

    if first and second:
        return f"{first} / {second}"
    return first or second or "Pendiente"


def infer_is_minor(raw_birth_date: str) -> int:
    try:
        birth = datetime.strptime(raw_birth_date, "%d/%m/%Y").date()
    except ValueError:
        return 1

    today = date.today()
    years = today.year - birth.year - ((today.month, today.day) < (birth.month, birth.day))
    return 1 if years < 18 else 0


def import_students_from_excel(db, excel_path: Path) -> tuple[int, int, int]:
    book = xlrd.open_workbook(str(excel_path))
    sheet = book.sheet_by_index(0)
    imported = 0
    updated = 0
    unchanged = 0

    for row_index in range(5, sheet.nrows):
        values = [str(sheet.cell_value(row_index, column)).strip() for column in range(sheet.ncols)]
        if not values[0] or len(values) <= 33:
            continue

        full_name = values[0]
        course_name = values[14]
        group_name = values[16]
        guardians_name = full_guardians_name(values)
        contact_phone = values[25] or values[33] or values[10] or values[9]
        contact_email = values[24] or values[30] or values[13] or values[12]
        is_minor = infer_is_minor(values[7])

        student_data = {
            "full_name": full_name,
            "course_name": course_name,
            "group_name": group_name,
            "guardians_name": guardians_name,
            "contact_phone": contact_phone,
            "contact_email": contact_email,
            "is_minor": is_minor,
        }

        existing = db.execute(
            """
            SELECT * FROM students
            WHERE full_name = ? AND course_name = ? AND group_name = ?
            """,
            (full_name, course_name, group_name),
        ).fetchone()
        if existing:
            changed = any((existing[key] or "") != (value or "") for key, value in student_data.items())
            if changed:
                db.execute(
                    """
                    UPDATE students
                    SET full_name = ?, course_name = ?, group_name = ?, guardians_name = ?,
                        contact_phone = ?, contact_email = ?, is_minor = ?,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    (
                        full_name,
                        course_name,
                        group_name,
                        guardians_name,
                        contact_phone,
                        contact_email,
                        is_minor,
                        existing["id"],
                    ),
                )
                updated += 1
            else:
                unchanged += 1
            continue

        same_name_rows = db.execute(
            "SELECT * FROM students WHERE full_name = ?",
            (full_name,),
        ).fetchall()
        if len(same_name_rows) == 1:
            existing = same_name_rows[0]
            db.execute(
                """
                UPDATE students
                SET course_name = ?, group_name = ?, guardians_name = ?,
                    contact_phone = ?, contact_email = ?, is_minor = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (
                    course_name,
                    group_name,
                    guardians_name,
                    contact_phone,
                    contact_email,
                    is_minor,
                    existing["id"],
                ),
            )
            updated += 1
            continue

        db.execute(
            """
            INSERT INTO students (
                full_name, course_name, group_name, guardians_name,
                contact_phone, contact_email, is_minor
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                full_name,
                course_name,
                group_name,
                guardians_name,
                contact_phone,
                contact_email,
                is_minor,
            ),
        )
        imported += 1

    db.commit()
    return imported, updated, unchanged


def get_case(case_id: int):
    db = get_db()
    return db.execute(
        """
        SELECT cases.*, students.full_name, students.course_name, students.group_name, students.guardians_name
        FROM cases
        JOIN students ON students.id = cases.student_id
        WHERE cases.id = ?
        """,
        (case_id,),
    ).fetchone()


def get_case_field_overrides(case_id: int) -> dict[str, str]:
    db = get_db()
    rows = db.execute(
        "SELECT field_name, field_value FROM case_field_values WHERE case_id = ? AND field_name != 'nombreInstructor'",
        (case_id,),
    ).fetchall()
    return {row["field_name"]: row["field_value"] for row in rows}


def get_case_documents(case_id: int):
    rows = get_db().execute(
        """
        SELECT generated_documents.*, users.display_name, users.email,
               signature_requests.id AS signature_request_id,
               signature_requests.signer_name,
               signature_requests.signer_email,
               signature_requests.signer_role,
               signature_requests.status AS signature_status,
               signature_requests.pdf_path,
               signature_requests.signed_pdf_path,
               signature_requests.sent_at,
               signature_requests.completed_at,
               signature_requests.coordination_email_sent_at,
               signature_requests.last_error
        FROM generated_documents
        LEFT JOIN users ON users.id = generated_documents.created_by_user_id
        LEFT JOIN signature_requests ON signature_requests.generated_document_id = generated_documents.id
        WHERE generated_documents.case_id = ?
        ORDER BY generated_documents.doc_number, generated_documents.version_number DESC, generated_documents.created_at DESC
        """,
        (case_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def get_family_signed_documents(case_id: int) -> dict[int, list[dict]]:
    rows = get_db().execute(
        """
        SELECT family_signed_documents.*
        FROM family_signed_documents
        JOIN generated_documents ON generated_documents.id = family_signed_documents.generated_document_id
        WHERE generated_documents.case_id = ?
        ORDER BY family_signed_documents.id DESC
        """, (case_id,),
    ).fetchall()
    grouped: dict[int, list[dict]] = {}
    for row in rows:
        grouped.setdefault(row["generated_document_id"], []).append(dict(row))
    return grouped


def split_case_documents(documents: list[dict]) -> tuple[list[dict], dict[str, list[dict]]]:
    latest_documents: list[dict] = []
    history_by_group: dict[str, list[dict]] = {}

    for document in documents:
        group_key = document.get("doc_number") or document.get("template_name") or str(document.get("id"))
        if group_key not in history_by_group:
            latest_documents.append(document)
            history_by_group[group_key] = []
        else:
            history_by_group[group_key].append(document)

    return latest_documents, history_by_group


def next_document_version(case_id: int, doc_number: str | None, template_name: str) -> int:
    db = get_db()
    if doc_number:
        row = db.execute(
            """
            SELECT COALESCE(MAX(version_number), 0) AS version_number
            FROM generated_documents
            WHERE case_id = ? AND doc_number = ?
            """,
            (case_id, doc_number),
        ).fetchone()
    else:
        row = db.execute(
            """
            SELECT COALESCE(MAX(version_number), 0) AS version_number
            FROM generated_documents
            WHERE case_id = ? AND template_name = ?
            """,
            (case_id, template_name),
        ).fetchone()
    return int(row["version_number"] or 0) + 1


def signature_status_label(status: str | None) -> str:
    labels = {
        "pending_send": "Pendiente de preparar",
        "pending_signature": "Pendiente de firma",
        "signed": "Firmado",
        "failed": "Error de firma",
    }
    return labels.get(status or "", "Sin enviar")


def signature_status_tone(status: str | None) -> str:
    tones = {
        "pending_send": "muted",
        "pending_signature": "warning",
        "signed": "success",
        "failed": "danger",
    }
    return tones.get(status or "", "muted")


def signature_enabled() -> bool:
    return True


def save_case_field_overrides(case_id: int, values: dict[str, str]) -> None:
    db = get_db()
    for field_name, field_value in values.items():
        # Assignment lives in cases; document defaults must never reassign access.
        if field_name == "nombreInstructor":
            continue
        if not str(field_value or "").strip():
            continue
        db.execute(
            """
            INSERT INTO case_field_values (case_id, field_name, field_value, updated_at)
            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(case_id, field_name)
            DO UPDATE SET field_value = excluded.field_value, updated_at = CURRENT_TIMESTAMP
            """,
            (case_id, field_name, field_value),
        )
    db.commit()


def build_date_helper_items(case, fields: list[str]) -> tuple[list[dict], set[str]]:
    helper_items: list[dict] = []
    covered_fields: set[str] = set()

    for case_field, config in DATE_FIELD_GROUPS.items():
        day_field = config["day_field"]
        month_field = config["month_field"]
        if day_field in fields and month_field in fields:
            helper_items.append(
                {
                    "name": case_field,
                    "label": config["label"],
                    "value": case[case_field] or "",
                }
            )
            covered_fields.add(day_field)
            covered_fields.add(month_field)

    return helper_items, covered_fields


def validate_document_fields(
    fields: list[str],
    date_helper_items: list[dict],
    submitted_values: dict[str, str],
    submitted_dates: dict[str, str],
    covered_fields: set[str] | None = None,
) -> list[str]:
    errors: list[str] = []
    covered_fields = covered_fields or set()

    for item in date_helper_items:
        effective_date = submitted_dates.get(item["name"], "").strip() or str(item.get("value", "")).strip()
        if not effective_date:
            errors.append(f"Falta rellenar {item['label']}.")

    for field_name in fields:
        if field_name in AUTO_MANAGED_DOCUMENT_FIELDS:
            continue
        if field_name in covered_fields:
            continue
        value = submitted_values.get(field_name, "").strip()
        label = FIELD_LABELS.get(field_name, field_name)
        if not value:
            errors.append(f"Falta rellenar {label}.")
            continue

        numeric_config = NUMERIC_DOCUMENT_FIELDS.get(field_name)
        if numeric_config:
            try:
                number = int(value)
            except ValueError:
                errors.append(f"{numeric_config['label']} debe ser un número entero.")
                continue
            if number < numeric_config["min"]:
                errors.append(f"{numeric_config['label']} debe ser mayor o igual que {numeric_config['min']}.")
            if "max" in numeric_config and number > numeric_config["max"]:
                errors.append(f"{numeric_config['label']} no puede ser mayor que {numeric_config['max']}.")

        datetime_config = DATETIME_FIELD_PATTERNS.get(field_name)
        if datetime_config and not datetime_config["pattern"].match(value):
            errors.append(
                f"{datetime_config['label']} debe tener este formato: {datetime_config['example']}."
            )

    return errors


def infer_status_from_template_name(template_name: str) -> str | None:
    if template_name in SPECIAL_TEMPLATE_DOC_NUMBERS:
        return None
    match = re.match(r"^\s*(\d{2})\b", template_name)
    if not match:
        return None
    return TEMPLATE_STATUS_MAP.get(match.group(1))


def infer_doc_number_from_template_name(template_name: str) -> str | None:
    special = SPECIAL_TEMPLATE_DOC_NUMBERS.get(template_name)
    if special:
        return special
    match = re.match(r"^\s*(\d{2})\b", template_name)
    if not match:
        return None
    return match.group(1)


def generated_doc_numbers(case_id: int) -> set[str]:
    db = get_db()
    rows = db.execute(
        "SELECT doc_number, template_name FROM generated_documents WHERE case_id = ?",
        (case_id,),
    ).fetchall()
    numbers = set()
    for row in rows:
        doc_number = row["doc_number"] or infer_doc_number_from_template_name(row["template_name"])
        if doc_number:
            numbers.add(doc_number)
    return numbers


def instructor_report_is_signed(case_id: int) -> bool:
    row = get_db().execute(
        """
        SELECT signature_requests.status AS signature_status
        FROM generated_documents
        LEFT JOIN signature_requests ON signature_requests.generated_document_id = generated_documents.id
        WHERE generated_documents.case_id = ?
          AND generated_documents.doc_number = ?
          AND generated_documents.is_latest = 1
        LIMIT 1
        """,
        (case_id, INSTRUCTOR_REPORT_DOC_NUMBER),
    ).fetchone()
    return bool(row and (row["signature_status"] or "") == "signed")


def completed_doc_numbers(case_id: int) -> set[str]:
    rows = get_db().execute(
        """
        SELECT generated_documents.doc_number, signature_requests.status AS signature_status
        FROM generated_documents
        LEFT JOIN signature_requests ON signature_requests.generated_document_id = generated_documents.id
        WHERE generated_documents.case_id = ?
          AND generated_documents.is_latest = 1
        """,
        (case_id,),
    ).fetchall()

    completed: set[str] = set()
    for row in rows:
        doc_number = row["doc_number"]
        if not doc_number:
            continue
        if not document_requires_signature(doc_number) or (row["signature_status"] or "") == "signed":
            completed.add(doc_number)
    return completed


def document_is_available(doc_number: str, completed_numbers: set[str]) -> bool:
    if doc_number not in DOCUMENT_FLOW:
        return True
    previous = DOCUMENT_FLOW[doc_number]["prev"]
    if not previous:
        return True
    return any(prev in completed_numbers for prev in previous)


def user_can_manage_doc_number(doc_number: str | None, case_row=None) -> bool:
    if not g.user or not doc_number:
        return False

    allowed_docs = set(ROLE_ALLOWED_DOCS.get(g.user["role"], set()))
    if (
        current_user_is_admin()
        and case_row is not None
        and normalize_email(case_row["instructor_email"] or "") == current_user_email()
    ):
        allowed_docs.update(ROLE_ALLOWED_DOCS["instructor"])

    return doc_number in allowed_docs


def instructor_phase_finished(status: str) -> bool:
    return status not in ACTIVE_INSTRUCTOR_STATUSES


def parse_iso_date(raw_value: str | None) -> date | None:
    if not raw_value:
        return None
    try:
        return datetime.strptime(raw_value, "%Y-%m-%d").date()
    except ValueError:
        return None


def parse_case_datetime(raw_value: str | None) -> datetime | None:
    if not raw_value:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(raw_value, fmt)
        except ValueError:
            continue
    return None


def build_case_alerts(case) -> list[dict]:
    today = date.today()
    alerts: list[dict] = []

    fact_known_date = parse_iso_date(case["fact_known_date"])
    opening_date = parse_iso_date(case["opening_date"])

    if fact_known_date:
        instruction_deadline = fact_known_date + timedelta(days=10)
        if case["status"] == "iniciado" and today > instruction_deadline:
            alerts.append(
                {
                    "level": "error",
                    "title": "Plazo de incoación vencido",
                    "body": f"Han pasado más de 10 días desde el conocimiento de los hechos. Fecha límite: {instruction_deadline.strftime('%d/%m/%Y')}.",
                }
            )
        elif case["status"] == "iniciado" and (instruction_deadline - today).days <= 2:
            alerts.append(
                {
                    "level": "warning",
                    "title": "Plazo de incoación próximo",
                    "body": f"Quedan {(instruction_deadline - today).days} día(s) para acordar la instrucción. Fecha límite: {instruction_deadline.strftime('%d/%m/%Y')}.",
                }
            )

    if opening_date:
        investigation_deadline = opening_date + timedelta(days=7)
        resolution_deadline = opening_date + timedelta(days=30)

        if case["status"] in ACTIVE_INSTRUCTOR_STATUSES and today > investigation_deadline:
            alerts.append(
                {
                    "level": "warning",
                    "title": "Instrucción fuera de plazo orientativo",
                    "body": f"Se han superado los 7 días de instrucción. Fecha de referencia: {investigation_deadline.strftime('%d/%m/%Y')}.",
                }
            )
        elif case["status"] in ACTIVE_INSTRUCTOR_STATUSES and (investigation_deadline - today).days <= 2:
            alerts.append(
                {
                    "level": "info",
                    "title": "Fin de instrucción próximo",
                    "body": f"El plazo orientativo de 7 días vence el {investigation_deadline.strftime('%d/%m/%Y')}.",
                }
            )

        if case["status"] != FINAL_CASE_STATUS and today > resolution_deadline:
            alerts.append(
                {
                    "level": "error",
                    "title": "Plazo máximo de resolución vencido",
                    "body": f"Se ha superado el mes máximo desde la iniciación. Fecha límite: {resolution_deadline.strftime('%d/%m/%Y')}.",
                }
            )
        elif case["status"] != FINAL_CASE_STATUS and (resolution_deadline - today).days <= 5:
            alerts.append(
                {
                    "level": "warning",
                    "title": "Plazo máximo de resolución próximo",
                    "body": f"Quedan {(resolution_deadline - today).days} día(s) para resolver. Fecha límite: {resolution_deadline.strftime('%d/%m/%Y')}.",
                }
            )

    return alerts


def get_case_timeline(case_id: int) -> list[dict]:
    db = get_db()
    rows = db.execute(
        """
        SELECT audit_logs.*, users.display_name, users.email
        FROM audit_logs
        LEFT JOIN users ON users.id = audit_logs.user_id
        WHERE audit_logs.entity_id = ?
          AND audit_logs.entity_type IN ('case', 'document')
        ORDER BY audit_logs.created_at DESC, audit_logs.id DESC
        """,
        (case_id,),
    ).fetchall()
    items = []
    for row in rows:
        actor = row["display_name"] or row["email"] or "Sistema"
        label = AUDIT_ACTION_LABELS.get(row["action"], row["action"].capitalize())
        items.append(
            {
                "created_at": row["created_at"],
                "title": label,
                "actor": actor,
                "details": row["details"] or "",
            }
        )
    return items


def template_options(case_row, templates: list[Path]) -> list[dict]:
    case_id = case_row["id"]
    generated_numbers = generated_doc_numbers(case_id)
    completed_numbers = completed_doc_numbers(case_id)
    options = []
    for template in templates:
        doc_number = infer_doc_number_from_template_name(template.name)
        flow_available = True if not doc_number else document_is_available(doc_number, completed_numbers)
        role_allowed = user_can_manage_doc_number(doc_number, case_row)
        available = flow_available and role_allowed
        already_done = True if doc_number and doc_number in generated_numbers else False
        options.append(
            {
                "name": template.name,
                "doc_number": doc_number,
                "available": available,
                "role_allowed": role_allowed,
                "flow_available": flow_available,
                "already_done": already_done,
            }
        )
    return options


def next_available_doc_numbers(case_row) -> set[str]:
    case_id = case_row["id"]
    generated_numbers = generated_doc_numbers(case_id)
    completed_numbers = completed_doc_numbers(case_id)
    available = set()
    for doc_number in DOCUMENT_FLOW:
        if doc_number in generated_numbers:
            continue
        if document_is_available(doc_number, completed_numbers) and user_can_manage_doc_number(doc_number, case_row):
            available.add(doc_number)
    return available


def latest_documents_by_doc_number(case_id: int) -> list:
    return get_db().execute(
        """
        SELECT *
        FROM generated_documents
        WHERE case_id = ? AND is_latest = 1
        ORDER BY doc_number, version_number
        """,
        (case_id,),
    ).fetchall()


def get_signature_csrf_token() -> str:
    token = session.get("csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["csrf_token"] = token
    return token


def signature_sign_url(document_id: int) -> str:
    return f"{current_app.config['APP_BASE_URL'].rstrip('/')}{url_for('main.signature_sign_page', document_id=document_id)}"


def send_signature_notification(signer_name: str, signer_email: str, document_label: str, document_id: int) -> None:
    send_email_message(
        signer_email,
        f"Documento pendiente de firma: {document_label}",
        (
            f"Tienes un documento pendiente de firma: {document_label}.\n\n"
            f"Accede a Expedientes disciplinarios para revisarlo y firmarlo:\n{signature_sign_url(document_id)}"
        ),
    )


def ensure_signature_request(case_row, document_row, requested_by_user_id: int | None) -> tuple[dict | None, str | None]:
    doc_number = document_row["doc_number"] or infer_doc_number_from_template_name(document_row["template_name"])
    if not document_requires_signature(doc_number):
        return None, None

    db = get_db()
    existing = db.execute(
        "SELECT * FROM signature_requests WHERE generated_document_id = ?",
        (document_row["id"],),
    ).fetchone()
    if existing:
        return dict(existing), None

    signer_name, signer_email, signer_role = infer_signer(case_row, doc_number or "", current_app.config)
    db.execute(
        """
        INSERT INTO signature_requests (
            generated_document_id, signer_name, signer_email, signer_role,
            status, requested_by_user_id, sent_at
        )
        VALUES (?, ?, ?, ?, 'pending_signature', ?, CURRENT_TIMESTAMP)
        """,
        (
            document_row["id"],
            signer_name,
            signer_email,
            signer_role,
            requested_by_user_id,
        ),
    )
    request_row = db.execute(
        "SELECT * FROM signature_requests WHERE generated_document_id = ?",
        (document_row["id"],),
    ).fetchone()
    db.commit()
    return dict(request_row), signer_email


def current_user_can_sign(document_row: dict) -> bool:
    doc_number = document_row.get("doc_number") or infer_doc_number_from_template_name(document_row.get("template_name") or "")
    if doc_number == "09" and not instructor_report_is_signed(document_row["case_id"]):
        return False
    return (
        bool(g.user)
        and bool(document_row.get("signature_request_id"))
        and bool(document_row.get("is_latest"))
        and normalize_email(document_row.get("signer_email") or "") == current_user_email()
        and (document_row.get("signature_status") or "") == "pending_signature"
    )


def get_signature_request_for_document(document_id: int):
    return get_db().execute(
        """
        SELECT signature_requests.*,
               signature_requests.status AS signature_status,
               generated_documents.case_id, generated_documents.template_name,
               generated_documents.doc_number, generated_documents.version_number,
               generated_documents.is_latest, generated_documents.output_path,
               signature_requests.coordination_email_sent_at
        FROM signature_requests
        JOIN generated_documents ON generated_documents.id = signature_requests.generated_document_id
        WHERE generated_document_id = ?
        """,
        (document_id,),
    ).fetchone()


def build_unsigned_pdf(document_row, signature_row) -> Path:
    source_docx = Path(document_row["output_path"])
    unsigned_dir = source_docx.parent / "pdf"
    if signature_row and signature_row["pdf_path"]:
        cached_pdf = Path(signature_row["pdf_path"])
        # A reviewed PDF belongs to one immutable DOCX version, never a shared template name.
        if (cached_pdf.name == source_docx.with_suffix('.pdf').name
                and cached_pdf.resolve().parent == unsigned_dir.resolve() and cached_pdf.is_file()):
            return cached_pdf
    template_path = Path(current_app.config["PROJECT_ROOT"]) / document_row["template_name"]

    if signature_row and template_path.exists():
        case = get_case(document_row["case_id"])
        student = get_db().execute(
            "SELECT * FROM students WHERE id = ?",
            (case["student_id"],),
        ).fetchone()
        base_data = build_document_data(case, student)
        merged_data = merge_document_data(base_data, get_case_field_overrides(document_row["case_id"]))
        merged_data["firmaVisible"] = build_firma_visible_text(
            signature_row["signer_name"],
            datetime.now(),
        )
        with tempfile.TemporaryDirectory(prefix="sign-docx-") as tmp_dir:
            temp_docx = Path(tmp_dir) / source_docx.name
            generate_document(template_path, temp_docx, merged_data)
            pdf_path = convert_docx_to_pdf(
                temp_docx,
                unsigned_dir,
                current_app.config.get("SOFFICE_BINARY", "soffice"),
            )
    else:
        pdf_path = convert_docx_to_pdf(
            source_docx,
            unsigned_dir,
            current_app.config.get("SOFFICE_BINARY", "soffice"),
        )
    if signature_row:
        get_db().execute(
            "UPDATE signature_requests SET pdf_path = ? WHERE id = ?",
            (str(pdf_path), signature_row["id"]),
        )
        get_db().commit()
    return pdf_path


def backfill_signature_requests_for_case(case_row) -> None:
    db = get_db()
    latest_documents = db.execute(
        """
        SELECT *
        FROM generated_documents
        WHERE case_id = ? AND is_latest = 1
        """,
        (case_row["id"],),
    ).fetchall()
    for document in latest_documents:
        try:
            ensure_signature_request(case_row, document, g.user["id"] if g.user else None)
        except SignatureIntegrationError:
            continue


@main_bp.get("/")
def index():
    if g.user:
        return redirect(url_for("main.dashboard"))
    return redirect(url_for("auth.login"))


@main_bp.get("/dashboard")
@login_required
def dashboard():
    db = get_db()
    if current_user_is_admin():
        counts = {
            "students": db.execute("SELECT COUNT(*) AS count FROM students").fetchone()["count"],
            "cases": db.execute("SELECT COUNT(*) AS count FROM cases").fetchone()["count"],
            "open_cases": db.execute(
                "SELECT COUNT(*) AS count FROM cases WHERE status != ?",
                (FINAL_CASE_STATUS,),
            ).fetchone()["count"],
        }
        recent_cases = db.execute(
            """
            SELECT
                cases.id,
                cases.case_number,
                cases.status,
                cases.instructor_email,
                cases.opening_date,
                cases.direction_appointment_at,
                students.full_name,
                students.group_name
            FROM cases
            JOIN students ON students.id = cases.student_id
            ORDER BY cases.created_at DESC
            LIMIT 5
            """
        ).fetchall()
    else:
        counts = {
            "students": 0,
            "cases": db.execute(
                "SELECT COUNT(*) AS count FROM cases WHERE instructor_email = ?",
                (current_user_email(),),
            ).fetchone()["count"],
            "open_cases": db.execute(
                "SELECT COUNT(*) AS count FROM cases WHERE instructor_email = ? AND status != ?",
                (current_user_email(), FINAL_CASE_STATUS),
            ).fetchone()["count"],
        }
        recent_cases = db.execute(
            """
            SELECT
                cases.id,
                cases.case_number,
                cases.status,
                cases.instructor_email,
                cases.opening_date,
                cases.direction_appointment_at,
                students.full_name,
                students.group_name
            FROM cases
            JOIN students ON students.id = cases.student_id
            WHERE cases.instructor_email = ?
            ORDER BY cases.created_at DESC
            LIMIT 5
            """,
            (current_user_email(),),
        ).fetchall()
    maybe_send_instruction_deadline_reminders(recent_cases)
    maybe_send_direction_appointment_reminders(recent_cases)
    return render_template(
        "dashboard.html",
        counts=counts,
        recent_cases=recent_cases,
        status_labels=STATUS_LABELS,
    )


@main_bp.get("/manual")
@login_required
def manual():
    role = "admin" if current_user_is_admin() else "instructor"
    if current_user_is_admin() and request.args.get("role") == "instructor":
        role = "instructor"
    title, sections = load_manual_for_role(role)
    return render_template("manual.html", manual_title=title, manual_sections=sections, manual_role=role)


@main_bp.get("/admin/access")
@admin_required
def admin_access():
    db = get_db()
    rows = db.execute(
        """
        SELECT allowed_admin_emails.email, allowed_admin_emails.created_at, users.display_name
        FROM allowed_admin_emails
        LEFT JOIN users ON users.email = allowed_admin_emails.email
        ORDER BY allowed_admin_emails.email
        """
    ).fetchall()
    return render_template("admin/access.html", admin_emails=rows)


@main_bp.post("/admin/access")
@admin_required
def admin_access_add():
    email = normalize_email(request.form.get("email", ""))
    if not email:
        flash("Indica un correo electrónico válido.", "error")
        return redirect(url_for("main.admin_access"))

    db = get_db()
    db.execute(
        """
        INSERT INTO allowed_admin_emails (email, added_by_user_id)
        VALUES (?, ?)
        ON CONFLICT(email) DO NOTHING
        """,
        (email, g.user["id"]),
    )
    db.commit()
    flash("Administrador añadido.", "success")
    return redirect(url_for("main.admin_access"))


@main_bp.post("/admin/access/<path:email>/delete")
@admin_required
def admin_access_delete(email: str):
    normalized = normalize_email(email)
    if normalized == current_user_email():
        flash("No puedes quitarte a ti mismo el acceso de administrador.", "error")
        return redirect(url_for("main.admin_access"))

    db = get_db()
    db.execute("DELETE FROM allowed_admin_emails WHERE email = ?", (normalized,))
    db.commit()
    flash("Administrador eliminado.", "success")
    return redirect(url_for("main.admin_access"))


@main_bp.post("/admin/teachers/import")
@admin_required
def teachers_import():
    uploaded_file = request.files.get("teachers_excel")
    if not uploaded_file or not uploaded_file.filename:
        flash("Selecciona el fichero RelPerCen.xls antes de actualizar el listado de profesores.", "error")
        return redirect(url_for("main.admin_access"))

    source_name = Path(uploaded_file.filename).name
    suffix = Path(source_name).suffix.lower()
    if suffix != ".xls":
        flash("El listado de profesores debe ser el RelPerCen de Fenicia en formato .xls.", "error")
        return redirect(url_for("main.admin_access"))

    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as temp_file:
            uploaded_file.save(temp_file)
            temp_path = Path(temp_file.name)

        instructors = load_instructors_from_fenicia_xls(temp_path)
        issues = teacher_directory_issues(instructors)
        if issues:
            detail = "; ".join(issues[:20])
            if len(issues) > 20:
                detail += f"; y {len(issues) - 20} más"
            flash(
                f"No se ha actualizado el listado. Hay {len(issues)} correos que no son @edumelilla.es o están vacíos: {detail}",
                "error",
            )
            return redirect(url_for("main.admin_access"))

        target_path = Path(current_app.config["PROJECT_ROOT"]) / "RelPerCen.xls"
        shutil.copy2(temp_path, target_path)
    except (ValueError, xlrd.XLRDError) as exc:
        flash(f"No se ha podido leer el listado de profesores: {exc}", "error")
        return redirect(url_for("main.admin_access"))
    finally:
        if temp_path and temp_path.exists():
            temp_path.unlink()

    log_action(
        "import",
        "teacher",
        None,
        f"Listado de profesores actualizado ({source_name}): {len(instructors)} registros",
    )
    flash(f"Listado de profesores actualizado. Registros importados: {len(instructors)}.", "success")
    return redirect(url_for("main.admin_access"))


@main_bp.get("/students")
@admin_required
def students():
    query = request.args.get("q", "").strip()
    db = get_db()
    if query:
        rows = db.execute(
            """
            SELECT * FROM students
            WHERE full_name LIKE ? OR course_name LIKE ? OR group_name LIKE ?
            ORDER BY full_name
            """,
            (f"%{query}%", f"%{query}%", f"%{query}%"),
        ).fetchall()
    else:
        rows = db.execute("SELECT * FROM students ORDER BY full_name").fetchall()
    return render_template("students/list.html", students=rows, query=query)


@main_bp.post("/students/import")
@admin_required
def students_import():
    uploaded_file = request.files.get("students_excel")
    if not uploaded_file or not uploaded_file.filename:
        flash("Selecciona un fichero Excel de alumnado antes de importar.", "error")
        return redirect(url_for("main.students"))

    source_name = Path(uploaded_file.filename).name
    suffix = Path(source_name).suffix.lower()
    if suffix != ".xls":
        flash("El fichero debe ser el Excel de Fenicia en formato .xls.", "error")
        return redirect(url_for("main.students"))

    db = get_db()
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as temp_file:
            uploaded_file.save(temp_file)
            temp_path = Path(temp_file.name)

        imported, updated, unchanged = import_students_from_excel(db, temp_path)
    except (IndexError, ValueError, xlrd.XLRDError) as exc:
        flash(f"No se ha podido importar el Excel de alumnado: {exc}", "error")
        return redirect(url_for("main.students"))
    finally:
        if temp_path and temp_path.exists():
            temp_path.unlink()

    log_action(
        "import",
        "student",
        None,
        f"Excel importado ({source_name}): {imported} nuevos, {updated} actualizados, {unchanged} sin cambios",
    )
    flash(
        f"Importación completada. Nuevos: {imported}. Actualizados: {updated}. Sin cambios: {unchanged}.",
        "success",
    )
    return redirect(url_for("main.students"))


@main_bp.route("/students/new", methods=("GET", "POST"))
@admin_required
def student_create():
    if request.method == "POST":
        db = get_db()
        db.execute(
            """
            INSERT INTO students (
                full_name, course_name, group_name, guardians_name,
                contact_phone, contact_email, is_minor
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                request.form["full_name"].strip(),
                request.form["course_name"].strip(),
                request.form["group_name"].strip(),
                request.form["guardians_name"].strip(),
                request.form["contact_phone"].strip(),
                request.form["contact_email"].strip(),
                1 if request.form.get("is_minor") else 0,
            ),
        )
        db.commit()
        student_id = db.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
        log_action("create", "student", student_id, "Alta de alumno")
        flash("Alumno creado.", "success")
        return redirect(url_for("main.students"))

    return render_template("students/form.html", student=None)


@main_bp.route("/students/<int:student_id>/edit", methods=("GET", "POST"))
@admin_required
def student_edit(student_id: int):
    db = get_db()
    student = db.execute("SELECT * FROM students WHERE id = ?", (student_id,)).fetchone()
    if student is None:
        return redirect(url_for("main.students"))

    if request.method == "POST":
        db.execute(
            """
            UPDATE students
            SET full_name = ?, course_name = ?, group_name = ?, guardians_name = ?,
                contact_phone = ?, contact_email = ?, is_minor = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (
                request.form["full_name"].strip(),
                request.form["course_name"].strip(),
                request.form["group_name"].strip(),
                request.form["guardians_name"].strip(),
                request.form["contact_phone"].strip(),
                request.form["contact_email"].strip(),
                1 if request.form.get("is_minor") else 0,
                student_id,
            ),
        )
        db.commit()
        log_action("update", "student", student_id, "Edición de alumno")
        flash("Alumno actualizado.", "success")
        return redirect(url_for("main.students"))

    return render_template("students/form.html", student=student)


@main_bp.post("/students/<int:student_id>/delete")
@admin_required
def student_delete(student_id: int):
    db = get_db()
    student = db.execute("SELECT * FROM students WHERE id = ?", (student_id,)).fetchone()
    if student is None:
        flash("El alumno no existe.", "error")
        return redirect(url_for("main.students"))

    linked_case = db.execute(
        "SELECT id, case_number FROM cases WHERE student_id = ? LIMIT 1",
        (student_id,),
    ).fetchone()
    if linked_case:
        flash(
            f"No se puede borrar el alumno porque está asociado al expediente {linked_case['case_number']}.",
            "error",
        )
        return redirect(url_for("main.student_edit", student_id=student_id))

    db.execute("DELETE FROM students WHERE id = ?", (student_id,))
    db.commit()
    log_action("delete", "student", student_id, student["full_name"])
    flash("Alumno borrado.", "success")
    return redirect(url_for("main.students"))


@main_bp.get("/cases")
@login_required
def cases():
    db = get_db()
    if current_user_is_admin():
        rows = db.execute(
            """
            SELECT cases.*, students.full_name
                , students.group_name
            FROM cases
            JOIN students ON students.id = cases.student_id
            ORDER BY cases.created_at DESC
            """
        ).fetchall()
    else:
        rows = db.execute(
            """
            SELECT cases.*, students.full_name
                , students.group_name
            FROM cases
            JOIN students ON students.id = cases.student_id
            WHERE cases.instructor_email = ?
            ORDER BY cases.created_at DESC
            """,
            (current_user_email(),),
        ).fetchall()
    maybe_send_instruction_deadline_reminders(rows)
    maybe_send_direction_appointment_reminders(rows)
    return render_template("cases/list.html", cases=rows, status_labels=STATUS_LABELS)


@main_bp.route("/cases/new", methods=("GET", "POST"))
@admin_required
def case_create():
    db = get_db()
    students = db.execute(
        "SELECT id, full_name, course_name, group_name FROM students ORDER BY full_name"
    ).fetchall()
    instructors = load_instructors_from_excel(Path(current_app.config["PROJECT_ROOT"]))

    if request.method == "POST":
        if request.form.get("facts_source_student_id") and request.form["facts_source_student_id"] != request.form.get("student_id"):
            return ("El borrador de hechos corresponde a otro alumno. Revisa la selección.", 400)
        instructor_name, instructor_email = resolve_instructor_assignment(
            Path(current_app.config["PROJECT_ROOT"]),
            request.form["instructor_name"].strip(),
        )
        db.execute(
            """
            INSERT INTO cases (
                case_number, student_id, status, fact_known_date, opening_date, facts_date,
                facts_summary, conduct_type, instructor_name, instructor_email, precautionary_days,
                suspension_days, correction_type, proposed_measure, school_work_plan,
                hearing_held, hearing_date, inspection_start_at, inspection_resolution_at,
                school_board_date, school_board_result, notes
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                request.form["case_number"].strip(),
                request.form["student_id"],
                request.form["status"] or "iniciado",
                request.form["fact_known_date"],
                request.form["opening_date"] or None,
                request.form["facts_date"],
                request.form["facts_summary"].strip(),
                "",
                instructor_name,
                instructor_email,
                0,
                0,
                "",
                "",
                "",
                1 if request.form.get("hearing_held") else 0,
                None,
                None,
                None,
                None,
                "",
                request.form["notes"].strip(),
            ),
        )
        db.commit()
        case_id = db.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
        case_row = db.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone()
        student_row = db.execute("SELECT * FROM students WHERE id = ?", (request.form["student_id"],)).fetchone()
        if instructor_email:
            send_instructor_assignment_email(instructor_name, instructor_email, request.form["case_number"].strip())
        if case_row is not None and student_row is not None:
            send_case_folder_request_email(case_row, student_row)
        log_action("create", "case", case_id, "Alta de expediente")
        flash("Expediente creado.", "success")
        return redirect(url_for("main.cases"))

    return render_template(
        "cases/form.html",
        case=None,
        students=students,
        instructors=instructors,
        statuses=CASE_STATUSES,
        correction_types=CORRECTION_TYPES,
    )


def discipline_student(student_id: int):
    student = get_db().execute("SELECT * FROM students WHERE id = ?", (student_id,)).fetchone()
    if student is None:
        abort(404)
    name = person_key(student["full_name"])
    unit = normalized(student["group_name"]).replace(" ", "")
    duplicates = [s for s in get_db().execute("SELECT id, full_name, group_name FROM students").fetchall()
                  if person_key(s["full_name"]) == name and normalized(s["group_name"]).replace(" ", "") == unit]
    if len(duplicates) != 1:
        raise ValueError("Hay fichas de alumnado duplicadas con ese nombre y unidad. Revisa su identidad.")
    return student


@main_bp.get("/api/students/<int:student_id>/discipline-reports")
@admin_required
def student_discipline_reports(student_id: int):
    try:
        student = discipline_student(student_id)
        snapshot = load_snapshot(Path(current_app.config["DISCIPLINE_REPORTS_PATH"]))
        reports, excluded = matching_reports(snapshot, student)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({
        "student_id": student_id, "reports": reports, "total": len(reports),
        "excluded_unit": excluded, "source_sha256": snapshot["source_sha256"],
        "source_modified_at": snapshot["source_modified_at"], "school_year": snapshot["school_year"],
        "source_checked_at": snapshot.get("prepared_at"),
    })


@main_bp.post("/api/students/<int:student_id>/discipline-draft")
@admin_required
def student_discipline_draft(student_id: int):
    if not current_app.config.get('DISCIPLINE_REDACTION_ENABLED'):
        return jsonify({'error': 'El motor de borradores está en comprobación. Los partes siguen disponibles y puedes editar los hechos manualmente.'}), 503
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Solicitud no válida."}), 400
    if payload.get('async') is not True:
        return jsonify({'error': 'La aplicación se ha actualizado. Conserva los datos introducidos y vuelve a abrir esta pantalla para usar el nuevo borrador.'}), 409
    identifiers = payload.get("report_ids")
    if not isinstance(identifiers, list) or not 1 <= len(identifiers) <= 50 or any(not isinstance(v, str) for v in identifiers):
        return jsonify({"error": "Selecciona entre 1 y 50 partes."}), 400
    try:
        student = discipline_student(student_id)
        snapshot = load_snapshot(Path(current_app.config["DISCIPLINE_REPORTS_PATH"]))
        if snapshot["source_sha256"] != payload.get("source_sha256"):
            return jsonify({"error": "Los partes han cambiado. Vuelve a consultarlos antes de redactar."}), 409
        reports, _ = matching_reports(snapshot, student)
        selected = [r for r in reports if r["id"] in set(identifiers)]
        if len(selected) != len(set(identifiers)):
            return jsonify({"error": "La selección contiene partes que no corresponden a este alumno."}), 400
        inputs = minimal_reports(selected)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    try:
        data = redaction_request('/jobs', {'reports': inputs})
        if data.get('state') == 'error':
            raise RedactionError(data.get('error', 'El motor está ocupado.'))
        job_id = data['job_id']
        if not isinstance(job_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{20,64}', job_id):
            raise RedactionError('El motor devolvió un trabajo no válido.')
    except (RedactionError, KeyError, TypeError, AttributeError) as exc:
        return jsonify({'error': str(exc) if isinstance(exc, RedactionError) else 'Respuesta no válida del motor de redacción.'}), 503
    ticket = redaction_signer().dumps({'job': job_id, 'student': student_id, 'user': g.user['id'],
                                      'source': snapshot['source_sha256'], 'parts': [r['id'] for r in selected]})
    log_action('draft_from_discipline_reports', 'student', student_id,
               json.dumps({'source': snapshot['source_sha256'], 'parts': [r['id'] for r in selected], 'engine': 'private_model'}))
    return jsonify({'student_id': student_id, 'state': 'pending',
                    'status_url': url_for('main.student_discipline_draft_status', student_id=student_id, ticket=ticket)}), 202


def redaction_signer():
    return URLSafeTimedSerializer(current_app.secret_key, salt='private-discipline-draft')


def redaction_request(path, payload=None):
    token = current_app.config['DISCIPLINE_REDACTION_TOKEN']
    if not token:
        raise RedactionError('El motor de redacción privada no está configurado.')
    return private_json(current_app.config['DISCIPLINE_REDACTION_URL'].rstrip('/') + path, payload, token=token)


@main_bp.get('/api/students/<int:student_id>/discipline-draft-status')
@admin_required
def student_discipline_draft_status(student_id):
    try:
        ticket = redaction_signer().loads(request.args.get('ticket', ''), max_age=900)
    except (BadSignature, SignatureExpired):
        return jsonify({'error': 'La solicitud del borrador ha caducado o no es válida.'}), 400
    if ticket.get('student') != student_id or ticket.get('user') != g.user['id']:
        abort(403)
    try:
        student = discipline_student(student_id)
        snapshot = load_snapshot(Path(current_app.config['DISCIPLINE_REPORTS_PATH']))
        if snapshot['source_sha256'] != ticket['source']:
            return jsonify({'error': 'Los partes han cambiado. Vuelve a consultarlos y solicita otro borrador.'}), 409
        reports, _ = matching_reports(snapshot, student)
        selected = [r for r in reports if r['id'] in ticket['parts']]
        if len(selected) != len(ticket['parts']):
            raise RedactionError('La selección del borrador ya no es válida.')
        data = redaction_request('/jobs/' + ticket['job'])
        if data.get('state') == 'pending':
            return jsonify({'state': 'pending', 'student_id': student_id})
        if data.get('state') != 'ready':
            raise RedactionError(data.get('error', 'No se ha podido generar el borrador.'))
        value = validate_synthesis(data['synthesis'], selected)
        text = render_synthesis(value, selected)
        sources = {r['id']: r for r in selected}
        evidence = [{'text': sentence['text'], 'citations': [
            {'date': sources[e['id']]['date'], 'quote': e['quote'],
             'sheet': sources[e['id']]['source_sheet'], 'row': sources[e['id']]['source_row']}
            for e in sentence['evidence']]} for sentence in value['sentences']]
    except (ValueError, KeyError, TypeError) as exc:
        return jsonify({'error': str(exc) if isinstance(exc, ValueError) else 'Respuesta no válida del motor de redacción.'}), 503
    return jsonify({'state': 'ready', 'student_id': student_id, 'draft': text, 'count': len(selected),
                    'review_count': len(value['review_ids']), 'evidence': evidence,
                    'review_parts': [{'date': sources[key]['date'], 'sheet': sources[key]['source_sheet'],
                                      'row': sources[key]['source_row'], 'incident': sources[key]['incident']}
                                     for key in value['review_ids']]})


@main_bp.route("/cases/<int:case_id>/edit", methods=("GET", "POST"))
@admin_required
def case_edit(case_id: int):
    db = get_db()
    case = db.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone()
    students = db.execute(
        "SELECT id, full_name, course_name, group_name FROM students ORDER BY full_name"
    ).fetchall()
    instructors = load_instructors_from_excel(Path(current_app.config["PROJECT_ROOT"]))
    if case is None:
        return redirect(url_for("main.cases"))

    if request.method == "POST":
        instructor_name, instructor_email = resolve_instructor_assignment(
            Path(current_app.config["PROJECT_ROOT"]),
            request.form["instructor_name"].strip(),
        )
        instructor_changed = (
            instructor_name != (case["instructor_name"] or "")
            or normalize_email(instructor_email) != normalize_email(case["instructor_email"] or "")
        )
        db.execute(
            """
            UPDATE cases
            SET case_number = ?, student_id = ?, status = ?, fact_known_date = ?,
                opening_date = ?, facts_date = ?, facts_summary = ?, conduct_type = ?,
                instructor_name = ?, instructor_email = ?, precautionary_days = ?, suspension_days = ?,
                correction_type = ?, proposed_measure = ?, school_work_plan = ?,
                hearing_held = ?, hearing_date = ?, inspection_start_at = ?,
                inspection_resolution_at = ?, school_board_date = ?,
                school_board_result = ?, notes = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (
                request.form["case_number"].strip(),
                request.form["student_id"],
                request.form["status"] or "iniciado",
                request.form["fact_known_date"],
                request.form["opening_date"] or None,
                request.form["facts_date"],
                request.form["facts_summary"].strip(),
                case["conduct_type"],
                instructor_name,
                instructor_email,
                case["precautionary_days"],
                case["suspension_days"],
                case["correction_type"],
                case["proposed_measure"],
                case["school_work_plan"],
                case["hearing_held"],
                case["hearing_date"],
                case["inspection_start_at"],
                case["inspection_resolution_at"],
                case["school_board_date"],
                case["school_board_result"],
                request.form["notes"].strip(),
                case_id,
            ),
        )
        if instructor_changed:
            db.execute("DELETE FROM case_field_values WHERE case_id = ? AND field_name = 'nombreInstructor'", (case_id,))
        db.commit()
        if instructor_changed and instructor_email:
            send_instructor_assignment_email(instructor_name, instructor_email, request.form["case_number"].strip())
        change_note = "Edición de expediente"
        if instructor_changed:
            change_note += f". Cambio de instructor: {case['instructor_email'] or '-'} -> {instructor_email or '-'}"
        log_action("update", "case", case_id, change_note)
        flash("Expediente actualizado.", "success")
        return redirect(url_for("main.case_detail", case_id=case_id))

    return render_template(
        "cases/form.html",
        case=case,
        students=students,
        instructors=instructors,
        statuses=CASE_STATUSES,
        correction_types=CORRECTION_TYPES,
    )


@main_bp.post("/cases/<int:case_id>/delete")
@admin_required
def case_delete(case_id: int):
    db = get_db()
    case = db.execute("SELECT id, case_number FROM cases WHERE id = ?", (case_id,)).fetchone()
    if case is None:
        flash("El expediente no existe.", "error")
        return redirect(url_for("main.cases"))

    documents = db.execute(
        """
        SELECT generated_documents.output_path, signature_requests.pdf_path, signature_requests.signed_pdf_path
        FROM generated_documents
        LEFT JOIN signature_requests ON signature_requests.generated_document_id = generated_documents.id
        WHERE generated_documents.case_id = ?
        """,
        (case_id,),
    ).fetchall()
    for document in documents:
        for key in ("output_path", "pdf_path", "signed_pdf_path"):
            if document[key]:
                path = Path(document[key])
                if path.exists():
                    path.unlink()

    case_folder = Path(current_app.config["GENERATED_DOCS_DIR"]) / f"case-{case_id}"
    if case_folder.exists():
        shutil.rmtree(case_folder, ignore_errors=True)

    db.execute("DELETE FROM cases WHERE id = ?", (case_id,))
    db.commit()
    log_action("delete", "case", case_id, case["case_number"])
    flash("Expediente borrado.", "success")
    return redirect(url_for("main.cases"))


@main_bp.get("/cases/<int:case_id>")
@login_required
def case_detail(case_id: int):
    db = get_db()
    case = get_case(case_id)
    if not user_can_access_case(case):
        flash("No tienes permiso para ver este expediente.", "error")
        return redirect(url_for("main.cases"))
    backfill_signature_requests_for_case(case)
    documents = get_case_documents(case_id)
    latest_documents, document_history = split_case_documents(documents)
    templates = template_candidates(Path(current_app.config["PROJECT_ROOT"]))
    template_items = template_options(case, templates)
    next_docs = next_available_doc_numbers(case)
    appointment_dt = parse_case_datetime(case["direction_appointment_at"])
    return render_template(
        "cases/detail.html",
        case=case,
        direction_appointment_display=appointment_dt.strftime("%d/%m/%Y · %H:%M") if appointment_dt else "",
        documents=latest_documents,
        family_documents=get_family_signed_documents(case_id),
        document_history=document_history,
        template_items=template_items,
        next_docs=next_docs,
        alerts=build_case_alerts(case),
        timeline_items=get_case_timeline(case_id),
        signature_enabled=signature_enabled(),
        current_user_email=current_user_email(),
        current_user_can_sign=current_user_can_sign,
        signature_status_label=signature_status_label,
        signature_status_tone=signature_status_tone,
        status_labels=STATUS_LABELS,
        instructor_report_signed=instructor_report_is_signed(case_id),
        document_11_signed=latest_document_is_signed(case_id, "11"),
    )


def save_direction_appointment(case_id: int, appointment_value: str, notes: str, set_by: str) -> None:
    appointment_dt = parse_case_datetime(appointment_value)
    normalized_value = appointment_dt.strftime("%Y-%m-%d %H:%M:%S") if appointment_dt else None
    db = get_db()
    db.execute(
        """
        UPDATE cases
        SET direction_appointment_at = ?,
            direction_appointment_notes = ?,
            direction_appointment_set_by = ?,
            direction_appointment_reminder_sent_at = NULL,
            updated_at = CURRENT_TIMESTAMP
        WHERE id = ?
        """,
        (normalized_value, notes.strip(), set_by.strip(), case_id),
    )
    db.commit()


@main_bp.route("/appointment/<token>", methods=("GET", "POST"))
def direction_appointment(token: str):
    case = load_direction_appointment_token(token)
    if case is None:
        flash("El enlace de cita no es válido o ya no está disponible.", "error")
        return redirect(url_for("auth.login"))

    if request.method == "POST":
        appointment_value = request.form.get("appointment_at", "").strip()
        notes = request.form.get("appointment_notes", "").strip()
        if not appointment_value:
            flash("Indica la fecha y la hora de la cita.", "error")
        else:
            save_direction_appointment(case["id"], appointment_value, notes, "Elisa María Sánchez")
            log_action("update", "case", case["id"], f"Cita con dirección registrada por enlace: {appointment_value}")
            flash("La cita con dirección ha quedado registrada.", "success")
            return redirect(url_for("main.direction_appointment", token=token))

    appointment_dt = parse_case_datetime(case["direction_appointment_at"])
    return render_template(
        "appointments/edit.html",
        case=case,
        appointment_token=token,
        appointment_value=appointment_dt.strftime("%Y-%m-%dT%H:%M") if appointment_dt else "",
    )


@main_bp.post("/cases/<int:case_id>/appointment")
@admin_required
def case_set_direction_appointment(case_id: int):
    case = get_case(case_id)
    if case is None:
        flash("El expediente no existe.", "error")
        return redirect(url_for("main.cases"))

    appointment_value = request.form.get("appointment_at", "").strip()
    notes = request.form.get("appointment_notes", "").strip()
    if not appointment_value:
        flash("Indica la fecha y la hora de la cita.", "error")
        return redirect(url_for("main.case_detail", case_id=case_id))

    save_direction_appointment(case_id, appointment_value, notes, g.user["display_name"] or g.user["email"])
    log_action("update", "case", case_id, f"Cita con dirección registrada manualmente: {appointment_value}")
    flash("La cita con dirección ha quedado guardada.", "success")
    return redirect(url_for("main.case_detail", case_id=case_id))


@main_bp.get("/cases/<int:case_id>/documents/new")
@login_required
def case_document_form(case_id: int):
    template_name = request.args.get("template_name", "").strip()
    project_root = Path(current_app.config["PROJECT_ROOT"])
    template_path = project_root / template_name
    if not template_name or not template_path.exists():
        flash("Selecciona una plantilla válida.", "error")
        return redirect(url_for("main.case_detail", case_id=case_id))

    db = get_db()
    case = db.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone()
    if case is None:
        flash("El expediente no existe.", "error")
        return redirect(url_for("main.cases"))
    if not user_can_access_case(case):
        flash("No tienes permiso para preparar documentos de este expediente.", "error")
        return redirect(url_for("main.cases"))
    doc_number = infer_doc_number_from_template_name(template_name)
    if doc_number and not user_can_manage_doc_number(doc_number, case):
        flash("No tienes permiso para preparar ese documento.", "error")
        return redirect(url_for("main.case_detail", case_id=case_id))
    if doc_number and not document_is_available(doc_number, completed_doc_numbers(case_id)):
        flash("Ese documento todavía no se puede generar porque falta un paso anterior.", "error")
        return redirect(url_for("main.case_detail", case_id=case_id))
    student = db.execute("SELECT * FROM students WHERE id = ?", (case["student_id"],)).fetchone()
    base_data = build_document_data(case, student)
    overrides = get_case_field_overrides(case_id)
    merged = merge_document_data(base_data, overrides)
    fields = template_fields(template_path)
    date_helper_items, covered_fields = build_date_helper_items(case, fields)
    field_items = [
        {
            "name": field_name,
            "label": FIELD_LABELS.get(field_name, field_name),
            "value": merged.get(field_name, ""),
            "help_text": FIELD_HELP_TEXTS.get(field_name, ""),
            "required": True,
        }
        for field_name in fields
        if field_name not in covered_fields
        and field_name not in AUTO_MANAGED_DOCUMENT_FIELDS
        and not (field_name == "nombreInstructor" and str(merged.get(field_name, "")).strip())
    ]
    instructors = load_instructors_from_excel(project_root)

    return render_template(
        "cases/document_form.html",
        case=get_case(case_id),
        template_name=template_name,
        field_items=field_items,
        date_helper_items=date_helper_items,
        instructors=instructors,
    )


@main_bp.post("/cases/<int:case_id>/generate")
@login_required
def case_generate_document(case_id: int):
    template_name = request.form["template_name"]
    project_root = Path(current_app.config["PROJECT_ROOT"])
    template_path = project_root / template_name
    if not template_path.exists():
        flash("La plantilla seleccionada no existe.", "error")
        return redirect(url_for("main.case_detail", case_id=case_id))

    db = get_db()
    case = db.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone()
    if case is None:
        flash("El expediente no existe.", "error")
        return redirect(url_for("main.cases"))
    if not user_can_access_case(case):
        flash("No tienes permiso para generar documentos de este expediente.", "error")
        return redirect(url_for("main.cases"))
    doc_number = infer_doc_number_from_template_name(template_name)
    if doc_number and not user_can_manage_doc_number(doc_number, case):
        flash("No tienes permiso para generar ese documento.", "error")
        return redirect(url_for("main.case_detail", case_id=case_id))
    if doc_number and not document_is_available(doc_number, completed_doc_numbers(case_id)):
        flash("Ese documento todavía no se puede generar porque falta un paso anterior.", "error")
        return redirect(url_for("main.case_detail", case_id=case_id))
    student = db.execute("SELECT * FROM students WHERE id = ?", (case["student_id"],)).fetchone()
    base_data = build_document_data(case, student)
    existing_values = merge_document_data(base_data, get_case_field_overrides(case_id))
    fields = template_fields(template_path)
    date_helper_items, covered_fields = build_date_helper_items(case, fields)
    submitted_dates = {
        item["name"]: request.form.get(item["name"], "").strip()
        for item in date_helper_items
    }
    raw_submitted_values = {
        field_name: request.form.get(field_name, "").strip()
        for field_name in fields
    }
    submitted_values = {
        field_name: raw_submitted_values.get(field_name, "").strip() or str(existing_values.get(field_name, "")).strip()
        for field_name in fields
    }
    if "nombreInstructor" in fields and case["instructor_name"]:
        submitted_values["nombreInstructor"] = format_person_name(case["instructor_name"])
    validation_errors = validate_document_fields(fields, date_helper_items, submitted_values, submitted_dates, covered_fields)
    if validation_errors:
        for error in validation_errors:
            flash(error, "error")

        field_items = [
            {
                "name": field_name,
                "label": FIELD_LABELS.get(field_name, field_name),
                "value": submitted_values.get(field_name, ""),
                "help_text": FIELD_HELP_TEXTS.get(field_name, ""),
                "required": True,
            }
            for field_name in fields
            if field_name not in covered_fields
            and field_name not in AUTO_MANAGED_DOCUMENT_FIELDS
            and not (field_name == "nombreInstructor" and str(submitted_values.get(field_name, "")).strip())
        ]
        populated_date_helper_items = [
            {**item, "value": submitted_dates.get(item["name"], "").strip() or item.get("value", "")}
            for item in date_helper_items
        ]
        instructors = load_instructors_from_excel(project_root)
        return render_template(
            "cases/document_form.html",
            case=get_case(case_id),
            template_name=template_name,
            field_items=field_items,
            date_helper_items=populated_date_helper_items,
            instructors=instructors,
        )

    case_updates = {}
    form_values = submitted_values.copy()

    for case_field, config in DATE_FIELD_GROUPS.items():
        day_field = config["day_field"]
        month_field = config["month_field"]
        date_value = submitted_dates.get(case_field, "")
        if date_value and day_field in fields and month_field in fields:
            try:
                parsed = datetime.strptime(date_value, "%Y-%m-%d")
            except ValueError:
                continue
            case_updates[case_field] = date_value
            form_values[day_field] = str(parsed.day)
            form_values[month_field] = MONTH_NAMES.get(parsed.month, "")

    save_case_field_overrides(
        case_id,
        {key: value for key, value in submitted_values.items() if key not in AUTO_MANAGED_DOCUMENT_FIELDS},
    )
    if case_updates:
        set_clause = ", ".join(f"{field} = ?" for field in case_updates)
        values = list(case_updates.values()) + [case_id]
        db.execute(
            f"UPDATE cases SET {set_clause}, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            values,
        )
        updated_case = db.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone()
        case = updated_case
        base_data = build_document_data(case, student)

    data = merge_document_data(base_data, {**get_case_field_overrides(case_id), **form_values})

    if "nombreInstructor" in submitted_values and submitted_values["nombreInstructor"] != (case["instructor_name"] or ""):
        normalized_instructor, normalized_instructor_email = resolve_instructor_assignment(
            project_root,
            submitted_values["nombreInstructor"],
        )
        db.execute(
            "UPDATE cases SET instructor_name = ?, instructor_email = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (normalized_instructor, normalized_instructor_email, case_id),
        )
        if normalized_instructor_email:
            send_instructor_assignment_email(normalized_instructor, normalized_instructor_email, case["case_number"])
    if "hechos" in submitted_values and submitted_values["hechos"] and submitted_values["hechos"] != (case["facts_summary"] or ""):
        db.execute(
            "UPDATE cases SET facts_summary = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (submitted_values["hechos"], case_id),
        )
    if "calificacionHechos" in submitted_values:
        db.execute(
            "UPDATE cases SET conduct_type = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (submitted_values["calificacionHechos"], case_id),
        )
    if "propuesta" in submitted_values:
        db.execute(
            "UPDATE cases SET proposed_measure = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (submitted_values["propuesta"], case_id),
        )
    if "diasSuspension" in submitted_values:
        try:
            suspension_days = int(submitted_values["diasSuspension"] or 0)
        except ValueError:
            suspension_days = 0
        db.execute(
            "UPDATE cases SET suspension_days = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (suspension_days, case_id),
        )
    if "diasExpulsionCautelar" in submitted_values:
        try:
            precautionary_days = int(submitted_values["diasExpulsionCautelar"] or 0)
        except ValueError:
            precautionary_days = 0
        precautionary_days = min(precautionary_days, 5)
        db.execute(
            "UPDATE cases SET precautionary_days = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (precautionary_days, case_id),
        )

    output_dir = Path(current_app.config["GENERATED_DOCS_DIR"]) / f"case-{case_id}"
    version_number = next_document_version(case_id, doc_number, template_name)
    version_suffix = f" - v{version_number:02d}"
    output_name = f"{safe_filename(template_path.stem)} - {safe_filename(case['case_number'])}{version_suffix}.docx"
    output_path = output_dir / output_name
    generate_document(template_path, output_path, data)

    if doc_number:
        db.execute(
            "UPDATE generated_documents SET is_latest = 0 WHERE case_id = ? AND doc_number = ?",
            (case_id, doc_number),
        )
    insert_cursor = db.execute(
        """
        INSERT INTO generated_documents (case_id, template_name, doc_number, version_number, is_latest, output_path, created_by_user_id)
        VALUES (?, ?, ?, ?, 1, ?, ?)
        """,
        (case_id, template_name, doc_number, version_number, str(output_path), g.user["id"]),
    )
    generated_document_id = insert_cursor.lastrowid
    inferred_status = infer_status_from_template_name(template_name)
    if inferred_status:
        db.execute(
            "UPDATE cases SET status = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (inferred_status, case_id),
        )
    db.commit()
    generated_document = db.execute("SELECT * FROM generated_documents WHERE id = ?", (generated_document_id,)).fetchone()
    signature_request = None
    signature_email = None
    try:
        signature_request, signature_email = ensure_signature_request(case, generated_document, g.user["id"])
    except SignatureIntegrationError as exc:
        flash(f"Documento generado, pero no se ha podido preparar la firma: {exc}", "warning")
    else:
        if signature_request and signature_email:
            send_signature_notification(
                signature_request["signer_name"],
                signature_request["signer_email"],
                generated_document["template_name"],
                generated_document["id"],
            )
            flash(
                f"Se ha avisado a {signature_request['signer_name']} para que firme {generated_document['template_name']}.",
                "info",
            )
            log_action("signature_request", "document", case_id, generated_document["template_name"])
    if inferred_status == "propuesta_resolucion":
        refreshed_case = db.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone()
        instructor_email = normalize_email(refreshed_case["instructor_email"] or "")
        instructor_name = refreshed_case["instructor_name"] or ""
        if instructor_email and instructor_phase_finished(refreshed_case["status"]):
            send_instruction_completed_email(
                instructor_name,
                instructor_email,
                refreshed_case["case_number"],
            )
        flash(
            "Documento 09 generado. La fase de instrucción queda lista para pasar a dirección. Revisa que todo esté completo y avisa en oficina para que coordinen la cita con la familia y el director.",
            "warning",
        )
    log_action("generate", "document", case_id, template_name)
    flash("Documento generado.", "success")
    return redirect(url_for("main.case_detail", case_id=case_id))


@main_bp.post("/documents/<int:document_id>/send-for-signature")
@login_required
def send_document_for_signature(document_id: int):
    flash("La firma ya se prepara automáticamente al generar el documento.", "info")
    return redirect(request.referrer or url_for("main.cases"))


@main_bp.get("/cases/<int:case_id>/export")
@login_required
def export_case_zip(case_id: int):
    case = get_case(case_id)
    if not user_can_access_case(case):
        flash("No tienes permiso para exportar este expediente.", "error")
        return redirect(url_for("main.cases"))

    latest_documents = get_case_documents(case_id)
    latest_documents = [document for document in latest_documents if document["is_latest"]]
    if not latest_documents:
        flash("Todavía no hay documentos generados para exportar.", "error")
        return redirect(url_for("main.case_detail", case_id=case_id))

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for document in latest_documents:
            file_path = Path(document["output_path"])
            if file_path.exists():
                archive.write(file_path, arcname=file_path.name)
            if document.get("signed_pdf_path"):
                signed_path = Path(document["signed_pdf_path"])
                if signed_path.exists():
                    archive.write(signed_path, arcname=signed_path.name)
        for uploads in get_family_signed_documents(case_id).values():
            for upload in uploads:
                path = Path(upload["output_path"])
                if path.exists():
                    archive.write(path, arcname=path.name)

    buffer.seek(0)
    zip_name = f"expediente-{safe_filename(case['case_number'])}.zip"
    log_action("download_zip", "case", case_id, zip_name)
    return send_file(buffer, as_attachment=True, download_name=zip_name, mimetype="application/zip")


@main_bp.get("/documents/<int:document_id>/download")
@login_required
def download_document(document_id: int):
    db = get_db()
    row = db.execute("SELECT * FROM generated_documents WHERE id = ?", (document_id,)).fetchone()
    if row is None:
        return redirect(url_for("main.dashboard"))
    case = db.execute("SELECT * FROM cases WHERE id = ?", (row["case_id"],)).fetchone()
    if not user_can_access_case(case):
        flash("No tienes permiso para descargar este documento.", "error")
        return redirect(url_for("main.cases"))
    log_action("download_docx", "document", row["case_id"], row["template_name"])
    return send_file(row["output_path"], as_attachment=True)


@main_bp.get("/documents/<int:document_id>/sign")
@login_required
def signature_sign_page(document_id: int):
    document = get_signature_request_for_document(document_id)
    if document is None:
        flash("El documento no tiene una firma pendiente asociada.", "error")
        return redirect(url_for("main.dashboard"))

    case = get_case(document["case_id"])
    if not user_can_access_case(case):
        flash("No tienes permiso para acceder a este expediente.", "error")
        return redirect(url_for("main.cases"))

    if normalize_email(document["signer_email"]) != current_user_email():
        flash("Este documento no te corresponde para firma.", "error")
        return redirect(url_for("main.case_detail", case_id=document["case_id"]))

    if not document["is_latest"]:
        flash("Solo se puede firmar la última versión de cada documento.", "error")
        return redirect(url_for("main.case_detail", case_id=document["case_id"]))

    if (document["signature_status"] or "") == "signed":
        flash("Ese documento ya está firmado.", "info")
        return redirect(url_for("main.case_detail", case_id=document["case_id"]))

    doc_number = document["doc_number"] or infer_doc_number_from_template_name(document["template_name"])
    if doc_number == "09" and not instructor_report_is_signed(document["case_id"]):
        flash("No se puede firmar el documento 09 hasta que el informe del instructor esté generado y firmado.", "error")
        return redirect(url_for("main.case_detail", case_id=document["case_id"]))

    return render_template(
        "signatures/sign.html",
        case=case,
        document=document,
        csrf_token=get_signature_csrf_token(),
    )


@main_bp.get("/documents/<int:document_id>/signature-preview")
@login_required
def signature_preview(document_id: int):
    document = get_signature_request_for_document(document_id)
    if document is None:
        return redirect(url_for("main.dashboard"))

    case = get_case(document["case_id"])
    if not user_can_access_case(case):
        flash("No tienes permiso para ver esta vista previa.", "error")
        return redirect(url_for("main.cases"))

    if (document["signature_status"] or "") == "signed" and document["signed_pdf_path"]:
        preview_path = Path(document["signed_pdf_path"])
    else:
        try:
            preview_path = build_unsigned_pdf(document, document)
        except SignatureIntegrationError as exc:
            flash(str(exc), "error")
            return redirect(url_for("main.case_detail", case_id=document["case_id"]))

    return send_file(preview_path, mimetype="application/pdf")


@main_bp.get("/api/signatures/<int:document_id>/prepare")
@login_required
def prepare_signature(document_id: int):
    document = get_signature_request_for_document(document_id)
    if document is None:
        return jsonify({"error": "El documento no tiene firma pendiente."}), 404

    if normalize_email(document["signer_email"]) != current_user_email():
        return jsonify({"error": "No autorizado."}), 403

    if not document["is_latest"]:
        return jsonify({"error": "Solo se puede firmar la última versión."}), 409

    if (document["signature_status"] or "") != "pending_signature":
        return jsonify({"error": "La firma ya no está pendiente."}), 409

    doc_number = document["doc_number"] or infer_doc_number_from_template_name(document["template_name"])
    if doc_number == "09" and not instructor_report_is_signed(document["case_id"]):
        return jsonify({"error": "No se puede firmar el documento 09 hasta que el informe del instructor esté generado y firmado."}), 409

    try:
        pdf_path = build_unsigned_pdf(document, document)
        pdf_base64 = base64.b64encode(pdf_path.read_bytes()).decode("utf-8")
    except SignatureIntegrationError as exc:
        return jsonify({"error": str(exc)}), 400

    detail_url = signature_sign_url(document_id)
    extra_params = build_signature_extra_params(
        document["signer_name"],
        detail_url,
        document["signer_role"],
    )
    return jsonify(
        {
            "status": "success",
            "pdf_base64": pdf_base64,
            "extra_params": extra_params,
        }
    )


@main_bp.post("/api/signatures/<int:document_id>/save")
@login_required
def save_signature(document_id: int):
    document = get_signature_request_for_document(document_id)
    if document is None:
        return jsonify({"error": "El documento no tiene firma pendiente."}), 404

    if normalize_email(document["signer_email"]) != current_user_email():
        return jsonify({"error": "No autorizado."}), 403

    if not document["is_latest"]:
        return jsonify({"error": "Solo se puede firmar la última versión."}), 409

    expected_token = session.get("csrf_token", "")
    received_token = request.headers.get("X-CSRF-Token", "")
    if not expected_token or not received_token or received_token != expected_token:
        return jsonify({"error": "CSRF token inválido."}), 403

    if (document["signature_status"] or "") == "signed":
        return jsonify({"error": "El documento ya está firmado."}), 409

    doc_number = document["doc_number"] or infer_doc_number_from_template_name(document["template_name"])
    if doc_number == "09" and not instructor_report_is_signed(document["case_id"]):
        return jsonify({"error": "No se puede firmar el documento 09 hasta que el informe del instructor esté generado y firmado."}), 409

    payload = request.get_json(silent=True) or {}
    signed_b64 = payload.get("signed_b64", "")
    if not signed_b64:
        return jsonify({"error": "No se ha recibido el PDF firmado."}), 400

    try:
        signed_bytes = base64.b64decode(signed_b64, validate=True)
    except Exception:
        return jsonify({"error": "La firma recibida no es válida."}), 400

    if not signed_bytes.startswith(b"%PDF"):
        return jsonify({"error": "El documento firmado no es un PDF válido."}), 400

    unsigned_pdf = Path(document["pdf_path"]) if document["pdf_path"] else build_unsigned_pdf(document, document)
    signed_path = build_signed_pdf_path(unsigned_pdf, document["signer_role"])
    signed_path.write_bytes(signed_bytes)

    db = get_db()
    db.execute(
        """
        UPDATE signature_requests
        SET status = 'signed',
            signed_pdf_path = ?,
            completed_at = CURRENT_TIMESTAMP,
            last_error = NULL
        WHERE id = ?
        """,
        (str(signed_path), document["id"]),
    )
    if doc_number == "12":
        db.execute(
            """
            UPDATE cases
            SET status = ?, closed_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (FINAL_CASE_STATUS, document["case_id"]),
        )
    db.commit()
    if doc_number == "09" and payload.get("send_final_email"):
        send_final_coordination_email_for_document(document)
    log_action("sign", "document", document["case_id"], document["template_name"])
    return jsonify({"status": "success"})


@main_bp.post("/documents/<int:document_id>/family-signed")
@login_required
def upload_family_signed_document(document_id: int):
    db = get_db()
    document = db.execute("SELECT * FROM generated_documents WHERE id = ?", (document_id,)).fetchone()
    if document is None:
        abort(404)
    case = get_case(document["case_id"])
    if not user_can_access_case(case):
        abort(403)
    if document["doc_number"] not in FAMILY_SIGNED_DOCUMENT_LABELS or not document["is_latest"]:
        abort(400)
    uploaded = request.files.get("family_signed_pdf")
    if not uploaded or not uploaded.filename or Path(uploaded.filename).suffix.lower() != ".pdf":
        flash("Selecciona el documento firmado por la familia en formato PDF.", "error")
        return redirect(url_for("main.case_detail", case_id=case["id"]))
    data = uploaded.stream.read(8 * 1024 * 1024 + 1)
    if len(data) > 8 * 1024 * 1024:
        flash("El PDF de la familia no puede superar los 8 MB.", "error")
        return redirect(url_for("main.case_detail", case_id=case["id"]))
    if not data.startswith(b"%PDF-") or b"%%EOF" not in data[-4096:]:
        flash("El archivo no tiene un formato PDF válido.", "error")
        return redirect(url_for("main.case_detail", case_id=case["id"]))
    folder = Path(current_app.config["GENERATED_DOCS_DIR"]) / f"case-{case['id']}" / "family_signed"
    folder.mkdir(parents=True, exist_ok=True)
    label = FAMILY_SIGNED_DOCUMENT_LABELS[document["doc_number"]]
    name = f"{document['doc_number']} - {label} - firmado-familia - v{document['version_number']:02d} - {secrets.token_hex(8)}.pdf"
    path = folder / name
    created = False
    try:
        with path.open("xb") as stream:
            created = True
            stream.write(data)
        db.execute(
            """INSERT INTO family_signed_documents
               (generated_document_id, output_path, sha256, uploaded_by_user_id)
               VALUES (?, ?, ?, ?)""",
            (document_id, str(path), hashlib.sha256(data).hexdigest(), g.user["id"]),
        )
        db.commit()
    except Exception:
        db.rollback()
        if created:
            path.unlink(missing_ok=True)
        raise
    log_action("upload_family_signed_pdf", "document", case["id"], f"{document['doc_number']} - {label} v{document['version_number']:02d}")
    flash("PDF firmado por la familia guardado en el expediente.", "success")
    return redirect(url_for("main.case_detail", case_id=case["id"]))


@main_bp.get("/family-signed/<int:upload_id>/download")
@login_required
def download_family_signed_document(upload_id: int):
    upload = get_db().execute(
        """SELECT family_signed_documents.*, generated_documents.case_id, generated_documents.template_name
           FROM family_signed_documents
           JOIN generated_documents ON generated_documents.id = family_signed_documents.generated_document_id
           WHERE family_signed_documents.id = ?""", (upload_id,),
    ).fetchone()
    if upload is None:
        abort(404)
    if not user_can_access_case(get_case(upload["case_id"])):
        abort(403)
    path = Path(upload["output_path"])
    if not path.is_file():
        abort(404)
    log_action("download_family_signed_pdf", "document", upload["case_id"], f"{upload['template_name']}: PDF de la familia")
    return send_file(path, as_attachment=True, mimetype="application/pdf")


@main_bp.post("/documents/<int:document_id>/send-final-coordination-email")
@login_required
def send_final_coordination_email_route(document_id: int):
    document = get_signature_request_for_document(document_id)
    if document is None:
        flash("No se ha encontrado el documento.", "error")
        return redirect(url_for("main.dashboard"))

    case = get_case(document["case_id"])
    if not user_can_access_case(case):
        flash("No tienes permiso para esta acción.", "error")
        return redirect(url_for("main.cases"))

    doc_number = document["doc_number"] or infer_doc_number_from_template_name(document["template_name"])
    if doc_number != "09":
        flash("Este aviso solo aplica al documento 09.", "error")
        return redirect(url_for("main.case_detail", case_id=document["case_id"]))

    if (document["signature_status"] or "") != "signed":
        flash("El documento 09 debe estar firmado antes de avisar a oficina.", "error")
        return redirect(url_for("main.case_detail", case_id=document["case_id"]))

    if document["coordination_email_sent_at"]:
        flash("Ese aviso ya fue enviado.", "info")
        return redirect(url_for("main.case_detail", case_id=document["case_id"]))

    send_final_coordination_email_for_document(document)
    flash("Se ha avisado a Elisa María Sánchez para que pueda coordinar la cita con dirección.", "success")
    return redirect(url_for("main.case_detail", case_id=document["case_id"]))


@main_bp.get("/signatures/<int:document_id>/download")
@login_required
def download_signed_document(document_id: int):
    document = get_signature_request_for_document(document_id)
    if document is None or not document["signed_pdf_path"]:
        flash("No existe un PDF firmado para este documento.", "error")
        return redirect(url_for("main.dashboard"))

    case = get_case(document["case_id"])
    if not user_can_access_case(case):
        flash("No tienes permiso para descargar este PDF firmado.", "error")
        return redirect(url_for("main.cases"))
    log_action("download_signed_pdf", "document", document["case_id"], document["template_name"])
    return send_file(document["signed_pdf_path"], as_attachment=True)


@main_bp.route("/storage", methods=("GET", "POST"))
@main_bp.route("/retriever", methods=("GET", "POST"))
def autofirma_bridge():
    operation = request.values.get("op", "")
    item_id = request.values.get("id", "")

    if operation == "put":
        payload = request.values.get("dat", "")
        if not item_id or not payload:
            return ("err-01:=Missing parameters", 400, {"Content-Type": "text/plain; charset=utf-8"})
        db = get_db()
        db.execute(
            """
            INSERT INTO intermediate_store (id, payload, created_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(id) DO UPDATE SET payload = excluded.payload, created_at = CURRENT_TIMESTAMP
            """,
            (item_id, payload),
        )
        db.commit()
        return ("OK", 200, {"Content-Type": "text/plain; charset=utf-8"})

    if operation == "get":
        if not item_id:
            return ("err-01:=Missing id", 400, {"Content-Type": "text/plain; charset=utf-8"})
        row = get_db().execute("SELECT payload FROM intermediate_store WHERE id = ?", (item_id,)).fetchone()
        if not row:
            return ("err-06:=No data", 200, {"Content-Type": "text/plain; charset=utf-8"})
        return (row["payload"], 200, {"Content-Type": "text/plain; charset=utf-8"})

    return ("OK", 200, {"Content-Type": "text/plain; charset=utf-8"})


@main_bp.post("/documents/<int:document_id>/delete")
@admin_required
def delete_document(document_id: int):
    db = get_db()
    row = db.execute(
        """
        SELECT generated_documents.*, signature_requests.pdf_path, signature_requests.signed_pdf_path
        FROM generated_documents
        LEFT JOIN signature_requests ON signature_requests.generated_document_id = generated_documents.id
        WHERE generated_documents.id = ?
        """,
        (document_id,),
    ).fetchone()
    if row is None:
        flash("El documento no existe.", "error")
        return redirect(url_for("main.dashboard"))

    signature_row = db.execute(
        "SELECT status FROM signature_requests WHERE generated_document_id = ?",
        (document_id,),
    ).fetchone()
    if signature_row and signature_row["status"] == "signed":
        flash("No se puede borrar un documento ya firmado. Si necesitas cambios, genera una nueva versión.", "error")
        return redirect(url_for("main.case_detail", case_id=row["case_id"]))

    if db.execute("SELECT 1 FROM family_signed_documents WHERE generated_document_id = ?", (document_id,)).fetchone():
        flash("No se puede borrar un documento con un PDF aportado por la familia.", "error")
        return redirect(url_for("main.case_detail", case_id=row["case_id"]))

    for key in ("output_path", "pdf_path", "signed_pdf_path"):
        if row[key]:
            path = Path(row[key])
            if path.exists():
                path.unlink()

    parent = Path(row["output_path"]).parent
    if parent.exists():
        shutil.rmtree(parent / "signed", ignore_errors=True)
        try:
            (parent / "pdf").rmdir()
        except OSError:
            pass
        try:
            parent.rmdir()
        except OSError:
            pass

    db.execute("DELETE FROM generated_documents WHERE id = ?", (document_id,))
    db.commit()
    log_action("delete", "document", row["case_id"], row["template_name"])
    flash("Documento borrado.", "success")
    return redirect(url_for("main.case_detail", case_id=row["case_id"]))
