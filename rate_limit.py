"""Rate limits for ticket submissions (SEC-03) and technician logins (SEC-06).

Every ticket submitted and every failed login is saved in DS-05 with its email
and IP address, so the limits still hold after a restart.
"""
import math

from psycopg2 import sql

from db import get_connection

# SEC-03, per employee email: one ticket per minute. Once an email submits
# 5 tickets within an hour, it can submit one per hour for the next 24 hours.
TICKET_GAP_SECONDS = 60
BUSY_TICKET_COUNT = 5
BUSY_WINDOW_SECONDS = 3600
BUSY_TICKET_GAP_SECONDS = 3600
BUSY_LASTS_SECONDS = 86400

# SEC-03, per IP address. Higher than the email limit because a whole office
# can share one IP address.
IP_TICKET_LIMIT = 30
IP_TICKET_WINDOW_SECONDS = 600

# SEC-06: 5 failed logins for one email within 15 minutes lock that email for
# 15 minutes. One IP address is locked after 20 failures across all emails.
LOGIN_FAILURE_LIMIT = 5
IP_LOGIN_FAILURE_LIMIT = 20
LOGIN_WINDOW_SECONDS = 900
LOGIN_LOCK_SECONDS = 900

# No limit looks back further than this, so older rows are deleted
KEEP_EVENTS_SECONDS = 2 * 86400


class RateLimitError(ValueError):
    """Raised when a request is over a limit. The message is safe to show."""


def _normalize_email(email):
    return (email or "").strip().lower()


def _normalize_ip(ip_address):
    return ip_address or "unknown"


def _wait_text(seconds):
    seconds = max(1, math.ceil(seconds))

    if seconds < 60:
        return f"{seconds} second" + ("" if seconds == 1 else "s")

    minutes = math.ceil(seconds / 60)
    return f"{minutes} minute" + ("" if minutes == 1 else "s")


def _fetch_one(query, params):
    conn = get_connection()

    try:
        cur = conn.cursor()
        cur.execute(query, params)
        row = cur.fetchone()
        cur.close()
        return row

    finally:
        conn.close()


def _execute(query, params):
    conn = get_connection()

    try:
        cur = conn.cursor()
        cur.execute(query, params)
        conn.commit()
        cur.close()

    finally:
        conn.close()


def _record(event_type, email, ip_address):
    _execute("""
        INSERT INTO ds_05_rate_limits (event_type, email, ip_address)
        VALUES (%s, %s, %s);

        DELETE FROM ds_05_rate_limits
        WHERE created_at < LOCALTIMESTAMP - make_interval(secs => %s);
    """, (
        event_type,
        _normalize_email(email),
        _normalize_ip(ip_address),
        KEEP_EVENTS_SECONDS
    ))


# ---------- Ticket submissions (SEC-03) ----------

def check_ticket_limit(employee_email, ip_address):
    """Raise RateLimitError if this email or IP address can't submit yet."""

    # Busy: in the last 24 hours, some ticket from this email was at least the
    # 5th within one hour. Also returns the seconds since its newest ticket.
    busy, since_last = _fetch_one("""
        SELECT
            EXISTS (
                SELECT 1
                FROM ds_05_rate_limits a
                WHERE a.event_type = 'ticket'
                  AND a.email = %(email)s
                  AND a.created_at > LOCALTIMESTAMP - make_interval(secs => %(lasts)s)
                  AND (
                      SELECT count(*)
                      FROM ds_05_rate_limits b
                      WHERE b.event_type = 'ticket'
                        AND b.email = a.email
                        AND b.created_at > a.created_at - make_interval(secs => %(window)s)
                        AND b.created_at <= a.created_at
                  ) >= %(count)s
            ),
            EXTRACT(EPOCH FROM LOCALTIMESTAMP - (
                SELECT max(created_at)
                FROM ds_05_rate_limits
                WHERE event_type = 'ticket' AND email = %(email)s
            ))
    """, {
        "email": _normalize_email(employee_email),
        "lasts": BUSY_LASTS_SECONDS,
        "window": BUSY_WINDOW_SECONDS,
        "count": BUSY_TICKET_COUNT,
    })

    if since_last is not None:
        if busy and since_last < BUSY_TICKET_GAP_SECONDS:
            raise RateLimitError(
                f"You submitted {BUSY_TICKET_COUNT} tickets within an hour, so you can "
                "submit one ticket per hour for the next 24 hours. "
                f"Try again in {_wait_text(BUSY_TICKET_GAP_SECONDS - float(since_last))}."
            )

        if since_last < TICKET_GAP_SECONDS:
            raise RateLimitError(
                "You can submit one ticket per minute. "
                f"Try again in {_wait_text(TICKET_GAP_SECONDS - float(since_last))}."
            )

    # Tickets from this IP address in the window, and seconds until the oldest expires
    count, until_free = _fetch_one("""
        SELECT count(*),
               EXTRACT(EPOCH FROM min(created_at)
                   + make_interval(secs => %s) - LOCALTIMESTAMP)
        FROM ds_05_rate_limits
        WHERE event_type = 'ticket'
          AND ip_address = %s
          AND created_at > LOCALTIMESTAMP - make_interval(secs => %s)
    """, (IP_TICKET_WINDOW_SECONDS, _normalize_ip(ip_address), IP_TICKET_WINDOW_SECONDS))

    if count >= IP_TICKET_LIMIT:
        raise RateLimitError(
            "Too many tickets have been submitted from this network. "
            f"Try again in {_wait_text(float(until_free))}."
        )


def record_ticket(employee_email, ip_address):
    _record("ticket", employee_email, ip_address)


# ---------- Technician logins (SEC-06) ----------

# Locked when the newest failure is less than 15 minutes old and it was at
# least the limit-th failure within 15 minutes. Returns the seconds left.
_LOCK_QUERY = """
    WITH newest AS (
        SELECT max(created_at) AS at
        FROM ds_05_rate_limits
        WHERE event_type = 'failed_login' AND {column} = %(key)s
    )
    SELECT EXTRACT(EPOCH FROM newest.at
               + make_interval(secs => %(lock)s) - LOCALTIMESTAMP)
    FROM newest
    WHERE newest.at > LOCALTIMESTAMP - make_interval(secs => %(lock)s)
      AND (
          SELECT count(*)
          FROM ds_05_rate_limits
          WHERE event_type = 'failed_login'
            AND {column} = %(key)s
            AND created_at > newest.at - make_interval(secs => %(window)s)
      ) >= %(limit)s
"""


def check_login_lock(technician_email, ip_address):
    """Raise RateLimitError while this email or IP address is locked out."""

    for column, key, limit in (
        ("email", _normalize_email(technician_email), LOGIN_FAILURE_LIMIT),
        ("ip_address", _normalize_ip(ip_address), IP_LOGIN_FAILURE_LIMIT),
    ):
        query = sql.SQL(_LOCK_QUERY).format(column=sql.Identifier(column))

        row = _fetch_one(query, {
            "key": key,
            "lock": LOGIN_LOCK_SECONDS,
            "window": LOGIN_WINDOW_SECONDS,
            "limit": limit,
        })

        if row:
            raise RateLimitError(
                "Too many failed log-in attempts. "
                f"Try again in {_wait_text(float(row[0]))}."
            )


def record_failed_login(technician_email, ip_address):
    _record("failed_login", technician_email, ip_address)


def clear_failed_logins(technician_email):
    """A successful login resets the failed-attempt count for that email."""
    _execute("""
        DELETE FROM ds_05_rate_limits
        WHERE event_type = 'failed_login' AND email = %s
    """, (_normalize_email(technician_email),))
