"""Small notes API that proves the three-tier path: ALB -> app server -> MySQL.

Endpoints
  GET  /          HTML page showing which instance answered and whether a database is configured
  GET  /health    Always returns 200 while the app process is alive. It does NOT touch the
                  database, so a database failover cannot make every server look unhealthy.
  GET  /db-check  Tries SELECT 1 against the database and reports the result
  GET  /notes     Last 20 notes
  POST /notes     Save a note: {"body": "text up to 200 characters"}

Configuration comes from environment variables written by the instance's user data.
If DB_HOST or DB_SECRET_ARN is empty (database switched off), the database endpoints
return 503 and /health still returns 200.

The database password is never in the code or the instance configuration. It is read
from AWS Secrets Manager at runtime using the instance's IAM role. The connection uses
TLS and verifies the server certificate against the Amazon RDS CA bundle.
"""
import json
import os
import urllib.request
from html import escape

import boto3
import pymysql
from flask import Flask, Response, jsonify, request

app = Flask(__name__)

DB_HOST = os.environ.get("DB_HOST", "")
DB_PORT = int(os.environ.get("DB_PORT", "3306"))
DB_NAME = os.environ.get("DB_NAME", "appdb")
DB_SECRET_ARN = os.environ.get("DB_SECRET_ARN", "")
DB_CA_BUNDLE = os.environ.get("DB_CA_BUNDLE", "/opt/app/global-bundle.pem")
REGION = os.environ.get("AWS_DEFAULT_REGION", "ap-south-1")

_credentials = None
_instance_id = None


def db_enabled():
    return bool(DB_HOST and DB_SECRET_ARN)


def get_instance_id():
    """Instance ID from the metadata service (IMDSv2), cached after the first call."""
    global _instance_id
    if _instance_id is None:
        try:
            token_request = urllib.request.Request(
                "http://169.254.169.254/latest/api/token",
                method="PUT",
                headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"},
            )
            token = urllib.request.urlopen(token_request, timeout=2).read().decode()
            id_request = urllib.request.Request(
                "http://169.254.169.254/latest/meta-data/instance-id",
                headers={"X-aws-ec2-metadata-token": token},
            )
            _instance_id = urllib.request.urlopen(id_request, timeout=2).read().decode()
        except Exception:
            _instance_id = "unknown"
    return _instance_id


def get_credentials():
    """Database username and password from Secrets Manager, cached in memory."""
    global _credentials
    if _credentials is None:
        client = boto3.client("secretsmanager", region_name=REGION)
        secret = client.get_secret_value(SecretId=DB_SECRET_ARN)
        _credentials = json.loads(secret["SecretString"])
    return _credentials


def connect():
    """Open a database connection. If it fails, refresh the secret once and retry,
    because RDS-managed passwords are rotated automatically."""
    global _credentials
    for attempt in (1, 2):
        creds = get_credentials()
        try:
            return pymysql.connect(
                host=DB_HOST,
                port=DB_PORT,
                database=DB_NAME,
                user=creds["username"],
                password=creds["password"],
                ssl_ca=DB_CA_BUNDLE,
                ssl_verify_cert=True,
                ssl_verify_identity=True,
                connect_timeout=5,
            )
        except pymysql.err.OperationalError:
            if attempt == 2:
                raise
            _credentials = None


def run(query, params=None, fetch=False):
    connection = connect()
    try:
        with connection.cursor() as cursor:
            cursor.execute(query, params)
            rows = cursor.fetchall() if fetch else None
        connection.commit()
        return rows
    finally:
        connection.close()


def database_unavailable():
    return jsonify(status="disabled", detail="database not configured"), 503


@app.get("/health")
def health():
    return "ok", 200


@app.get("/")
def index():
    database = "configured" if db_enabled() else "not configured"
    page = (
        "<h1>Highly Available AWS Application</h1>"
        "<p>Served by: {}</p>"
        "<p>Database: {}</p>"
    ).format(escape(get_instance_id()), database)
    return Response(page, mimetype="text/html")


@app.get("/db-check")
def db_check():
    if not db_enabled():
        return database_unavailable()
    try:
        run("SELECT 1", fetch=True)
        return jsonify(status="ok")
    except Exception as exc:
        app.logger.error("db-check failed: %s", exc)
        return jsonify(status="error", detail=type(exc).__name__), 503


@app.route("/notes", methods=["GET", "POST"])
def notes():
    if not db_enabled():
        return database_unavailable()
    try:
        run(
            "CREATE TABLE IF NOT EXISTS notes ("
            "id INT AUTO_INCREMENT PRIMARY KEY, "
            "body VARCHAR(200) NOT NULL, "
            "created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP)"
        )
        if request.method == "POST":
            data = request.get_json(silent=True) or {}
            body = str(data.get("body", "")).strip()
            if not body or len(body) > 200:
                return jsonify(error="body must be 1 to 200 characters"), 400
            run("INSERT INTO notes (body) VALUES (%s)", (body,))
            return jsonify(status="saved"), 201
        rows = run(
            "SELECT id, body, created_at FROM notes ORDER BY id DESC LIMIT 20",
            fetch=True,
        )
        return jsonify(
            [{"id": r[0], "body": r[1], "created_at": r[2].isoformat()} for r in rows]
        )
    except Exception as exc:
        app.logger.error("notes failed: %s", exc)
        return jsonify(error="database error", detail=type(exc).__name__), 503