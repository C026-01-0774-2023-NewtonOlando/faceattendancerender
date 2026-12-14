import base64
import numpy as np
import cv2
import os
import threading
import time
from datetime import datetime, timedelta
from flask import (
    Flask,
    render_template,
    request,
    jsonify,
    redirect,
    session,
    url_for,
    send_from_directory
)
from database.dashboard_queries import (
    get_subject_attendance_stats
)

# Recognition Import
from recognition.recognizer import FaceRecognizer

# Database Queries Imports
from database.db import get_connection
from database.exam_file_queries import (
    save_exam,
    get_latest_exam,
    get_all_exams
)
from database.eligibility_queries import check_student_eligibility
from database.student_queries import get_all_students
from database.attendance_queries import mark_attendance, get_all_attendance, mark_absent_students, close_class
from database.subject_queries import (
    get_all_subjects,
    add_subject,
    delete_subject,
    get_current_subject
)
from database.exam_queries import get_exam_status, enable_exam, disable_exam

# Middleware
from admin.auth import login_required

# Initialize App
app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-only-change-me-in-render")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# App Configurations
# NOTE: runtime uploads are EPHEMERAL on Render free (lost on spin-down /
# redeploy). Exam PDFs committed in uploads/exams/ ship with the repo;
# PDFs uploaded after deploy only last until the instance restarts.
UPLOAD_FOLDER = os.path.join(BASE_DIR, "uploads", "exams")

app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER

# Ensure the upload folder exists
if not os.path.exists(UPLOAD_FOLDER):
    os.makedirs(UPLOAD_FOLDER)

# =====================================
# LOAD RECOGNIZER (LAZILY)
# =====================================
# Loading InsightFace (buffalo_l/s) at import time OOMs / times out on
# Render free (512 MB RAM, 0.1 CPU) and downloads ~100-300 MB of models
# before the port even opens. Load on first recognition request instead,
# and never let a model failure take the whole site down.
_recognizer = None
_recognizer_error = None
_recognizer_lock = threading.Lock()


def get_recognizer():
    global _recognizer, _recognizer_error
    if _recognizer is not None:
        return _recognizer
    from config import DISABLE_FACE_RECOGNITION

    if DISABLE_FACE_RECOGNITION:
        _recognizer_error = "Face recognition disabled (DISABLE_FACE_RECOGNITION=1)"
        return None
    with _recognizer_lock:
        if _recognizer is not None:
            return _recognizer
        try:
            _recognizer = FaceRecognizer()
        except Exception as exc:  # missing model/OOM/deps -> degrade gracefully
            _recognizer_error = str(exc)
            print(f"Face recognizer unavailable: {exc}")
            return None
    return _recognizer

# Track processed (subject_code, date) pairs to avoid redundant absent marking
_processed_absent = set()


def _auto_mark_absent():
    """Background thread: marks Absent for students who didn't sign in
    once a scheduled class time has passed."""
    while True:
        try:
            from database.subject_queries import get_all_subjects
            now = datetime.now()
            today = now.date()
            current_time = now.time()
            today_name = now.strftime("%A")

            subjects = get_all_subjects() or []

            for sub in subjects:
                subject_code = sub.get("subject_code")
                day_of_week = sub.get("day_of_week")
                start_t = _mysql_time_to_time(sub.get("start_time"))
                end_t = _mysql_time_to_time(sub.get("end_time"))

                if not day_of_week or not start_t or not end_t:
                    continue

                key = (subject_code, str(today))
                if key in _processed_absent:
                    continue

                # Only process classes scheduled for today
                if str(day_of_week).strip().lower() != today_name.lower():
                    continue

                # Class time has passed -> mark absent students
                if current_time > end_t:
                    mark_absent_students(subject_code, today)
                    _processed_absent.add(key)

        except Exception as e:
            print(f"Auto absent error: {e}")

        time.sleep(60)


# Start automatic absent-marking background thread.
# Disabled by default on Render (see config.ENABLE_BACKGROUND_THREAD):
# it polls the cloud DB every 60s and burns free-tier Request Units.
from config import ENABLE_BACKGROUND_THREAD as _ENABLE_BG_THREAD

