from flask import Flask, render_template, jsonify, request, redirect, url_for
import sqlite3
import threading
import time

app = Flask(__name__)

# ============================================================
# GLOBAL STATE MACHINE
# Tracks where we are in the verification & voting pipeline
# ============================================================
state_lock = threading.Lock()

current_state = {
    "stage": "waiting",
    # Stages:
    # "waiting"        -> No ElectorScan yet
    # "card_matched"   -> Card UID found in DB, waiting for fingerprint
    # "card_mismatch"  -> Card UID NOT in DB (unregistered / fake)
    # "fp_waiting"     -> Card matched, ESP32 now scanning fingerprint
    # "fp_success"     -> Fingerprint matched, show voter identity & unlock EVM
    # "fp_warning"     -> Fingerprint did NOT match card owner
    # "vote_success"   -> EVM vote cast successfully
    "uid": None,
    "voter": None,     # Full voter dict from DB
    "last_voted_party": None,
    "message": ""
}

# ============================================================
# HARDWARE TRACKING
# Records when ESP32 last called any API — used for
# real hardware online/offline detection
# ============================================================
ESP32_TIMEOUT_SEC = 60   # seconds with no call = offline

hardware_track = {
    "last_call_ts": None,   # epoch timestamp of last ESP32 API hit
    "last_call_ip": None,   # IP address of last caller
    "last_route":   None,   # which route was called
}

def mark_esp32_active(route_name):
    """Call this inside any route that ESP32 hits."""
    hardware_track["last_call_ts"] = time.time()
    hardware_track["last_call_ip"] = request.headers.get('X-Forwarded-For', request.remote_addr)
    hardware_track["last_route"]   = route_name


# ============================================================
# DATABASE SETUP
# ============================================================
DB_PATH = 'voters.db'

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

# 8 Indian & Regional Political Parties List
INITIAL_PARTIES = [
    (1, "DMK", "Dravida Munnetra Kazhagam", "M. K. Stalin", "RISING_SUN"),
    (2, "AIADMK", "All India Anna DMK", "Edappadi K. Palaniswami", "TWO_LEAVES"),
    (3, "TVK", "Tamilaga Vettri Kazhagam", "Thalapathy Vijay", "TVK_WHISTLE"),
    (4, "BJP", "Bharatiya Janata Party", "K. Annamalai", "LOTUS"),
    (5, "INC", "Indian National Congress", "K. Selvaperunthagai", "HAND"),
    (6, "NTK", "Naam Tamilar Katchi", "Seeman", "GANNA_KISAN"),
    (7, "AAP", "Aam Aadmi Party", "Arvind Kejriwal", "BROOM"),
    (8, "NOTA", "None of the Above", "Reject All Candidates", "NOTA")
]

