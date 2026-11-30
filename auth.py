from werkzeug.security import check_password_hash, generate_password_hash

from db import get_connection
from rate_limit import check_login_lock, clear_failed_logins, record_failed_login

# Dummy hash used to reduce timing differences when the email is not found
DUMMY_HASH = generate_password_hash("dummy-password-for-timing")


def login_technician(technician_email, password, ip_address):

    # 1. Validate inputs
    if not technician_email or not technician_email.strip():
        raise ValueError("Invalid email or password.")

    if not password:
        raise ValueError("Invalid email or password.")

    # 2. Normalize email
    technician_email = technician_email.strip().lower()

    # 3. Refuse while this email or IP address is locked out (SEC-06)
    check_login_lock(technician_email, ip_address)

    conn = get_connection()

    try:
        cur = conn.cursor()

        # 4. Look up technician
        cur.execute("""
            SELECT technician_email, password_hash
            FROM ds_02
            WHERE technician_email = %s
        """, (technician_email,))

        row = cur.fetchone()

        cur.close()

        # 5. Technician not found: run a dummy check, then fail
        if row is None:
            check_password_hash(DUMMY_HASH, password)
            _fail(technician_email, ip_address)

        # 6. Compare submitted password with stored hash
        stored_hash = row[1]

        if not check_password_hash(stored_hash, password):
            _fail(technician_email, ip_address)

        # 7. Successful login resets the failed-attempt count
        clear_failed_logins(technician_email)

        return {
            "technician_email": row[0]
        }

    finally:
        conn.close()


def _fail(technician_email, ip_address):
    # Count the failure, and report a lockout right away if it caused one
    record_failed_login(technician_email, ip_address)
    check_login_lock(technician_email, ip_address)

    raise ValueError("Invalid email or password.")