if _ENABLE_BG_THREAD:
    absent_thread = threading.Thread(target=_auto_mark_absent, daemon=True)
    absent_thread.start()


# =====================================
# HELPER: MYSQL TIME CONVERSION
# =====================================
def _mysql_time_to_time(val):
    if val is None:
        return None
    if isinstance(val, timedelta):
        total_secs = int(val.total_seconds())
        hours = (total_secs // 3600) % 24
        minutes = (total_secs % 3600) // 60
        seconds = total_secs % 60
        return datetime.strptime(f"{hours}:{minutes}:{seconds}", "%H:%M:%S").time()
    if isinstance(val, str):
        for fmt in ("%H:%M:%S", "%H:%M"):
            try:
                return datetime.strptime(val.strip(), fmt).time()
            except ValueError:
                continue
    return val


# =====================================
# HELPER: STUDENT PORTAL SCHEDULE & EXAMS DATA
# =====================================
def _get_student_portal_context():
    now = datetime.now()
    current_time = now.time()
    today_name = now.strftime("%A")

    subjects = get_all_subjects() or []
    today_classes = []
    weekly_classes = []
    live_class = None
    next_class = None

    for sub in subjects:
        start_t = _mysql_time_to_time(sub.get("start_time"))
        end_t = _mysql_time_to_time(sub.get("end_time"))

        sub_info = {
            "subject_code": sub.get("subject_code", ""),
            "subject_name": sub.get("subject_name", ""),
            "day_of_week": sub.get("day_of_week", ""),
            "start_str": start_t.strftime("%H:%M") if start_t else "--:--",
            "end_str": end_t.strftime("%H:%M") if end_t else "--:--",
            "start_t": start_t,
            "end_t": end_t,
            "status": "scheduled",
            "is_next": False
        }
        weekly_classes.append(sub_info)

        if str(sub.get("day_of_week", "")).strip().lower() == today_name.lower():
            if start_t and end_t:
                if start_t <= current_time <= end_t:
                    sub_info["status"] = "live"
                    live_class = sub_info
                elif current_time < start_t:
                    sub_info["status"] = "upcoming"
                else:
                    sub_info["status"] = "completed"
            today_classes.append(sub_info)

    # Sort today's classes chronologically and highlight the nearest upcoming one
    today_classes.sort(key=lambda x: x["start_t"] or datetime.min.time())
    for cls in today_classes:
        if cls["status"] == "upcoming" and next_class is None:
            cls["is_next"] = True
            next_class = cls

    # Fetch scheduled exams
    exam_enabled = get_exam_status()
    raw_exams = get_all_exams() or []
    upcoming_exams = []

    for ex in raw_exams:
        ex_date = ex.get("exam_date")
        ex_start = _mysql_time_to_time(ex.get("start_time")) if ex.get("start_time") else None
        duration = ex.get("duration_minutes")

        if ex_date and ex_start:
            start_dt = datetime.combine(ex_date, ex_start)
            end_dt = start_dt + timedelta(minutes=int(duration or 60))
            schedule_str = f"{start_dt.strftime('%d %b %Y')} • {start_dt.strftime('%H:%M')} - {end_dt.strftime('%H:%M')}"
        else:
            schedule_str = "Open Now (No time limit)"

        upcoming_exams.append({
            "exam_title": ex.get("exam_title", "Examination"),
            "subject_code": ex.get("subject_code", ""),
            "minimum_percentage": ex.get("minimum_percentage", 70),
            "schedule_str": schedule_str
        })

    return {
        "today_name": today_name,
        "today_classes": today_classes,
        "weekly_classes": weekly_classes,
        "live_class": live_class,
        "next_class": next_class,
        "upcoming_exams": upcoming_exams,
        "exam_enabled": exam_enabled
    }


# =====================================
# ERROR HANDLER: surface real 500 cause
# =====================================
@app.errorhandler(500)
def _handle_500(err):
    import traceback
    traceback.print_exc()
    return f"Internal Server Error: {repr(err)}", 500


# =====================================
# HOME
# =====================================
@app.route("/")
def home():
    return render_template("index.html")


@app.route("/healthz")
def healthz():
    """Liveness probe (also useful to wake a spun-down Render instance)."""
    db_ok = False
    try:
        conn = get_connection(retries=1)
        conn.cursor().execute("SELECT 1")
        conn.close()
        db_ok = True
    except Exception:
        db_ok = False
    return jsonify({
        "status": "ok",
        "database": "connected" if db_ok else "unavailable",
        # Non-secret diagnostics: shows which DB host this instance is
        # actually using (catches "still localhost" env-var mistakes).
        "database_target": _db_target(),
        "recognizer": "loaded" if _recognizer is not None else "lazy/not-loaded",
    })


def _db_target():
    try:
        from config import MYSQL_HOST, MYSQL_PORT, MYSQL_DATABASE

        return f"{MYSQL_HOST}:{MYSQL_PORT}/{MYSQL_DATABASE}"
    except Exception:
        return "unknown"


# =====================================
# STUDENT PORTAL
# =====================================
@app.route("/student")
def student_portal():
    return render_template("student_portal.html", **_get_student_portal_context())


# =====================================
# STUDENT DASHBOARD
# =====================================
@app.route("/student_dash")
def student_dashboard_home():
    return render_template("student_dashboard.html")


@app.route("/student/attendance")
def student_attendance():
    return render_template("student_attendance.html")


# =====================================
# STUDENT EXAM PAGE
# =====================================
@app.route("/student_exam", methods=["GET", "POST"])
@app.route("/student/exam", methods=["GET", "POST"])
def student_exam_submit():
    if request.method == "POST":
        student_id = request.form.get("student_id")
        return redirect(f"/exam_portal/{student_id}")
    return render_template("student_exam.html")


# =====================================
# ADMIN: VIEW/SEARCH STUDENTS LIST
# =====================================
@app.route("/students")
@login_required
def students():
    search = request.args.get("search", "")
    students_list = get_all_students()
    filtered_students = []

    for student in students_list:
        if (
            search.lower() in student["student_id"].lower()
            or search.lower() in student["full_name"].lower()
        ):
            report = check_student_eligibility(student["student_id"])

            if len(report) > 0:
                average = sum(item["percentage"] for item in report) / len(report)
            else:
                average = 0

            student["attendance_percentage"] = round(average, 2)
            student["eligible"] = average >= 70
            filtered_students.append(student)

    return render_template(
        "students.html",
        students=filtered_students,
        search=search
    )


# =====================================
# ADMIN LOGIN
# =====================================
@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        username = request.form.get("username")
        password = request.form.get("password")

        from config import ADMIN_USERNAME, ADMIN_PASSWORD

        if username == ADMIN_USERNAME and password == ADMIN_PASSWORD:
            session["admin_logged_in"] = True
            return redirect("/admin/dashboard")

        return "Invalid Login"

    return render_template("admin_login.html")


# =====================================
# ADMIN LOGOUT
# =====================================
@app.route("/admin/logout")
def admin_logout():
    session.clear()
    return redirect("/admin/login")


# =====================================
# ADMIN DASHBOARD
# =====================================
@app.route("/admin/dashboard")
@login_required
def admin_dashboard():
    subject_stats = get_subject_attendance_stats()

    subject_labels = []
    subject_values = []

    for row in subject_stats:
        subject_labels.append(row["subject_code"])
        subject_values.append(row["total_attendance"])

    students_list = get_all_students()
    attendance_list = get_all_attendance()
    active_subject = get_current_subject()
    exam_enabled = get_exam_status()

    total_students = len(students_list)
    today_attendance = len(attendance_list)

    if active_subject:
        active_session = active_subject["subject_code"]
    else:
        active_session = "No Active Session"

    low_attendance_students = []
    eligible_students = 0
    not_eligible_students = 0
    total_percentage = 0
    highest_attendance = 0
    lowest_attendance = 100 if len(students_list) > 0 else 0

    for student in students_list:
        report = check_student_eligibility(student["student_id"])

        if len(report) > 0:
            average = sum(item["percentage"] for item in report) / len(report)
        else:
            average = 0

        average = round(average, 2)
        total_percentage += average

        if average > highest_attendance:
            highest_attendance = average

        if average < lowest_attendance:
            lowest_attendance = average

        if average >= 70:
            eligible_students += 1
        else:
            not_eligible_students += 1
            low_attendance_students.append({
                "student_id": student["student_id"],
                "full_name": student["full_name"],
                "percentage": average
            })

    if len(students_list) > 0:
        average_attendance = round(total_percentage / len(students_list), 2)
    else:
        average_attendance = 0

    return render_template(
        "admin_dashboard.html",
        subject_labels=subject_labels,
        subject_values=subject_values,
        average_attendance=average_attendance,
        highest_attendance=highest_attendance,
        lowest_attendance=lowest_attendance,
        low_attendance_students=low_attendance_students,
        eligible_students=eligible_students,
        not_eligible_students=not_eligible_students,
        students=students_list,
        total_students=total_students,
        today_attendance=today_attendance,
        active_session=active_session,
        exam_enabled=exam_enabled
    )


# =====================================
# ENABLE EXAM
# =====================================
@app.route("/admin/exam/on")
@login_required
def exam_on():
    enable_exam()
    return redirect("/admin/dashboard")


# =====================================
# DISABLE EXAM
# =====================================
@app.route("/admin/exam/off")
@login_required
def exam_off():
    disable_exam()
    return redirect("/admin/dashboard")


# =====================================
# LIVE FACE RECOGNITION (CLASS ATTENDANCE)
# =====================================
@app.route("/api/live_recognition", methods=["POST"])
def live_recognition():
    try:
        data = request.get_json()
        image_data = data.get("image")
        encoded = image_data.split(",")[1]
        image_bytes = base64.b64decode(encoded)
        np_array = np.frombuffer(image_bytes, np.uint8)
        frame = cv2.imdecode(np_array, cv2.IMREAD_COLOR)
        if frame is None:
            return jsonify({"status": "error", "message": "Invalid image"})

        recognizer = get_recognizer()
        if recognizer is None:
            return jsonify({
                "status": "recognizer_unavailable",
                "message": f"Face model not loaded: {_recognizer_error}",
            }), 503

        student_id, score = recognizer.recognize(frame)

        if student_id is None:
            return jsonify({"status": "no_face"})

        subject = get_current_subject()

        if not subject:
            return jsonify({
                "status": "no_active_class",
                "student_id": student_id,
                "score": float(score)
            })

        marked = mark_attendance(student_id, subject["subject_code"])

        if marked:
            return jsonify({
                "status": "attendance_marked",
                "student_id": student_id,
                "subject_code": subject["subject_code"],
                "subject_name": subject["subject_name"],
                "score": float(score)
            })

        return jsonify({
            "status": "already_marked",
            "student_id": student_id,
            "subject_code": subject["subject_code"],
            "subject_name": subject["subject_name"],
            "score": float(score)
        })

    except Exception as e:
        print(e)
        return jsonify({
            "status": "error",
            "message": str(e)
        })


# =====================================
# CLOSE CLASS SESSION (MARK ABSENT STUDENTS)
# =====================================
@app.route("/api/close_class", methods=["POST"])
@login_required
def close_class_route():
    try:
        data = request.get_json()
        subject_code = data.get("subject_code")

        if not subject_code:
            return jsonify({"status": "error", "message": "subject_code required"})

        close_class(subject_code)

        return jsonify({
            "status": "class_closed",
            "subject_code": subject_code,
            "message": "Absent students marked for today's class"
        })

    except Exception as e:
        print(e)
        return jsonify({
            "status": "error",
            "message": str(e)
        })


# =====================================
# VERIFY FACE & LOG EXAM ATTENDANCE
# =====================================
@app.route("/api/verify_exam_face", methods=["POST"])
def verify_exam_face():
    try:
        data = request.get_json()
        image_data = data.get("image")
        expected_id = str(data.get("student_id")).strip()
        exam_id = data.get("exam_id")
        subject_code = data.get("subject_code")
        is_initial = data.get("is_initial", False)

        encoded = image_data.split(",")[1]
        image_bytes = base64.b64decode(encoded)
        np_array = np.frombuffer(image_bytes, np.uint8)
        frame = cv2.imdecode(np_array, cv2.IMREAD_COLOR)
        if frame is None:
            return jsonify({
                "verified": False,
                "reason": "error",
                "message": "Error: Invalid image"
            })

        recognizer = get_recognizer()
        if recognizer is None:
            return jsonify({
                "verified": False,
                "reason": "recognizer_unavailable",
                "message": f"Face model not loaded: {_recognizer_error}"
            }), 503

        detected_id, score = recognizer.recognize(frame)

        if detected_id is None:
            return jsonify({
                "verified": False,
                "reason": "no_face",
                "message": "No face detected! Exam closed."
            })

        if str(detected_id).strip() != expected_id:
            return jsonify({
                "verified": False,
                "reason": "mismatch",
                "message": f"Unauthorized face detected ({detected_id})! Exam closed."
            })

        # Log exam attendance on initial unlock
        if is_initial and exam_id:
            conn = get_connection()
            cursor = conn.cursor()
            cursor.execute("""
                INSERT IGNORE INTO exam_attendance (student_id, exam_id, subject_code, status)
                VALUES (%s, %s, %s, 'Present')
            """, (expected_id, exam_id, subject_code))
            conn.commit()
            conn.close()

        return jsonify({
            "verified": True,
            "student_id": detected_id
        })

    except Exception as e:
        return jsonify({
            "verified": False,
            "reason": "error",
            "message": f"Error: {str(e)}"
        })


# =====================================
# UPLOAD EXAM (REPLACES OLD EXAM FOR SAME SUBJECT)
# =====================================
@app.route("/admin/upload_exam", methods=["GET", "POST"])
@login_required
def upload_exam():
    if request.method == "POST":
        exam_title = request.form.get("exam_title", "").strip()
        subject_code = request.form.get("subject_code", "").strip().upper()
        minimum_percentage = request.form.get("minimum_percentage") or 70

        # Optional schedule fields (None if left blank)
        exam_date = request.form.get("exam_date") or None
        start_time = request.form.get("start_time") or None
        duration_minutes = request.form.get("duration_minutes") or None

        pdf = request.files.get("pdf_file")

        if pdf and pdf.filename:
            # Timestamp prefix prevents browser from caching older PDFs
            timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
            filename = f"{timestamp}_{pdf.filename}"
            pdf.save(os.path.join(app.config["UPLOAD_FOLDER"], filename))

            conn = get_connection()
            cursor = conn.cursor()

            # Replace any previous exam uploaded for the same subject
            cursor.execute(
                "DELETE FROM exams WHERE UPPER(subject_code) = %s",
                (subject_code,)
            )

            cursor.execute("""
                INSERT INTO exams (
                    subject_code, exam_title, pdf_file, minimum_percentage,
                    exam_date, start_time, duration_minutes
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s)
            """, (
                subject_code, exam_title, filename, minimum_percentage,
                exam_date, start_time, duration_minutes
            ))

            conn.commit()
            conn.close()
            return redirect("/admin/dashboard")

    return render_template("upload_exam.html")


# =====================================
# ADMIN: VIEW EXAM ATTENDANCE LOGS
# =====================================
@app.route("/admin/exam_attendance")
@login_required
def admin_exam_attendance():
    conn = get_connection()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        SELECT ea.student_id, ea.subject_code, ea.verified_at, ea.status, e.exam_title
        FROM exam_attendance ea
        LEFT JOIN exams e ON ea.exam_id = e.id
        ORDER BY ea.verified_at DESC
    """)
    records = cursor.fetchall()
    conn.close()
    return render_template("exam_attendance.html", records=records)


# =====================================
# ELIGIBILITY REPORT
# =====================================
@app.route("/eligibility/<student_id>")
@login_required
def eligibility_report(student_id):
    report = check_student_eligibility(student_id)
    return render_template(
        "eligibility_report.html",
        student_id=student_id,
        report=report
    )


# =====================================
# EXAM PORTAL (STRICTLY FEEDS FROM ADMIN UPLOADS)
# =====================================
@app.route("/exam_portal/<student_id>", methods=["GET"])
def exam_portal(student_id):
    if not get_exam_status():
        return render_template(
            "student_exam.html",
            message="No exam available. The administrator has not enabled any examination."
        )

    exams = get_all_exams()

    if len(exams) == 0:
        return render_template(
            "student_exam.html",
            message="No exam has been uploaded by the administrator."
        )

    from database.eligibility_queries import check_exam_eligibility
    now = datetime.now()
    exam_results = []

    for exam in exams:
        result = check_exam_eligibility(
            student_id,
            exam["subject_code"],
            exam["minimum_percentage"]
        )

        exam_date = exam.get("exam_date")
        start_t = _mysql_time_to_time(exam.get("start_time")) if exam.get("start_time") else None
        duration = int(exam["duration_minutes"]) if exam.get("duration_minutes") else None

        # Enforce schedule only if admin set date & start_time; otherwise open immediately
        if exam_date and start_t:
            start_dt = datetime.combine(exam_date, start_t)
            end_dt = start_dt + timedelta(minutes=duration or 60)

            if now < start_dt:
                time_status = "upcoming"
            elif now > end_dt:
                time_status = "expired"
            else:
                time_status = "active"

            schedule_label = f"{start_dt.strftime('%Y-%m-%d %H:%M')} – {end_dt.strftime('%H:%M')} ({duration or 60} mins)"
        else:
            time_status = "active"
            schedule_label = "Open (No time restriction set)"

        exam_results.append({
            "exam": exam,
            "eligible": result["eligible"],
            "attendance": result["attendance_percentage"],
            "required": result["required_percentage"],
            "time_status": time_status,
            "schedule_label": schedule_label
        })

    return render_template(
        "exam_portal.html",
        student_id=student_id,
        exams=exam_results
    )


# =====================================
# STUDENT EXAM PORTAL (FIRST VERSION)
# =====================================
@app.route("/student/exam_status")
def student_exam_status():
    exam_enabled = get_exam_status()
    if not exam_enabled:
        return "Admin has not posted an exam yet."
    return render_template("student_exam_verification.html")


# =====================================
# SERVE PDF INLINE
# =====================================
@app.route("/uploads/<filename>")
def uploaded_file(filename):
    return send_from_directory(app.config["UPLOAD_FOLDER"], filename)


# =====================================
# VIEW ATTENDANCE RECORDS
# =====================================
@app.route("/attendance")
@login_required
def attendance():
    records = get_all_attendance()
    return render_template("attendance.html", attendance=records)


# =====================================
# REGISTER STUDENT PAGE
# =====================================
@app.route("/register")
@login_required
def register():
    return render_template("register_student.html")


@app.route("/register_student", methods=["POST"])
@login_required
def register_student():
    try:
        student_id = request.form.get("student_id")
        full_name = request.form.get("full_name")
        course = request.form.get("course")
        year = request.form.get("year")

        images = request.files.getlist("images")

        upload_path = os.path.join(BASE_DIR, "dataset", student_id)

        if not os.path.exists(upload_path):
            os.makedirs(upload_path)

        for i, img in enumerate(images):
            img_path = os.path.join(upload_path, f"{i}.jpg")
            img.save(img_path)

        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO students (student_id, full_name, course, year)
            VALUES (%s, %s, %s, %s)
        """, (student_id, full_name, course, year))

        conn.commit()
        conn.close()

        return redirect("/students")

    except Exception as e:
        return f"Error: {str(e)}"