def init_db():
    conn = get_db()
    cursor = conn.cursor()

    # 1. Voters table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS voters (
            uid            TEXT PRIMARY KEY,
            name           TEXT NOT NULL,
            voter_id       TEXT NOT NULL,
            dob            TEXT NOT NULL,
            address        TEXT NOT NULL,
            fingerprint_id INTEGER DEFAULT -1,
            vote_status    INTEGER DEFAULT 0
        )
    ''')

    # 2. Parties table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS parties (
            party_id       INTEGER PRIMARY KEY,
            party_name     TEXT NOT NULL,
            full_name      TEXT NOT NULL,
            candidate_name TEXT NOT NULL,
            symbol_code    TEXT NOT NULL,
            vote_count     INTEGER DEFAULT 0
        )
    ''')

    # 3. Votes audit history table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS votes (
            vote_id        INTEGER PRIMARY KEY AUTOINCREMENT,
            voter_uid      TEXT NOT NULL,
            voter_name     TEXT NOT NULL,
            party_id       INTEGER NOT NULL,
            party_name     TEXT NOT NULL,
            cast_time      DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # Drop old 'users' table if exists
    cursor.execute("DROP TABLE IF EXISTS users")

    # Pre-seed default voters (vote_status=0 by default)
    default_voters = [
        ('21AB6761', 'Irfan',         'TN/27/0000001', '1998-05-14', '12, Gandhi Nagar, Chennai - 600001', 1, 0),
        ('21326861', 'Sathiyaseelan', 'TN/27/0000002', '1995-11-22', '45, Anna Salai, Coimbatore - 641001', 2, 0),
        ('4C6AC046', 'Hari',          'TN/27/0000003', '2000-03-08', '78, MGR Street, Madurai - 625001',   3, 0),
        ('FCC1BB46', 'Sarathy',       'TN/27/0000004', '1992-07-30', '23, Nehru Road, Trichy - 620001',    4, 0),
    ]
    for uid, name, vid, dob, addr, fp, vs in default_voters:
        cursor.execute('''
            INSERT OR IGNORE INTO voters (uid, name, voter_id, dob, address, fingerprint_id, vote_status)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        ''', (uid, name, vid, dob, addr, fp, vs))

    # Pre-seed 8 Indian & Regional political parties (including TVK)
    for pid, pname, fname, cname, scode in INITIAL_PARTIES:
        cursor.execute('''
            INSERT OR REPLACE INTO parties (party_id, party_name, full_name, candidate_name, symbol_code, vote_count)
            VALUES (?, ?, ?, ?, ?, COALESCE((SELECT vote_count FROM parties WHERE party_id = ?), 0))
        ''', (pid, pname, fname, cname, scode, pid))

    conn.commit()
    conn.close()
    print("[*] Database Initialized: Voters, 8 Parties (with TVK) & Votes audit tables ready.")

init_db()


# ============================================================
# HELPER FUNCTIONS
# ============================================================
def get_voter_by_uid(uid):
    if not uid:
        return None
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM voters WHERE uid = ?", (uid.strip().upper(),))
    row = cursor.fetchone()
    conn.close()
    if row:
        return dict(row)
    return None

def get_all_parties_data():
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM parties ORDER BY party_id ASC")
    rows = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return rows


# ============================================================
# UI PAGES
# ============================================================

@app.route('/')
def index():
    """Landing page with registration form."""
    return render_template('register.html')
@app.route('/verify')
def verify():
    """Verification station — live polling UI."""
    return render_template('verify.html')

@app.route('/vote')
def vote_page():
    """EVM Web page disabled — voting is hardware-only via ESP32 buttons."""
    return redirect(url_for('results_page'))

@app.route('/results')
def results_page():
    """Live Election Results & Voting History Dashboard."""
    return render_template('results.html')


# ============================================================
# REGISTRATION
# ============================================================

@app.route('/register', methods=['POST'])
def register():
    """
    Receives registration form data and inserts into voters table.
    """
    name       = request.form.get('name', '').strip()
    voter_id   = request.form.get('voter_id', '').strip()
    dob        = request.form.get('dob', '').strip()
    address    = request.form.get('address', '').strip()
    uid        = request.form.get('uid', '').strip().upper()
    fp_id      = request.form.get('fingerprint_id', '-1').strip()

    if not all([name, voter_id, dob, address, uid]):
        return jsonify({"success": False, "message": "All fields are required."}), 400

    try:
        fp_id_int = int(fp_id) if fp_id.lstrip('-').isdigit() else -1
    except Exception:
        fp_id_int = -1

    try:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute('''
            INSERT INTO voters (uid, name, voter_id, dob, address, fingerprint_id, vote_status)
            VALUES (?, ?, ?, ?, ?, ?, 0)
        ''', (uid, name, voter_id, dob, address, fp_id_int))
        conn.commit()
        conn.close()
        return jsonify({"success": True, "message": f"Voter '{name}' registered successfully!"})
    except sqlite3.IntegrityError:
        return jsonify({"success": False, "message": f"UID '{uid}' is already registered."}), 409
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500


