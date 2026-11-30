import os
import logging

import psycopg2
from dotenv import load_dotenv
from flask import Flask, render_template, request, redirect, url_for, session, flash
from flask_wtf.csrf import CSRFProtect

from tickets import (
    create_ticket,
    lookup_status,
    get_all_tickets,
    get_ticket_by_id,
    update_ticket,
    get_hardware_report,
    get_equipment_types,
    get_resolved_tickets,
)
from auth import login_technician
from rate_limit import RateLimitError, check_ticket_limit, record_ticket


load_dotenv()

app = Flask(__name__)

# Load secret key for session signing and CSRF protection
secret_key = os.getenv("SECRET_KEY")

if not secret_key:
    raise RuntimeError("SECRET_KEY must be configured in .env")

app.config["SECRET_KEY"] = secret_key
# SEC-04: technicians are logged out after 15 minutes without a request
# (Flask renews the session cookie on every request)
app.config["PERMANENT_SESSION_LIFETIME"] = 900

# Enable global CSRF protection across all POST forms
CSRFProtect(app)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


# Home page: employees land on the ticket form
@app.route("/", methods=["GET"])
def home():
    return redirect(url_for("submit_ticket"))


# Employee ticket submission route (FR-01, FR-02)
@app.route("/submit-ticket", methods=["GET", "POST"])
def submit_ticket():
    form_data = {
        "employee_email": "",
        "priority": "",
        "equipment": "",
        "description": ""
    }

    if request.method == "POST":
        form_data = {
            "employee_email": request.form.get("employee_email", "").strip(),
            "priority": request.form.get("priority", "").strip(),
            "equipment": request.form.get("equipment", "").strip(),
            "description": request.form.get("description", "").strip()
        }

        try:
            # SEC-03: a RateLimitError is shown like any other form error
            check_ticket_limit(form_data["employee_email"], request.remote_addr)

            ticket_id = create_ticket(
                employee_email=form_data["employee_email"],
                priority=form_data["priority"],
                equipment=form_data["equipment"],
                description=form_data["description"]
            )

            record_ticket(form_data["employee_email"], request.remote_addr)

            session["ticket_id"] = ticket_id

            return redirect(url_for("ticket_confirmation"))

        except ValueError as error:
            flash(str(error), "error")

        except (psycopg2.Error, RuntimeError):
            logger.exception("Ticket submission failed")
            flash(
                "Something went wrong. Please try again later.",
                "error"
            )

    return render_template(
        "submit_ticket.html",
        form_data=form_data
    )


# Ticket submission confirmation screen
@app.route("/ticket-confirmation", methods=["GET"])
def ticket_confirmation():
    ticket_id = session.pop("ticket_id", None)

    if not ticket_id:
        return redirect(url_for("submit_ticket"))

    return render_template(
        "ticket_confirmation.html",
        ticket_id=ticket_id
    )


# Employee ticket status lookup form (FR-03)
@app.route("/lookup-status", methods=["GET", "POST"])
def lookup_ticket_status():
    form_data = {
        "employee_email": "",
        "ticket_id": ""
    }

    if request.method == "POST":
        form_data = {
            "employee_email": request.form.get("employee_email", "").strip(),
            "ticket_id": request.form.get("ticket_id", "").strip()
        }

        session["lookup_email"] = form_data["employee_email"]
        session["lookup_ticket_id"] = form_data["ticket_id"]

        return redirect(url_for("status_result"))

    return render_template(
        "lookup_status.html",
        form_data=form_data
    )


# Employee ticket status lookup result screen
@app.route("/status-result", methods=["GET"])
def status_result():
    employee_email = session.pop("lookup_email", None)
    ticket_id = session.pop("lookup_ticket_id", None)

    if not employee_email or not ticket_id:
        return redirect(url_for("lookup_ticket_status"))

    try:
        result = lookup_status(employee_email, ticket_id)

    except ValueError as error:
        flash(str(error), "error")
        return redirect(url_for("lookup_ticket_status"))

    except psycopg2.Error:
        logger.exception("Ticket status lookup failed")
        flash("Something went wrong. Please try again later.", "error")
        return redirect(url_for("lookup_ticket_status"))

    return render_template(
        "status_result.html",
        ticket_id=result["ticket_id"],
        status=result["status"]
    )


