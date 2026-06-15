"""
Papoterie Cafe — invoice auto-filer
One process: Gmail -> read (pypdf / Tesseract for files that we talked about) -> route -> Drive -> relabel.

Folder layout in Drive:   /YEAR/CLIENT/MMYY/   file: YYMMDD_SUPPLIER_CLIENT.pdf
Text PDFs are read by pypdf; the one PNG supplier ; (Ceramix) is read by Tesseract (local, free OCR).
"""

import base64
import io
import os
import re
import sys
from datetime import datetime

from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload

import pypdf
from PIL import Image
import pytesseract

# ============================ CONFIG ============================

ROOT_FOLDER_ID = os.environ.get("DRIVE_ROOT_FOLDER_ID", "YOUR_ROOT_FOLDER_ID")
LABEL_TODO = "Factures/To do"
LABEL_DONE = "Factures/Completed"

SENDERS = [
    "papoterie-cafe.fr",
    "benative.fr",
    "comptabdusentier@gmail.com",
    "lesage-mouvaux.fr",
]

# Match a string in the forwarded email body -> supplier name
SUPPLIERS = {
    "maxiburo.fr": "Maxiburo",
    "benative.fr": "Native",
    "ceramix": "Ceramix",   # <-- adjust to what actually appears for Ceramix
    "milliet": "Milliet",   # <-- adjust to what actually appears for Milliet
}

# Suppliers that deliver as PNG (read via Tesseract OCR, not pypdf)
IMAGE_SUPPLIERS = {"Ceramix"}

# Suppliers whose PDF holds several invoices for different Papoteries:
# page 1 = general invoice, following pages = one per location.
SPLIT_SUPPLIERS = {"Milliet"}

# Unique postal code -> Papoterie location
PAPOTERIES = {
    "75002": "Papoterie-Paris-2E",
    "69001": "Papoterie-Lyon", 
    "75011": "Papoterie-Paris-11E",
    "75009": "Papoterie-Paris-9E",
    "59800": "Papoterie-Lille",
}

SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/drive",
]

DATE_RE = re.compile(r"(\d{2})[/.\- ](\d{2})[/.\- ](\d{4})")

# ============================ AUTH ============================