# ============================================================
# ESP32 API — STEP 1: RFID CARD VERIFICATION
# ============================================================

@app.route('/api/verify_card')
@app.route('/api/card_scanned')
def verify_card():
    """
    Called by ESP32 immediately after RFID card is scanned.
    Checks if UID exists in database.
    Updates global state to 'card_matched' so UI immediately shows Card Verified.
    """
    mark_esp32_active('verify_card')
    uid = request.args.get('uid', '').strip().upper()
    if not uid:
        return jsonify({"status": "error", "message": "No UID provided"}), 400

    voter = get_voter_by_uid(uid)

    with state_lock:
        current_state['uid'] = uid

        if voter:
            current_state['stage'] = "card_matched"
            current_state['voter'] = voter
            current_state['message'] = f"Card verified for {voter['name']}. Please place fingerprint."
            print(f"[CARD OK] UID {uid} matched -> {voter['name']}")
            return jsonify({
                "status": "match",
                "name": voter['name'],
                "voter_id": voter['voter_id'],
                "has_voted": voter['vote_status']
            })
        else:
            current_state['stage'] = "card_mismatch"
            current_state['voter'] = None
            current_state['message'] = f"UID {uid} not found in database."
            print(f"[CARD XX] UID {uid} not registered.")
            return jsonify({"status": "mismatch", "reason": "unregistered", "uid": uid})


# ============================================================
# ESP32 API — STEP 2: FINGERPRINT BIOMETRIC VERIFICATION
# ============================================================

@app.route('/api/verify_fingerprint')
@app.route('/api/fingerprint_scanned')
def verify_fingerprint():
    """
    Called by ESP32 after fingerprint sensor reads biometric data.
    Checks if fp_id matches the card owner's registered fingerprint.
    Updates global state to 'fp_success' or 'fp_warning'.
    """
    mark_esp32_active('verify_fingerprint')
    uid   = request.args.get('uid', '').strip().upper()
    fp_id = request.args.get('fp_id', request.args.get('fingerprint_id', '-1')).strip()

    if not uid:
        with state_lock:
            uid = current_state.get('uid', '')

    if not uid:
        return jsonify({"status": "error", "message": "No UID provided"}), 400

    try:
        fp_id_int = int(fp_id)
    except ValueError:
        fp_id_int = -1

    voter = get_voter_by_uid(uid)

    with state_lock:
        if not voter:
            current_state['stage'] = "card_mismatch"
            current_state['message'] = f"UID {uid} not found."
            return jsonify({"status": "warning", "reason": "voter_not_found"})

        current_state['voter'] = voter

        if voter['fingerprint_id'] == fp_id_int:
            # Biometric fingerprint matches
            vote_status_str = "already_voted" if voter['vote_status'] == 1 else "new_vote"
            current_state['stage'] = "fp_success"
            current_state['message'] = f"Identity verified for {voter['name']}."
            print(f"[FP OK] UID {uid} fingerprint matched -> {vote_status_str}")
            return jsonify({
                "status": "success",
                "vote_status": vote_status_str,
                "name": voter['name'],
                "eligible": voter['vote_status'] == 0
            })
        else:
            # Biometric fingerprint mismatch
            current_state['stage'] = "fp_warning"
            current_state['message'] = f"Fingerprint mismatch for {voter['name']}."
            print(f"[FP XX] UID {uid} fingerprint mismatch. Got {fp_id_int}, expected {voter['fingerprint_id']}")
            return jsonify({
                "status": "mismatch",
                "registered_name": voter['name'],
                "reason": "fingerprint_mismatch"
            })


# ============================================================
# EVM VOTING API (HARDWARE BUTTON & SOFTWARE SIMULATION)
# ============================================================

