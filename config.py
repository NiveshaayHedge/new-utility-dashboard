import os
from dotenv import load_dotenv

BASE_DIR = os.path.abspath(os.path.dirname(__file__))

# Load environment variables from .env if present
load_dotenv(os.path.join(BASE_DIR, '.env'))

# Credentials must come from the environment (.env). No secret fallbacks live
# in source — a missing value fails loudly rather than silently using a baked-in
# default. Non-secret operational defaults (ports, SMTP host) are kept.
DB_NAME = os.environ.get('DB_NAME', '')
DB_USER = os.environ.get('DB_USER', '')
DB_PASS = os.environ.get('DB_PASS', '')
DB_HOST = os.environ.get('DB_HOST', '')
DB_PORT = os.environ.get('DB_PORT', '5432')

MAIL_SERVER = os.environ.get('MAIL_SERVER', 'smtp.office365.com')
MAIL_PORT = int(os.environ.get('MAIL_PORT', 587))
MAIL_USE_TLS = os.environ.get('MAIL_USE_TLS', 'True').lower() == 'true'
MAIL_USERNAME = os.environ.get('MAIL_USERNAME', '')
MAIL_PASSWORD = os.environ.get('MAIL_PASSWORD', '')
MAIL_DEFAULT_SENDER = os.environ.get('MAIL_DEFAULT_SENDER', '')

# search_path puts 'shareholder' first so existing SQLAlchemy models that
# only set __tablename__ (no schema) still resolve to the shareholder tables.
# Cross-schema queries fully qualify with the schema name.
SQLALCHEMY_DATABASE_URI = (
    f"postgresql://{DB_USER}:{DB_PASS}@{DB_HOST}:{DB_PORT}/{DB_NAME}"
    f"?options=-csearch_path%3Dshareholder,universal,ipo,reimbursement,public"
)

UPLOAD_FOLDER = os.path.join(BASE_DIR, 'static', 'uploads')
MAX_CONTENT_LENGTH = 50 * 1024 * 1024  # 50MB max file size

ALLOWED_EXTENSIONS = {'pdf', 'xlsx', 'xls', 'csv'}

FUZZY_MATCH_THRESHOLD = 80
TOP_N_RESULTS = 30

# S3 storage (used by IPO module for financial images + research PDFs)
S3_ENDPOINT_URL = os.environ.get('S3_ENDPOINT_URL', '')
S3_BUCKET_NAME = os.environ.get('S3_BUCKET_NAME', '')
S3_BUCKET_REIMBURSEMENT = os.environ.get('S3_BUCKET_Reimbursement', '')

# Reimbursement notifications (both optional).
# REIMBURSEMENT_ADMIN_EMAILS: comma-separated list that receives the "new
# entry / new claim" mails instead of every user with access_reimbursement_admin.
REIMBURSEMENT_ADMIN_EMAILS = [e.strip().lower() for e in
                              os.environ.get('REIMBURSEMENT_ADMIN_EMAILS', '').split(',') if e.strip()]
# REIMBURSEMENT_BELL_ONLY_EMAILS: optional comma-separated admins who get the
# in-app bell for admin events but NOT the admin e-mails. Default: empty.
REIMBURSEMENT_BELL_ONLY_EMAILS = [e.strip().lower() for e in
                                  os.environ.get('REIMBURSEMENT_BELL_ONLY_EMAILS', '').split(',') if e.strip()]
# APP_BASE_URL: public address used for links inside e-mails and the Excel
# export, e.g. https://utility.example.com - falls back to the request address.
APP_BASE_URL = os.environ.get('APP_BASE_URL', '').strip().rstrip('/')
AWS_ACCESS_KEY_ID = os.environ.get('AWS_ACCESS_KEY_ID', '')
AWS_SECRET_ACCESS_KEY = os.environ.get('AWS_SECRET_ACCESS_KEY', '')
AWS_REGION = os.environ.get('AWS_REGION', 'us-east-1')

# IPO module misc
OTP_VALID_SECS = int(os.environ.get('OTP_VALID_SECS', 600))
MAX_OTP_ATTEMPTS = int(os.environ.get('MAX_OTP_ATTEMPTS', 5))

# Delivery Dashboard — lives in its own two databases (separate server from
# niveshaay_dash): DELIVERY_DB_NAME holds data_delivery.* (NSE/BSE bhavcopy,
# delivery volumes, MVs, stock master); DELIVERY_DB_NAME2 holds the
# result-movement tables browsed by the DB explorer.
DELIVERY_DB_HOST = os.environ.get('DELIVERY_DB_HOST', '')
DELIVERY_DB_USER = os.environ.get('DELIVERY_DB_USER', '')
DELIVERY_DB_PASS = os.environ.get('DELIVERY_DB_PASS', '')
DELIVERY_DB_NAME = os.environ.get('DELIVERY_DB_NAME', '')
DELIVERY_DB_NAME2 = os.environ.get('DELIVERY_DB_NAME2', '')
DELIVERY_DB_PORT = os.environ.get('DELIVERY_DB_PORT', '5432')

from urllib.parse import quote_plus as _qp  # noqa: E402 (password may hold URL chars)

DELIVERY_DATABASE_URI = (
    f"postgresql://{DELIVERY_DB_USER}:{_qp(DELIVERY_DB_PASS)}"
    f"@{DELIVERY_DB_HOST}:{DELIVERY_DB_PORT}/{DELIVERY_DB_NAME}"
)
DELIVERY_DATABASE_URI2 = (
    f"postgresql://{DELIVERY_DB_USER}:{_qp(DELIVERY_DB_PASS)}"
    f"@{DELIVERY_DB_HOST}:{DELIVERY_DB_PORT}/{DELIVERY_DB_NAME2}"
)

# US Companies module — FMP (Financial Modeling Prep) API
FMP_API_KEY = os.environ.get('FMP_API_KEY', '')
FMP_BASE_URL = 'https://financialmodelingprep.com/stable'
_TIER_RPM = {'basic': 200, 'starter': 300, 'premium': 750, 'ultimate': 3000}
FMP_TIER = (os.environ.get('FMP_TIER') or 'premium').lower()
FMP_RATE_LIMIT_PER_MIN = int(_TIER_RPM.get(FMP_TIER, 750) * 0.85)
FMP_CACHE_TTL_SECONDS = int(os.environ.get('FMP_CACHE_TTL_SECONDS', 300))
