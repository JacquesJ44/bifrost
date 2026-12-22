from flask import Flask, jsonify, request
from flask_cors import CORS
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_mail import Mail, Message

from sqlalchemy import text
from datetime import datetime, timezone
from email_validator import validate_email, EmailNotValidError
import logging
import dns.resolver
from dotenv import load_dotenv
import os
import redis

from db import HeimdallSession

load_dotenv()

app = Flask(__name__)

# Apply CORS — use CORS_ORIGIN env var in production (e.g. https://yourdomain.com)
cors_origin = os.getenv('CORS_ORIGIN', '*')
CORS(app, supports_credentials=True, resources={r"/api/*": {"origins": cors_origin}}, allow_headers=["Content-Type", "Authorization"])

redis_uri = os.getenv('REDIS_URI')


# Create a Redis client
redis_client = redis.Redis.from_url(redis_uri)

limiter = Limiter(
    key_func=get_remote_address,
    storage_uri=redis_uri,
    in_memory_fallback_enabled=True,
)
limiter.init_app(app)



app.config['SECRET_KEY'] = os.getenv('SECRET_KEY')
app.config['MAIL_SERVER'] = os.getenv('MAIL_SERVER')
app.config['MAIL_PORT'] = int(os.getenv('MAIL_PORT'))
app.config['MAIL_USE_TLS'] = os.getenv('MAIL_USE_TLS') == 'True'
# app.config['MAIL_USE_SSL'] = False
app.config['MAIL_USERNAME'] = os.getenv('MAIL_USERNAME')
app.config['MAIL_PASSWORD'] = os.getenv('MAIL_PASSWORD')
# app.config['MAIL_DEFAULT_SENDER'] = os.getenv('MAIL_DEFAULT_SENDER')
app.config['MAIL_SUPPRESS_SEND'] = False # Set to True to disable email sending (for testing)

mail = Mail(app)

# Configure logging to a file
logging.basicConfig(
    filename='blocked_attempts.log',
    level=logging.INFO,
    format='%(asctime)s %(levelname)s: %(message)s'
)
def fetch_sites():
    session = HeimdallSession()
    try:
        result = session.execute(text("SELECT id, name FROM sites WHERE id != :excluded_id ORDER BY name"),
            {"excluded_id": 9})
        return [{"id": row[0], "name": row[1]} for row in result]  # convert to list of dictionaries
    finally:
        session.close()

def fetch_units_by_site_id(site_id):
    session = HeimdallSession()
    try:
        # Adjust table/column names to match your schema
        query = """
            SELECT s.unit_number
            FROM services s
            WHERE s.site_id = :site_id
              AND (s.status = 'Inactive' OR s.status = 'Cancelling')
            ORDER BY s.unit_number
        """
        # Convert site_id to int for safety
        site_id_int = int(site_id)
        result = session.execute(text(query), {"site_id": site_id_int})
        units = [row[0] for row in result.fetchall()]
        return units
    finally:
        session.close()

def validate_email_domain(email: str) -> tuple[bool, str | None]:
    """
    Returns (is_valid, normalized_email_or_error_message)
    """

    try:
        # Syntax + normalization
        v = validate_email(email, check_deliverability=False)
        normalized_email = v.email
    except EmailNotValidError as e:
        return False, str(e)

    domain = normalized_email.split("@")[1]

    try:
        # Check MX records
        dns.resolver.resolve(domain, "MX")
    except Exception:
        return False, "Email domain cannot receive mail"

    # If valid, return normalized email
    return True, normalized_email


def evaluate_bot_risk(data: dict, user_agent: str) -> tuple[bool, str]:
    """
    Combine multiple weak bot signals into one decision so we avoid
    false positives from browser autocomplete filling hidden fields.
    """
    website = str(data.get("website") or "").strip()
    form_loaded_at = data.get("form_loaded_at")
    user_agent_lc = (user_agent or "").lower()

    score = 0
    reasons = []
    delta = None

    if website:
        score += 1
        reasons.append("honeypot field filled")

    if form_loaded_at:
        try:
            load_time = datetime.fromisoformat(form_loaded_at)

            # Ensure parsed value is timezone-aware before subtraction.
            if load_time.tzinfo is None:
                load_time = load_time.replace(tzinfo=timezone.utc)

            delta = (datetime.now(timezone.utc) - load_time).total_seconds()
            if delta < 2:
                score += 2
                reasons.append(f"extremely fast submit ({delta:.2f}s)")
            elif delta < 10:
                score += 1
                reasons.append(f"fast submit ({delta:.2f}s)")
        except Exception:
            # Ignore parse errors and continue with other signals.
            pass

    # Non-browser clients are not always malicious, so keep this signal weak.
    if not user_agent_lc or any(marker in user_agent_lc for marker in ("python-requests", "curl", "wget", "httpclient")):
        score += 1
        reasons.append("non-browser user-agent")

    if score >= 2:
        return True, ", ".join(reasons)

    if website:
        logging.info(
            "Soft-allowed suspicious signup: honeypot field was populated but overall bot risk was low. "
            "IP=%s, reasons=%s, value=%s",
            request.remote_addr,
            ", ".join(reasons) if reasons else "none",
            website
        )

    return False, ""