# =====================================
# SUBJECTS PAGE
# =====================================
@app.route("/admin/subjects")
@login_required
def subjects():
    subjects_list = get_all_subjects()
    return render_template("subjects.html", subjects=subjects_list)


# =====================================
# ADD SUBJECT
# =====================================
@app.route("/admin/subjects/add", methods=["POST"])
@login_required
def add_subject_route():
    subject_code = request.form.get("subject_code")
    subject_name = request.form.get("subject_name")
    day_of_week = request.form.get("day_of_week")
    start_time = request.form.get("start_time")
    end_time = request.form.get("end_time")

    add_subject(
        subject_code,
        subject_name,
        day_of_week,
        start_time,
        end_time
    )
    return redirect("/admin/subjects")


# =====================================
# DELETE SUBJECT
# =====================================
@app.route("/admin/subjects/delete/<subject_code>")
@login_required
def delete_subject_route(subject_code):
    delete_subject(subject_code)
    return redirect("/admin/subjects")


# =====================================
# ATTENDANCE REPORT
# =====================================
@app.route("/attendance/report")
@login_required
def attendance_report():
    students_list = get_all_students()
    report = []

    for student in students_list:
        eligibility = check_student_eligibility(student["student_id"])

        average = 0
        if len(eligibility) > 0:
            average = sum(item["percentage"] for item in eligibility) / len(eligibility)

        report.append({
            "student_id": student["student_id"],
            "full_name": student["full_name"],
            "course": student["course"],
            "percentage": round(average, 2),
            "eligible": average >= 70
        })

    return render_template("attendance_report.html", report=report)