def get_services():
    """Authorize once locally (creates token.json); reuse token after."""
    creds = None
    if os.path.exists("token.json"):
        creds = Credentials.from_authorized_user_file("token.json", SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file("credentials.json", SCOPES)
            creds = flow.run_local_server(port=0)
        with open("token.json", "w") as f:
            f.write(creds.to_json())
    gmail = build("gmail", "v1", credentials=creds)
    drive = build("drive", "v3", credentials=creds)
    return gmail, drive


# ============================ GMAIL ============================

def get_label_id(gmail, name):
    labels = gmail.users().labels().list(userId="me").execute().get("labels", [])
    for lb in labels:
        if lb["name"] == name:
            return lb["id"]
    raise RuntimeError(f"Gmail label not found: {name}")


def find_threads(gmail, todo_label_id):
    sender_q = " OR ".join(f"from:{s}" for s in SENDERS)
    query = f"({sender_q}) has:attachment label:{LABEL_TODO}"
    res = gmail.users().messages().list(
        userId="me", q=query, maxResults=100
    ).execute()
    return res.get("messages", [])


def get_message(gmail, msg_id):
    return gmail.users().messages().get(userId="me", id=msg_id, format="full").execute()


def get_plain_body(payload):
    """Walk the MIME tree for the text/plain part."""
    if payload.get("mimeType") == "text/plain":
        data = payload.get("body", {}).get("data")
        if data:
            return base64.urlsafe_b64decode(data).decode("utf-8", "ignore")
    for part in payload.get("parts", []) or []:
        text = get_plain_body(part)
        if text:
            return text
    return ""


def get_attachments(gmail, msg):
    """Return list of (filename, mime_type, bytes)."""
    out = []

    def walk(part):
        body = part.get("body", {})
        filename = part.get("filename") or ""
        att_id = body.get("attachmentId")
        if filename and att_id:
            data = gmail.users().messages().attachments().get(
                userId="me", messageId=msg["id"], id=att_id
            ).execute()
            raw = base64.urlsafe_b64decode(data["data"])
            out.append((filename, part.get("mimeType", ""), raw))
        for sub in part.get("parts", []) or []:
            walk(sub)

    walk(msg["payload"])
    return out


def get_message_date(msg):
    ts = int(msg["internalDate"]) / 1000
    return datetime.fromtimestamp(ts)


def relabel_done(gmail, msg_id, todo_id, done_id):
    gmail.users().messages().modify(
        userId="me", id=msg_id,
        body={"addLabelIds": [done_id], "removeLabelIds": [todo_id]},
    ).execute()


# ============================ EXTRACTION ============================

def detect_supplier(body):
    lower = body.lower()
    for key, name in SUPPLIERS.items():
        if key.lower() in lower:
            return name
    return "Fournisseur-inconnu"


def detect_papoterie(text):
    if text:
        for code, name in PAPOTERIES.items():
            if code in text:
                return name
    return "_A_trier"


def detect_date(text, fallback):
    if text:
        m = DATE_RE.search(text)
        if m:
            try:
                return datetime(int(m.group(3)), int(m.group(2)), int(m.group(1)))
            except ValueError:
                pass
    return fallback


def read_pdf_text(raw):
    """Text-selectable PDF -> text, no OCR."""
    try:
        reader = pypdf.PdfReader(io.BytesIO(raw))
        return "\n".join((p.extract_text() or "") for p in reader.pages)
    except Exception as e:
        print(f"  pdf read failed: {e}")
        return ""


def read_png_via_tesseract(raw):
    """The single PNG supplier — local Tesseract OCR, no API, no quota."""
    try:
        img = Image.open(io.BytesIO(raw))
        return pytesseract.image_to_string(img, lang="fra")
    except Exception as e:
        print(f"  png OCR failed: {e}")
        return ""


# ============================ DRIVE ============================

def get_or_create_folder(drive, name, parent_id):
    safe = name.replace("'", "\\'")
    q = (f"name = '{safe}' and '{parent_id}' in parents "
         f"and mimeType = 'application/vnd.google-apps.folder' and trashed = false")
    res = drive.files().list(q=q, fields="files(id)").execute().get("files", [])
    if res:
        return res[0]["id"]
    meta = {"name": name, "mimeType": "application/vnd.google-apps.folder",
            "parents": [parent_id]}
    return drive.files().create(body=meta, fields="id").execute()["id"]


def path_folder(drive, date, client):
    year = get_or_create_folder(drive, str(date.year), ROOT_FOLDER_ID)
    cli = get_or_create_folder(drive, client, year)
    mmyy = f"{date.month:02d}{str(date.year)[2:]}"
    return get_or_create_folder(drive, mmyy, cli)


def unique_name(drive, folder_id, name):
    base, ext = os.path.splitext(name)
    candidate, i = name, 2
    while True:
        safe = candidate.replace("'", "\\'")
        q = f"name = '{safe}' and '{folder_id}' in parents and trashed = false"
        if not drive.files().list(q=q, fields="files(id)").execute().get("files", []):
            return candidate
        candidate = f"{base}_{i}{ext}"
        i += 1


def upload(drive, raw, name, folder_id, mime):
    name = unique_name(drive, folder_id, name)
    media = MediaIoBaseUpload(io.BytesIO(raw), mimetype=mime, resumable=False)
    drive.files().create(
        body={"name": name, "parents": [folder_id]},
        media_body=media, fields="id",
    ).execute()
    print(f"  -> {name}")


def yymmdd(d):
    return f"{str(d.year)[2:]}{d.month:02d}{d.day:02d}"


# ============================ MILLIET SPLIT ============================

def handle_milliet(drive, raw, fallback_date):
    """Page 1 = general invoice; each following page routed by its postal code."""
    reader = pypdf.PdfReader(io.BytesIO(raw))

    def write_page(idx, client):
        writer = pypdf.PdfWriter()
        writer.add_page(reader.pages[idx])
        buf = io.BytesIO()
        writer.write(buf)
        page_text = reader.pages[idx].extract_text() or ""
        d = detect_date(page_text, fallback_date)
        folder = path_folder(drive, d, client)
        name = f"{yymmdd(d)}_Milliet_{client}.pdf"
        upload(drive, buf.getvalue(), name, folder, "application/pdf")

    # page 1: general summary
    write_page(0, "Papoterie-General")
    # following pages: one invoice each
    for i in range(1, len(reader.pages)):
        text = reader.pages[i].extract_text() or ""
        write_page(i, detect_papoterie(text))


# ============================ MAIN ============================

def main():
    gmail, drive = get_services()
    todo_id = get_label_id(gmail, LABEL_TODO)
    done_id = get_label_id(gmail, LABEL_DONE)

    threads = find_threads(gmail, todo_id)
    print(f"{len(threads)} message(s) to process")

    for ref in threads:
        msg = get_message(gmail, ref["id"])
        body = get_plain_body(msg["payload"])
        supplier = detect_supplier(body)
        msg_date = get_message_date(msg)
        print(f"\nMessage {ref['id']} — supplier: {supplier}")

        try:
            for filename, mime, raw in get_attachments(gmail, msg):
                is_pdf = mime == "application/pdf" or filename.lower().endswith(".pdf")
                is_png = mime == "image/png" or filename.lower().endswith(".png")
                if not (is_pdf or is_png):
                    continue

                # Milliet: split per page
                if supplier in SPLIT_SUPPLIERS and is_pdf:
                    handle_milliet(drive, raw, msg_date)
                    continue

                # PNG supplier: local Tesseract OCR
                if supplier in IMAGE_SUPPLIERS or is_png:
                    text = read_png_via_tesseract(raw)
                    client = detect_papoterie(text)
                    date = detect_date(text, msg_date)
                    folder = path_folder(drive, date, client)
                    name = f"{yymmdd(date)}_{supplier}_{client}.png"
                    upload(drive, raw, name, folder, "image/png")
                    continue

                # Normal text PDF
                text = read_pdf_text(raw)
                client = detect_papoterie(text)
                date = detect_date(text, msg_date)
                folder = path_folder(drive, date, client)
                name = f"{yymmdd(date)}_{supplier}_{client}.pdf"
                upload(drive, raw, name, folder, "application/pdf")

            # only relabel if the whole message processed without error
            relabel_done(gmail, ref["id"], todo_id, done_id)
            print("  moved To do -> Completed")

        except Exception as e:
            print(f"  ERROR, left in To do: {e}")


if __name__ == "__main__":
    main()