# Technician authentication route (FR-04)
@app.route("/technician-login", methods=["GET", "POST"])
def technician_login():
    form_data = {"technician_email": ""}

    if request.method == "POST":
        form_data["technician_email"] = request.form.get(
            "technician_email", ""
        ).strip()

        password = request.form.get("password", "")

        try:
            technician = login_technician(
                technician_email=form_data["technician_email"],
                password=password,
                ip_address=request.remote_addr
            )

            # Reset session before storing authenticated technician email
            session.clear()
            session.permanent = True

            session["technician_email"] = technician["technician_email"]

            return redirect(url_for("dashboard"))

        # SEC-06: locked out after too many failed attempts
        except RateLimitError as error:
            flash(str(error), "error")

        except ValueError:
            flash("Invalid email or password.", "error")

        except psycopg2.Error:
            logger.exception("Technician login failed")
            flash(
                "Something went wrong. Please try again later.",
                "error"
            )

    return render_template(
        "technician_login.html",
        form_data=form_data
    )


# Technician ticket queue dashboard with status and priority filtering (FR-05)
@app.route("/dashboard", methods=["GET"])
def dashboard():
    technician_email = session.get("technician_email")

    # Require authenticated technician session
    if not technician_email:
        return redirect(url_for("technician_login"))

    # Default view: active tickets (Open and Assigned), High priority first (ALG-03)
    status_filter = request.args.get("status", "active").strip()
    priority_filter = request.args.get("priority", "").strip()
    sort = request.args.get("sort", "priority").strip()

    try:
        tickets = get_all_tickets(
            status_filter=status_filter,
            priority_filter=priority_filter,
            sort=sort
        )
        equipment_types = get_equipment_types()
    except psycopg2.Error:
        logger.exception("Failed to load dashboard tickets")
        flash("Unable to load tickets right now.", "error")
        tickets = []
        equipment_types = []

    return render_template(
        "dashboard.html",
        technician_email=technician_email,
        tickets=tickets,
        status_filter=status_filter,
        priority_filter=priority_filter,
        sort=sort,
        equipment_types=equipment_types
    )


# Individual ticket detail view and status/internal note update route (FR-06, FR-11)
@app.route("/ticket/<ticket_id>", methods=["GET", "POST"])
def ticket_detail(ticket_id):
    technician_email = session.get("technician_email")

    # Require authenticated technician session
    if not technician_email:
        return redirect(url_for("technician_login"))

    # Handle technician status and internal note updates
    if request.method == "POST":
        new_status = request.form.get("status", "").strip()
        internal_note = request.form.get("internal_note", "")

        try:
            update_ticket(ticket_id, new_status, internal_note)
            flash("Ticket updated successfully.", "success")
            return redirect(url_for("ticket_detail", ticket_id=ticket_id))

        except ValueError as error:
            flash(str(error), "error")

        except psycopg2.Error:
            logger.exception("Failed to update ticket")
            flash("Something went wrong while updating the ticket.", "error")

    # Fetch current ticket details for display
    try:
        ticket = get_ticket_by_id(ticket_id)
    except psycopg2.Error:
        logger.exception("Failed to load ticket details")
        flash("Unable to load ticket details.", "error")
        return redirect(url_for("dashboard"))

    if not ticket:
        flash("Ticket not found.", "error")
        return redirect(url_for("dashboard"))

    return render_template(
        "ticket_detail.html",
        technician_email=technician_email,
        ticket=ticket
    )


# Hardware equipment summary report route (FR-07 to FR-09)
@app.route("/hardware-report", methods=["GET"])
def hardware_report():
    technician_email = session.get("technician_email")

    # Require authenticated technician session
    if not technician_email:
        return redirect(url_for("technician_login"))

    # Report type: one equipment type, or every type when left blank (ALG-07)
    equipment = request.args.get("equipment", "").strip()
    resolved_tickets = []

    try:
        equipment_types = get_equipment_types()
        report_rows = get_hardware_report(equipment or None)

        if equipment:
            resolved_tickets = get_resolved_tickets(equipment)

    except psycopg2.Error:
        logger.exception("Failed to generate hardware report")
        flash("Unable to generate hardware report.", "error")
        equipment_types = []
        report_rows = []

    return render_template(
        "hardware_report.html",
        technician_email=technician_email,
        report_rows=report_rows,
        equipment=equipment,
        equipment_types=equipment_types,
        resolved_tickets=resolved_tickets
    )


# Technician logout route
@app.route("/logout", methods=["POST"])
def logout():
    session.clear()

    return redirect(url_for("technician_login"))


if __name__ == "__main__":
    app.run(
        host="127.0.0.1",
        port=5000,
        debug=os.getenv("APP_ENV") == "development"
    )