# =====================================
# STUDENT PROFILE (MAIN ROUTE)
# =====================================
@app.route("/student/profile/<student_id>")
@login_required
def student_profile(student_id):
    try:
        students_list = get_all_students()
        selected_student = None

        for student in students_list:
            if student["student_id"] == student_id:
                selected_student = student
                break

        if not selected_student:
            return "Student not found", 404

        report = check_student_eligibility(student_id)

        if len(report) > 0:
            total = sum(item["percentage"] for item in report)
            overall_percentage = round(total / len(report), 2)
        else:
            overall_percentage = 0

        is_eligible = overall_percentage >= 70

        return render_template(
            "student_profile.html",
            student=selected_student,
            report=report,
            overall_percentage=overall_percentage,
            is_eligible=is_eligible
        )

    except Exception as e:
        print("Student profile error:", e)
        return "Internal Server Error", 500


# =====================================
# STUDENT PROFILE SHORT URL
# =====================================
@app.route("/student/<student_id>")
@login_required
def student_profile_short(student_id):
    return redirect(url_for("student_profile", student_id=student_id))


# =====================================
# STUDENT DASHBOARD SPECIFIC VIEW
# =====================================
@app.route("/student/dashboard/<student_id>")
def student_dashboard_view(student_id):
    from database.student_queries import get_student

    student = get_student(student_id)
    exam_enabled = get_exam_status()
    report = check_student_eligibility(student_id)
    eligible = False

    for item in report:
        if item["eligible"]:
            eligible = True
            break

    return render_template(
        "student_dashboard.html",
        student=student,
        exam_enabled=exam_enabled,
        eligible=eligible
    )


# =====================================
# STUDENT EXAM PAGE (SECOND VERSION)
# =====================================
@app.route("/student/exam/check", methods=["GET", "POST"])
def student_exam_details():
    if request.method == "POST":
        student_id = request.form.get("student_id")
        return redirect(url_for("exam_portal", student_id=student_id))

    exam_enabled = get_exam_status()

    if not exam_enabled:
        return render_template(
            "student_exam.html",
            message="Admin has not enabled any exam."
        )

    exam = get_latest_exam()

    if not exam:
        return render_template(
            "student_exam.html",
            message="No exam has been uploaded yet."
        )

    return render_template("student_exam_verification.html")


# =====================================
# TEST ROUTE
# =====================================
@app.route("/test")
def test():
    return jsonify({"status": "running"})


# =====================================
# RUN APPLICATION
# =====================================
if __name__ == "__main__":
    # Local dev only. On Render, gunicorn serves the app and binds $PORT:
    #   gunicorn app:app --bind 0.0.0.0:$PORT --workers 1 --threads 2 --timeout 120
    port = int(os.environ.get("PORT", "5000"))
    app.run(
        debug=os.environ.get("FLASK_DEBUG", "1") == "1",
        host="0.0.0.0",
        port=port
    )