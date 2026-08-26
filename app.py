"""
Voice -> Nightscout treatment logger

Receives free-form text (from a Siri Shortcut, dictated on the phone),
uses Claude to extract structured diabetes-care fields (insulin units,
carbs, exercise, notes), and posts the result into Nightscout as a
treatment entry.

Required environment variables:
  ANTHROPIC_API_KEY      - your Anthropic API key
  NIGHTSCOUT_URL         - e.g. https://yoursitename.up.railway.app (no trailing slash)
  NIGHTSCOUT_API_SECRET  - the same API_SECRET used by your Nightscout site
  SHARED_SECRET          - a password you invent; the Shortcut must send this
                           so random people on the internet can't post fake
                           treatments to his chart

Endpoint:
  POST /log
  Body: {"text": "gave 3 units and he ate 45 grams of rice", "secret": "..."}
"""

import os
import sys
import hashlib
import json
import datetime

from flask import Flask, request, jsonify
import requests
from anthropic import Anthropic

app = Flask(__name__)

def get_env(name):
    value = os.environ.get(name)
    if not value:
        print(f"ERROR: missing required environment variable {name}")
        sys.exit(1)
    return value

ANTHROPIC_API_KEY = get_env("ANTHROPIC_API_KEY")
NIGHTSCOUT_URL = get_env("NIGHTSCOUT_URL").rstrip("/")
NIGHTSCOUT_API_SECRET = get_env("NIGHTSCOUT_API_SECRET")
SHARED_SECRET = get_env("SHARED_SECRET")

client = Anthropic(api_key=ANTHROPIC_API_KEY)

EXTRACTION_PROMPT = """You extract structured diabetes care-log fields from a short spoken note.
Return ONLY a JSON object, no other text, no markdown fences.

Fields to extract (use null for anything not mentioned):
{
  "insulin_units": number or null,
  "carbs_grams": number or null,
  "event_type": one of ["Meal Bolus", "Correction Bolus", "Carb Correction", "Exercise", "Note", "BG Check"],
  "notes": a short human-readable summary of anything else mentioned (e.g. food eaten, exercise details, how he's feeling)
}

Pick event_type based on what's described:
- insulin AND carbs mentioned together -> "Meal Bolus"
- insulin only, no carbs -> "Correction Bolus"
- carbs only, no insulin -> "Carb Correction"
- exercise/activity mentioned, no insulin/carbs -> "Exercise"
- anything else -> "Note"

Spoken note: "{text}"
"""

def extract_fields(text):
    prompt = EXTRACTION_PROMPT.replace("{text}", text)
    response = client.messages.create(
        model="claude-sonnet-4-5",
        max_tokens=300,
        messages=[{"role": "user", "content": prompt}],
    )
    raw = response.content[0].text.strip()
    # Defensive: strip markdown fences if the model adds them anyway
    if raw.startswith("```"):
        raw = raw.strip("`")
        if raw.startswith("json"):
            raw = raw[4:]
    return json.loads(raw)


def post_to_nightscout(fields, original_text):
    hashed_secret = hashlib.sha1(NIGHTSCOUT_API_SECRET.encode("utf-8")).hexdigest()
    headers = {
        "api-secret": hashed_secret,
        "Content-Type": "application/json",
    }

    now = datetime.datetime.now(datetime.timezone.utc)

    treatment = {
        "eventType": fields.get("event_type") or "Note",
        "created_at": now.isoformat(),
        "enteredBy": "voice-log-bridge",
        "notes": fields.get("notes") or original_text,
    }
    if fields.get("insulin_units") is not None:
        treatment["insulin"] = fields["insulin_units"]
    if fields.get("carbs_grams") is not None:
        treatment["carbs"] = fields["carbs_grams"]

    response = requests.post(
        f"{NIGHTSCOUT_URL}/api/v1/treatments",
        json=[treatment],
        headers=headers,
        timeout=15,
    )
    response.raise_for_status()
    return treatment


@app.route("/log", methods=["POST"])
def log_entry():
    data = request.get_json(silent=True) or {}

    if data.get("secret") != SHARED_SECRET:
        return jsonify({"error": "unauthorized"}), 401

    text = (data.get("text") or "").strip()
    if not text:
        return jsonify({"error": "no text provided"}), 400

    try:
        fields = extract_fields(text)
    except Exception as e:
        return jsonify({"error": f"failed to parse text: {e}"}), 500

    try:
        treatment = post_to_nightscout(fields, text)
    except requests.exceptions.RequestException as e:
        return jsonify({"error": f"failed to post to Nightscout: {e}"}), 500

    # A short spoken-friendly confirmation, useful for Siri to read back
    parts = []
    if treatment.get("insulin") is not None:
        parts.append(f"{treatment['insulin']} units insulin")
    if treatment.get("carbs") is not None:
        parts.append(f"{treatment['carbs']} grams carbs")
    summary = ", ".join(parts) if parts else treatment["eventType"]

    return jsonify({
        "success": True,
        "logged": treatment,
        "speech": f"Logged: {summary}",
    })


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok"})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port)