@app.route('/api/vote_candidate', methods=['GET', 'POST'])
@app.route('/api/evm_button', methods=['GET', 'POST'])
@app.route('/api/cast_vote', methods=['GET', 'POST'])
def vote_candidate():
    """
    Called when a voter casts their vote:
    - Via ESP32 physical push button: GET /api/vote_candidate?uid=XXX&party_id=Y
    - Via Web EVM Machine interface: POST /api/vote_candidate with {uid, party_id}
    """
    mark_esp32_active('vote_candidate')

    # Get UID from query args or form
    uid = request.args.get('uid', request.form.get('uid', '')).strip().upper()
    if not uid:
        with state_lock:
            uid = current_state.get('uid')

    # Get Party ID / Button number (1 to 7)
    party_id_raw = request.args.get('party_id', request.args.get('btn', request.form.get('party_id', '1'))).strip()

    try:
        party_id = int(party_id_raw)
    except ValueError:
        party_id = 7  # Default to NOTA if invalid

    if not uid:
        return jsonify({"success": False, "status": "error", "message": "No voter UID provided."}), 400

    voter = get_voter_by_uid(uid)
    if not voter:
        return jsonify({"success": False, "status": "error", "message": f"Voter UID '{uid}' not found in database."}), 404

    # Check if voter has already voted
    if voter['vote_status'] == 1:
        print(f"[VOTE REJECTED] UID {uid} ({voter['name']}) has ALREADY voted!")
        return jsonify({
            "success": False,
            "status": "already_voted",
            "message": f"Fraud Alert: Voter '{voter['name']}' has already cast their vote!",
            "name": voter['name']
        }), 403

    # Find the party
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM parties WHERE party_id = ?", (party_id,))
    party_row = cursor.fetchone()

    if not party_row:
        conn.close()
        return jsonify({"success": False, "status": "error", "message": f"Invalid Party ID {party_id}."}), 400

    party = dict(party_row)

    # 1. Update voter's vote_status to 1 (Mark as voted)
    cursor.execute("UPDATE voters SET vote_status = 1 WHERE uid = ?", (uid,))

    # 2. Increment party's vote_count
    cursor.execute("UPDATE parties SET vote_count = vote_count + 1 WHERE party_id = ?", (party_id,))

    # 3. Record in votes audit table (for total counts & timestamps)
    cursor.execute('''
        INSERT INTO votes (voter_uid, voter_name, party_id, party_name)
        VALUES (?, ?, ?, ?)
    ''', (uid, voter['name'], party_id, party['party_name']))

    conn.commit()
    conn.close()

    # Update Global State — Secret Ballot (Do not expose party choice)
    with state_lock:
        current_state['stage'] = "vote_success"
        current_state['message'] = f"Ballot cast successfully by {voter['name']}."
        if current_state.get('voter'):
            current_state['voter']['vote_status'] = 1

    print(f"\n[EVM BALLOT RECORDED]")
    print(f"    -> Voter: {voter['name']} (UID: {uid})")
    print(f"    -> Status: Vote recorded securely (Secret Ballot).\n")

    return jsonify({
        "success": True,
        "status": "vote_recorded",
        "message": "Ballot cast successfully!",
        "voter_name": voter['name'],
        "uid": uid
    })


# ============================================================
# RESULTS & PARTIES API
# ============================================================

@app.route('/api/parties')
def list_parties():
    """Returns list of all parties with current vote counts."""
    parties = get_all_parties_data()
    return jsonify(parties)

