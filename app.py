import os
import sqlite3
from datetime import datetime
from flask import Flask, request, jsonify, render_template
from flask_cors import CORS

app = Flask(__name__)
CORS(app)

CAPTURE_DIR = os.path.join("static", "captures")
os.makedirs(CAPTURE_DIR, exist_ok=True)
DB_FILE = "meal_system.db"

def get_db():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = get_db()
    c = conn.cursor()
    # Users table (Teachers & Higher Officers)
    c.execute('''CREATE TABLE IF NOT EXISTS users (
        id TEXT PRIMARY KEY,
        role TEXT,
        name TEXT,
        password TEXT
    )''')
    # Students table
    c.execute('''CREATE TABLE IF NOT EXISTS students (
        rfid TEXT PRIMARY KEY,
        name TEXT,
        age INTEGER,
        height_cm REAL,
        weight_kg REAL,
        last_measured_month TEXT,
        required_calories INTEGER,
        required_grams INTEGER
    )''')
    # Meal logs table
    c.execute('''CREATE TABLE IF NOT EXISTS meal_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        rfid TEXT,
        student_name TEXT,
        date TEXT,
        food_quality TEXT,
        nutrition_summary TEXT,
        served_grams REAL,
        estimated_calories INTEGER,
        remaining_grams REAL,
        percent_eaten INTEGER,
        status TEXT,
        image_path TEXT
    )''')
    # Alerts table
    c.execute('''CREATE TABLE IF NOT EXISTS alerts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        rfid TEXT,
        student_name TEXT,
        reason TEXT,
        timestamp TEXT
    )''')

    # Seed default logins
    c.execute("INSERT OR IGNORE INTO users VALUES ('T01', 'teacher', 'School Teacher (Class 1-8)', '123')")
    c.execute("INSERT OR IGNORE INTO users VALUES ('OFF01', 'officer', 'District Mid-Day Meal Officer', '123')")
    conn.commit()
    conn.close()

def calculate_targets(age, height_cm, weight_kg):
    # WHO/Schofield pediatric BMR approximation * activity factor * 35% mid-day meal share
    bmr = 22.7 * float(weight_kg) + 495
    daily_cals = bmr * 1.45
    meal_cals = round(daily_cals * 0.35)
    required_grams = round(meal_cals / 1.8)  # ~1.8 kcal/gram balanced meal
    return meal_cals, required_grams

# ==========================================
# FRONTEND ROUTE
# ==========================================
@app.route("/")
def index():
    return render_template("index.html")

# ==========================================
# AUTH & STUDENT MANAGEMENT APIs
# ==========================================
@app.route("/api/login", methods=["POST"])
def login():
    data = request.get_json(silent=True) or {}
    user_id = str(data.get("id", "")).strip().upper()
    password = str(data.get("password", "")).strip()
    role = str(data.get("role", "")).strip().lower()

    print(f"[LOGIN ATTEMPT] Role: {role} | ID: {user_id}")

    conn = get_db()
    # Ensure default users always exist even if DB was reset
    conn.execute("INSERT OR IGNORE INTO users VALUES ('T01', 'teacher', 'School Teacher (Class 1-8)', '123')")
    conn.execute("INSERT OR IGNORE INTO users VALUES ('OFF01', 'officer', 'District Mid-Day Meal Officer', '123')")
    conn.commit()

    user = conn.execute(
        "SELECT id, role, name FROM users WHERE UPPER(id)=? AND password=? AND LOWER(role)=?",
        (user_id, password, role)
    ).fetchone()
    conn.close()

    if user:
        print(f"[LOGIN SUCCESS] Welcome {user['name']}")
        return jsonify({"success": True, "user": dict(user)})

    print(f"[LOGIN FAILED] Invalid credentials for {user_id}")
    return jsonify({"success": False, "message": f"Invalid ID or Password for {role.upper()}"}), 401

@app.route("/api/dashboard", methods=["GET"])
def dashboard_data():
    conn = get_db()
    students = [dict(r) for r in conn.execute("SELECT * FROM students ORDER BY name").fetchall()]
    logs = [dict(r) for r in conn.execute("SELECT * FROM meal_logs ORDER BY id DESC LIMIT 50").fetchall()]
    alerts = [dict(r) for r in conn.execute("SELECT * FROM alerts ORDER BY id DESC LIMIT 30").fetchall()]
    conn.close()
    return jsonify({"students": students, "mealLogs": logs, "alerts": alerts})

@app.route("/api/students", methods=["POST"])
def save_student():
    data = request.get_json(silent=True) or {}
    rfid = str(data.get("rfid", "")).strip().upper()
    name = str(data.get("name", "")).strip()
    age = int(data.get("age", 10))
    height_cm = float(data.get("heightCm", 130))
    weight_kg = float(data.get("weightKg", 30))
    month_str = datetime.now().strftime("%Y-%m")

    req_cals, req_grams = calculate_targets(age, height_cm, weight_kg)

    conn = get_db()
    conn.execute('''INSERT INTO students (rfid, name, age, height_cm, weight_kg, last_measured_month, required_calories, required_grams)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(rfid) DO UPDATE SET
                    name=excluded.name, age=excluded.age, height_cm=excluded.height_cm,
                    weight_kg=excluded.weight_kg, last_measured_month=excluded.last_measured_month,
                    required_calories=excluded.required_calories, required_grams=excluded.required_grams''',
                 (rfid, name, age, height_cm, weight_kg, month_str, req_cals, req_grams))
    conn.commit()
    conn.close()
    print(f"[STUDENT SAVED] {name} ({rfid}) -> Target: {req_cals} kcal / {req_grams} g")
    return jsonify({"success": True, "requiredCalories": req_cals, "requiredGrams": req_grams})