def send_emails(payload):
    """
    Sends a new sign-up notification to support staff.
    """
    support_email = os.getenv('SUPPORT_EMAIL')  # comes from your company, e.g.
    
    subject = f"New Fibre Sign-Up: {payload['name']} - {payload['unit']} - {payload['site']}"
    
    body = f"""
    <h2><strong>New sign-up received:</strong></h2>

    <p>
        Signed up as: {payload['signup_type']} <br>
        Company Name: {payload['company_name']} <br>
        VAT Reg No: {payload['vat_reg_no']} <br>
        Name: {payload['name']} <br>
        Email: {payload['email']} <br>
        Phone: {payload['phone']} <br>
        <strong> Site: {payload['site']} </strong> <br>
        Unit: {payload['unit']} <br>
        Package: {payload['package']} <br>
        Activation: {payload['activation']} <br> 
        Notes: {payload['notes']} 
    </p>
    """

    msg_to_support = Message(subject=subject, recipients=[support_email], html=body, sender=support_email, reply_to=payload['email'])

    # --- Confirmation Email to Customer ---
    confirmation_subject = "Your Fibre Sign-Up Confirmation"
    confirmation_body = f"""
    Dear {payload['name']},

    Thank you for signing up for Fibre at {payload['site']} (Unit {payload['unit']}).
    We have received your request with the following details:

    Package: {payload['package']}
    Activation: {payload['activation']}

    Our support team will be in touch shortly.

    Best regards,
    The Aesir Team
    """

    msg_to_customer = Message(subject=confirmation_subject, recipients=[payload['email']], body=confirmation_body, sender=support_email)  # comes from your company

    mail.send(msg_to_support)
    mail.send(msg_to_customer)


@app.route('/api/sites', methods=['GET'])
def get_sites():
    allsites = fetch_sites()
    return jsonify(allsites), 200

@app.route("/api/units", methods=["GET"])
def get_units():
    site_id = request.args.get("site_id")
    if not site_id:
        return jsonify({"error": "site_id parameter is required"}), 400

    try:
        units = fetch_units_by_site_id(site_id)
    except ValueError:
        return jsonify({"error": "site_id must be an integer"}), 400

    return jsonify(units), 200

@app.route("/api/signup", methods=["POST"])
@limiter.limit("5 per minute")
def signup():
    data = request.get_json(silent=True)

    if not data:
        return jsonify({"error": "Invalid JSON payload"}), 400
    
    # --- Bot risk check (honeypot + speed + user-agent) ---
    is_bot, reason = evaluate_bot_risk(data, request.headers.get("User-Agent", ""))

    if is_bot:
        logging.info(f"Blocked bot attempt: {reason}, IP={request.remote_addr}, data={data}")
        return jsonify({"error": "Blocked suspicious submission"}), 400

    # --- Required fields ---
    required_fields = [
        "first_name",
        "last_name",
        "email",
        "phone",
        "site_id",
        "unit_number",
        "package",
        "activation_type",
        "signup_type"
    ]

    if data.get("signup_type") == "company":
        if not data.get("company_name"):
            return jsonify({"error": "Company name is required when signing up as a company"}), 400

    missing = [f for f in required_fields if not data.get(f)]
    if missing:
        return jsonify({
            "error": "Missing required fields",
            "fields": missing
        }), 400

    # --- Email validation (syntax + domain + MX) ---
    is_valid, email_result = validate_email_domain(data["email"])

    if not is_valid:
        return jsonify({"error": email_result}), 400

    email = email_result  # normalized email

    # --- Activation logic ---
    activation_type = data["activation_type"]
    activation_date = data.get("activation_date")

    if activation_type == "Scheduled" and not activation_date:
        return jsonify({
            "error": "activation_date is required when activation_type is Scheduled"
        }), 400

    if activation_type == "ASAP":
        activation_date = "ASAP"

    # --- Verify site_id exists and unit belongs to it ---
    session = HeimdallSession()
    try:
        site_check = session.execute(
            text("SELECT name FROM sites WHERE id = :id"),
            {"id": data["site_id"]}
        ).fetchone()

        if not site_check:
            return jsonify({"error": "Invalid site_id"}), 400

        site_name = site_check[0]

        # Validate that each submitted unit belongs to this site with the correct status
        available_units = fetch_units_by_site_id(data["site_id"])
        submitted_units = data["unit_number"] if isinstance(data["unit_number"], list) else [data["unit_number"]]
        invalid_units = [u for u in submitted_units if u not in available_units]
        if invalid_units:
            return jsonify({"error": "Invalid or unavailable unit(s)", "units": invalid_units}), 400

    finally:
        session.close()

    # --- Build email payload ---
    email_payload = {
        "name": f"{data['first_name']} {data['last_name']}",
        "email": email,
        "phone": data["phone"],
        "site": site_name,
        "unit": data["unit_number"],
        "package": data["package"],
        "activation": activation_date,
        "notes": data.get("notes", ""),
        "signup_type": data["signup_type"],
        "company_name": data.get("company_name", ""),
        "vat_reg_no": data.get("vat_reg_no", "")
    }

    try:
        send_emails(email_payload)
    except Exception as e:
        logging.error(f"Failed to send signup emails: {e}, payload={email_payload}")
        return jsonify({"error": "Signup received but failed to send confirmation emails. Our team has been notified."}), 500

    # --- Success ---
    return jsonify({
        "status": "ok",
        "message": "Signup received",
        "data": email_payload
    }), 200

if __name__ == '__main__':
    app.run()