@app.route('/api/results')
def election_results():
    """
    Returns full election results:
    - Total voters, total voted, turnout percentage
    - Breakdown by party with vote count and percentage
    - Current leading party
    - Confidential voting audit log (Secret Ballot — no voter-party pairing)
    """
    conn = get_db()
    cursor = conn.cursor()

    # Total voters & voted
    cursor.execute("SELECT COUNT(*), SUM(vote_status) FROM voters")
    voter_stats = cursor.fetchone()
    total_registered = voter_stats[0] or 0
    total_voted = voter_stats[1] or 0

    turnout_pct = round((total_voted / total_registered * 100), 1) if total_registered > 0 else 0

    # Party breakdown
    cursor.execute("SELECT * FROM parties ORDER BY vote_count DESC, party_id ASC")
    parties_raw = [dict(r) for r in cursor.fetchall()]

    parties = []
    leader = None
    max_votes = -1

    for p in parties_raw:
        vc = p['vote_count']
        pct = round((vc / total_voted * 100), 1) if total_voted > 0 else 0
        p['percentage'] = pct
        parties.append(p)
        if vc > max_votes and vc > 0:
            max_votes = vc
            leader = p

    # Confidential vote audit history (Ballot Sequence & Timestamp only — Secret Ballot)
    cursor.execute("SELECT vote_id, cast_time FROM votes ORDER BY vote_id DESC LIMIT 15")
    rows = cursor.fetchall()
    history = [
        {
            "ballot_id": f"BALLOT #{r['vote_id']:04d}",
            "status": "VERIFIED & SEALED",
            "cast_time": r['cast_time']
        }
        for r in rows
    ]

    conn.close()

    return jsonify({
        "total_registered": total_registered,
        "total_voted": total_voted,
        "pending_votes": total_registered - total_voted,
        "turnout_percentage": turnout_pct,
        "leader": leader['party_name'] if leader else "No Votes Yet",
        "leader_candidate": leader['candidate_name'] if leader else "—",
        "parties": parties,
        "history": history
    })

@app.route('/api/reset_election', methods=['POST'])
def reset_election():
    """Resets all party vote counts and voter statuses back to 0 for a clean test."""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("UPDATE parties SET vote_count = 0")
    cursor.execute("UPDATE voters SET vote_status = 0")
    cursor.execute("DELETE FROM votes")
    conn.commit()
    conn.close()

    with state_lock:
        current_state['stage'] = "waiting"
        current_state['uid'] = None
        current_state['voter'] = None
        current_state['last_voted_party'] = None
        current_state['message'] = "Election reset complete."

    print("[*] Election data reset successfully: All party vote counts = 0, all voters set to not voted.")
    return jsonify({"success": True, "message": "Election reset complete."})


# ============================================================
# UI POLLING API
# ============================================================

@app.route('/api/get_state')
def get_state():
    """UI polls this every 1 second to get current stage & details."""
    with state_lock:
        snap = current_state.copy()
        voter = snap.get('voter')

    response = {
        "stage": snap['stage'],
        "uid": snap.get('uid'),
        "last_voted_party": snap.get('last_voted_party'),
        "message": snap.get('message', '')
    }

    if voter:
        response['voter'] = {
            "name":           voter.get('name'),
            "voter_id":       voter.get('voter_id'),
            "dob":            voter.get('dob'),
            "address":        voter.get('address'),
            "fingerprint_id": voter.get('fingerprint_id'),
            "vote_status":    voter.get('vote_status')
        }

    return jsonify(response)


# ============================================================
# HARDWARE STATUS API
# ============================================================

@app.route('/api/hardware_status')
def hardware_status():
    """UI polls this to show real hardware connection status."""
    now  = time.time()
    last = hardware_track["last_call_ts"]

    esp32_online = (last is not None) and ((now - last) < ESP32_TIMEOUT_SEC)

    with state_lock:
        stage = current_state["stage"]

    rfid_ready      = esp32_online
    fp_active       = esp32_online and stage in ("card_matched", "fp_waiting", "fp_success")
    led_on          = esp32_online and stage in ("fp_success", "vote_success")
    servo_unlocked  = esp32_online and stage in ("fp_success", "vote_success")

    seconds_ago = round(now - last) if last else None

    return jsonify({
        "esp32_online":   esp32_online,
        "test_mode":      not esp32_online,
        "rfid_ready":     rfid_ready,
        "fp_active":      fp_active,
        "led_on":         led_on,
        "servo_unlocked": servo_unlocked,
        "last_ip":        hardware_track["last_call_ip"],
        "last_route":     hardware_track["last_route"],
        "seconds_ago":    seconds_ago,
        "stage":          stage
    })