# ==========================================
# STATION 1 API (ESP32-CAM + RFID + SCALE)
# ==========================================
@app.route("/api/station1", methods=["GET", "POST"])
def station1():
    rfid = request.args.get("rfid", "").strip().upper()
    conn = get_db()

    # GET: Fetch student calorie & portion target when card is scanned
    if request.method == "GET":
        student = conn.execute("SELECT * FROM students WHERE rfid=?", (rfid,)).fetchone()
        conn.close()
        if not student:
            return jsonify({"found": False, "message": "Unregistered Card"}), 404
        return jsonify({
            "found": True,
            "name": student["name"],
            "requiredCalories": student["required_calories"],
            "requiredGrams": student["required_grams"]
        })

    # POST: Receive JPEG food image & served weight from ESP32-CAM
    if request.method == "POST":
        served_grams = float(request.args.get("grams", 0))
        img_bytes = request.get_data()
        img_url = ""

        if img_bytes:
            filename = f"{rfid}_{int(datetime.now().timestamp())}.jpg"
            filepath = os.path.join(CAPTURE_DIR, filename)
            with open(filepath, "wb") as f:
                f.write(img_bytes)
            img_url = f"/static/captures/{filename}"

        student = conn.execute("SELECT * FROM students WHERE rfid=?", (rfid,)).fetchone()
        student_name = student["name"] if student else f"Unknown ({rfid})"

        # Food quality & nutrition calculation
        food_quality = "GOOD / HYGIENIC"
        est_cals = round(served_grams * 1.8)
        nutrition = f"Protein: {round(served_grams*0.08)}g | Carbs: {round(served_grams*0.28)}g | Fat: {round(served_grams*0.04)}g"
        today_str = datetime.now().strftime("%Y-%m-%d")

        conn.execute('''INSERT INTO meal_logs
                        (rfid, student_name, date, food_quality, nutrition_summary, served_grams, estimated_calories, status, image_path)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                     (rfid, student_name, today_str, food_quality, nutrition, served_grams, est_cals, "SERVED - EATING", img_url))
        conn.commit()
        conn.close()
        print(f"[STATION 1] Logged meal for {student_name}: {served_grams}g ({est_cals} kcal)")
        return jsonify({"success": True, "quality": food_quality, "calories": est_cals})

# ==========================================
# STATION 2 API (ARDUINO UNO POST-MEAL CHECK)
# ==========================================
@app.route("/api/station2", methods=["POST"])
def station2():
    rfid = request.args.get("rfid", "").strip().upper()
    remaining_grams = float(request.args.get("remaining", 0))

    conn = get_db()
    log = conn.execute("SELECT * FROM meal_logs WHERE rfid=? ORDER BY id DESC LIMIT 1", (rfid,)).fetchone()
    student = conn.execute("SELECT * FROM students WHERE rfid=?", (rfid,)).fetchone()

    served_grams = log["served_grams"] if (log and log["served_grams"] > 0) else (student["required_grams"] if student else 300)
    eaten_grams = max(0.0, served_grams - remaining_grams)
    percent_eaten = min(100, round((eaten_grams / served_grams) * 100))
    passed = percent_eaten >= 70  # 70% to 80%+ threshold

    status_text = "COMPLETED (PASS)" if passed else "INCOMPLETE (WARNING)"
    if log:
        conn.execute("UPDATE meal_logs SET remaining_grams=?, percent_eaten=?, status=? WHERE id=?",
                     (remaining_grams, percent_eaten, status_text, log["id"]))

    if not passed:
        s_name = student["name"] if student else rfid
        reason = f"Ate only {percent_eaten}% ({round(eaten_grams)}g of {round(served_grams)}g served). Insufficient food intake."
        conn.execute("INSERT INTO alerts (rfid, student_name, reason, timestamp) VALUES (?, ?, ?, ?)",
                     (rfid, s_name, reason, datetime.now().strftime("%Y-%m-%d %H:%M:%S")))

    conn.commit()
    conn.close()
    print(f"[STATION 2] {rfid} ate {percent_eaten}% -> {status_text}")
    return jsonify({
        "success": True,
        "allowDispose": passed,
        "percentEaten": percent_eaten,
        "message": "OPEN_BIN_AND_TAP" if passed else "WARNING_EAT_FIRST"
    })

if __name__ == "__main__":
    init_db()
    print("====================================================")
    print("Server running! Open: http://127.0.0.1:5000")
    print("Teacher Login -> ID: T01   | Password: 123")
    print("Officer Login -> ID: OFF01 | Password: 123")
    print("====================================================")
    app.run(host="0.0.0.0", port=5000, debug=True)