@app.route('/api/esp32/ping')
def esp32_ping():
    """ESP32 heartbeat ping."""
    mark_esp32_active('heartbeat_ping')
    return jsonify({"status": "ok", "server_time": int(time.time()), "mode": "hardware_active"})


# ============================================================
# RESET STATE API
# ============================================================

@app.route('/api/reset', methods=['POST'])
def reset():
    """Clears state machine for next voter."""
    with state_lock:
        current_state['stage']            = "waiting"
        current_state['uid']              = None
        current_state['voter']            = None
        current_state['last_voted_party'] = None
        current_state['message']          = ""
    print("[*] State reset — ready for next voter.")
    return jsonify({"status": "cleared"})


# ============================================================
# UNIVERSAL / LEGACY HARDWARE ENDPOINT
# ============================================================

@app.route('/api/receive')
def receive_legacy():
    """
    Universal endpoint.
    - If only uid is provided (or fp_id == -1): treats as card scan (stage: card_matched).
    - If both uid & fingerprint_id are provided: verifies both (stage: fp_success / fp_warning).
    """
    mark_esp32_active('receive')
    incoming_uid = request.args.get('uid', '').strip().upper()
    incoming_fp  = request.args.get('fingerprint_id', request.args.get('fp_id', '-1')).strip()

    if not incoming_uid:
        return jsonify({"error": "No UID provided"}), 400

    try:
        fp_id_int = int(incoming_fp)
    except ValueError:
        fp_id_int = -1

    voter = get_voter_by_uid(incoming_uid)

    with state_lock:
        current_state['uid'] = incoming_uid

        if not voter:
            current_state['stage']   = "card_mismatch"
            current_state['voter']   = None
            current_state['message'] = f"UID {incoming_uid} not registered."
            return jsonify({"status": "unregistered", "uid": incoming_uid})

        current_state['voter'] = voter

        # Case 1: Only Card was scanned
        if fp_id_int < 0:
            current_state['stage']   = "card_matched"
            current_state['message'] = f"Card verified for {voter['name']}. Place fingerprint."
            return jsonify({
                "status": "match",
                "name": voter['name'],
                "voter_id": voter['voter_id'],
                "vote_status": "already_voted" if voter['vote_status'] == 1 else "new_vote"
            })

        # Case 2: Fingerprint was provided
        if voter['fingerprint_id'] == fp_id_int:
            vote_str = "already_voted" if voter['vote_status'] == 1 else "new_vote"
            current_state['stage']   = "fp_success"
            current_state['message'] = f"Identity verified for {voter['name']}."
            return jsonify({
                "status": "success",
                "name": voter['name'],
                "vote_status": vote_str
            })
        else:
            current_state['stage']   = "fp_warning"
            current_state['message'] = f"Fingerprint mismatch for {voter['name']}."
            return jsonify({
                "status": "mismatch",
                "registered_name": voter['name'],
                "scanned_fp": fp_id_int,
                "expected_fp": voter['fingerprint_id']
            })


# ============================================================
# LIST ALL VOTERS (DEBUG)
# ============================================================

@app.route('/api/voters')
def list_voters():
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT uid, name, voter_id, dob, fingerprint_id, vote_status FROM voters")
    rows = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return jsonify(rows)


if __name__ == '__main__':
    print("\n[*] Starting Smart Voter Verification & EVM Server...")
    print("[*] Registration Portal : http://127.0.0.1:5000/")
    print("[*] Verify Station      : http://127.0.0.1:5000/verify")
    print("[*] EVM Voting Machine  : http://127.0.0.1:5000/vote")
    print("[*] Election Results    : http://127.0.0.1:5000/results")
    print("[*] 7 Parties API       : http://127.0.0.1:5000/api/parties")
    app.run(host='0.0.0.0', port=5000, debug=True, use_reloader=False)