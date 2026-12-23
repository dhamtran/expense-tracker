import base64
import hashlib
import os
import uuid
import requests
import json
import time
import io
import pandas as pd
import streamlit as st
from PIL import Image, ImageOps
from google import genai
from google.genai import types
from streamlit_gsheets import GSheetsConnection
from streamlit_js_eval import streamlit_js_eval
from pydantic import BaseModel

# 1. UI Configuration
st.set_page_config(page_title="MOWIN Expenses", page_icon="🟢", layout="wide")

st.markdown("""
<style>
    div.stButton > button:first-child {
        background-color: #004D40; color: white; border-radius: 8px;
        padding: 10px 24px; border: none; font-weight: bold; width: 100%;
    }
    div.stButton > button:hover { background-color: #00332a; color: white; }
    .metric-card {
        background-color: #f8f9fa; border-left: 5px solid #004D40;
        padding: 20px; border-radius: 5px; box-shadow: 0 2px 4px rgba(0,0,0,0.05);
    }
    .metric-label { font-size: 12px; color: #6a737d; text-transform: uppercase; font-weight: 700; }
    .metric-value { font-size: 28px; color: #004D40; font-weight: 900; }
</style>
""", unsafe_allow_html=True)

COLUMNS = [
    "Date", "Merchant", "Original Currency", "Original Amount", 
    "Exchange Rate", "Amount (SGD)", "GST Amt (SGD)", "GST Rate", 
    "Category", "Payment Method", "Purpose/Notes", "Status", "Receipt Link"
]

def get_staff_directory():
    """Loads multi-user [staff_users] config from secrets (with legacy single-staff fallback)."""
    directory = {}
    raw_staff = st.secrets.get("staff_users", {})
    for pin, info in raw_staff.items():
        directory[str(pin)] = {
            "name": str(info.get("name", "Staff")),
            "sheet": info.get("sheet", 1)
        }
    if "STAFF_PIN" in st.secrets:
        legacy_pin = str(st.secrets["STAFF_PIN"])
        if legacy_pin not in directory:
            directory[legacy_pin] = {
                "name": str(st.secrets.get("STAFF_NAME", "Staff")),
                "sheet": 1
            }
    return directory

# Session State Initialization
if "role" not in st.session_state:
    st.session_state.role = None
if "user_info" not in st.session_state:
    st.session_state.user_info = {}
if "uploader_key" not in st.session_state:
    st.session_state.uploader_key = 0
if "batch_report" not in st.session_state:
    st.session_state.batch_report = ""
if "upload_queue" not in st.session_state:
    st.session_state.upload_queue = []
if "queue_notice" not in st.session_state:
    st.session_state.queue_notice = ""

staff_directory = get_staff_directory()

DEVICE_UNLOCK_KEY = "mowin_device_unlock_v1"


def build_pin_catalogue():
    """Every PIN the app accepts, mapped to the role and identity it unlocks."""
    gsheets_sec = st.secrets.get("connections", {}).get("gsheets", {})
    admin_pin = str(st.secrets.get("ADMIN_PIN") or gsheets_sec.get("ADMIN_PIN", "") or "")
    catalogue = {}
    if admin_pin:
        catalogue[admin_pin] = ("admin", {"name": "Admin", "sheet": 0})
    for pin, info in staff_directory.items():
        catalogue.setdefault(pin, ("staff", info))
    return catalogue, admin_pin


def device_unlock_token(pin):
    """What the phone keeps: a one-way token, never the PIN itself."""
    return hashlib.sha256(f"mowin-expenses-v1::{pin}".encode("utf-8")).hexdigest()


def read_saved_device_token():
    """(ready, token) from this device's local storage.

    ready stays False until the browser has answered, so an unanswered probe is
    never mistaken for a device that has never unlocked.
    """
    raw = streamlit_js_eval(
        js_expressions=(
            "(() => { try { const v = window.localStorage.getItem('" + DEVICE_UNLOCK_KEY + "');"
            " return JSON.stringify({ready: true, token: v}); }"
            " catch (e) { return JSON.stringify({ready: true, token: null}); } })()"
        ),
        key="mowin_device_unlock_read",
    )
    if raw is None:
        return False, ""
    try:
        payload = json.loads(raw)
    except Exception:
        return True, ""
    return True, str(payload.get("token") or "")


def write_device_token(token):
    """Save this device's unlock token, or forget it when token is "".

    Rendered as an invisible element so the browser runs the script.
    """
    st.session_state.device_write_nonce = st.session_state.get("device_write_nonce", 0) + 1
    expression = (
        f"window.localStorage.setItem('{DEVICE_UNLOCK_KEY}', '{token}')" if token
        else f"window.localStorage.removeItem('{DEVICE_UNLOCK_KEY}')"
    )
    streamlit_js_eval(
        js_expressions=expression,
        key=f"mowin_device_unlock_write_{st.session_state.device_write_nonce}",
    )


# A token write queued by the last click is rendered here, so it reaches the browser.
if "pending_device_token" in st.session_state:
    write_device_token(st.session_state.pop("pending_device_token"))

# 2. PIN Gate Authentication
if st.session_state.role is None:
    pin_catalogue, admin_pin = build_pin_catalogue()

    # A device that unlocked before opens straight away; a new device still gets the PIN gate.
    if not st.session_state.get("device_locked_here"):
        token_ready, saved_token = read_saved_device_token()
        if token_ready and saved_token:
            for candidate_pin, (candidate_role, candidate_info) in pin_catalogue.items():
                if device_unlock_token(candidate_pin) == saved_token:
                    st.session_state.role = candidate_role
                    st.session_state.user_info = candidate_info
                    st.rerun()

    st.title("🟢 MOWIN Expenses")
    col_spacer1, col_login, col_spacer2 = st.columns([1, 1.2, 1])
    with col_login:
        st.subheader("Enter Access PIN")
        with st.form("pin_form"):
            entered_pin = st.text_input("PIN", type="password", placeholder="Enter your PIN")
            submitted = st.form_submit_button("Unlock")
            if submitted:
                if not admin_pin:
                    st.error("🚨 Missing ADMIN_PIN in Streamlit Secrets.")
                elif entered_pin in pin_catalogue:
                    role, info = pin_catalogue[entered_pin]
                    st.session_state.role = role
                    st.session_state.user_info = info
                    st.session_state.device_locked_here = False
                    st.session_state.pending_device_token = device_unlock_token(str(entered_pin))
                    st.rerun()
                else:
                    st.error("Incorrect PIN.")
        st.caption("This phone stays unlocked after the first PIN. Tap 🔒 Lock to make it ask again.")
    st.stop()

is_admin = st.session_state.role == "admin"
current_user_name = st.session_state.user_info.get("name", "Staff")
current_user_sheet = st.session_state.user_info.get("sheet", 1)

# Header Bar with Lock Button
col_title, col_lock = st.columns([5, 1])
with col_title:
    if is_admin:
        st.title("🟢 MOWIN Expenses")
    else:
        st.title(f"🟢 MOWIN Expenses — {current_user_name}")
with col_lock:
    st.markdown("<br>", unsafe_allow_html=True)
    if st.button("🔒 Lock", width="stretch"):
        st.session_state.pending_device_token = ""   # forget this device
        st.session_state.device_locked_here = True
        st.session_state.role = None
        st.session_state.user_info = {}
        st.session_state.batch_report = ""
        st.session_state.upload_queue = []
        st.session_state.queue_notice = ""
        st.session_state.pop("last_staff_batch", None)
        st.rerun()

# 3. Permanent Cloud Storage Connection
conn = st.connection("gsheets", type=GSheetsConnection)

@st.cache_data(ttl=5)
def load_ledger(sheet_target=0):
    try:
        df = conn.read(worksheet=sheet_target, usecols=list(range(13)), ttl=5)
        df = df.dropna(how="all")
        if df.empty and list(df.columns) != COLUMNS:
            return pd.DataFrame(columns=COLUMNS)
        if "Receipt Link" not in df.columns:
            df["Receipt Link"] = ""
        df["Receipt Link"] = df["Receipt Link"].fillna("").astype(str)
        return df
    except Exception:
        return pd.DataFrame(columns=COLUMNS)

MAX_IMAGE_EDGE = 1600            # long edge in pixels after resizing
TARGET_IMAGE_BYTES = 900 * 1024   # aim for about 0.9 MB per receipt
MIN_IMAGE_QUALITY = 45

def compress_file(file_obj):
    """Resize and compress an uploaded receipt before it is stored or scanned.

    Phone photos are large (often 3-8 MB each). Downscaling to MAX_IMAGE_EDGE and
    re-encoding as JPEG keeps a batch of 10-20 receipts small enough to upload,
    store and send to the model without choking. PDFs pass through untouched.
    """
    if hasattr(file_obj, "seek"):
        file_obj.seek(0)

    file_bytes = file_obj.read()
    mime_type = getattr(file_obj, "type", "image/jpeg") or "image/jpeg"
    filename = getattr(file_obj, "name", f"receipt_{int(time.time())}.jpg")

    if not file_bytes:
        return b"", mime_type, filename

    if mime_type.startswith("image/"):
        try:
            img = Image.open(io.BytesIO(file_bytes))
            img = ImageOps.exif_transpose(img)
            if img.mode != "RGB":
                img = img.convert("RGB")

            edge = MAX_IMAGE_EDGE
            quality = 75
            best_bytes = b""
            for _ in range(4):
                frame = img.copy()
                frame.thumbnail((edge, edge), Image.Resampling.LANCZOS)
                buffer = io.BytesIO()
                frame.save(buffer, format="JPEG", quality=quality, optimize=True)
                candidate = buffer.getvalue()
                if not best_bytes or len(candidate) < len(best_bytes):
                    best_bytes = candidate
                if len(candidate) <= TARGET_IMAGE_BYTES or quality <= MIN_IMAGE_QUALITY:
                    break
                quality = max(MIN_IMAGE_QUALITY, quality - 15)
                edge = max(1000, int(edge * 0.8))

            if best_bytes:
                return best_bytes, "image/jpeg", os.path.splitext(filename)[0] + ".jpg"
        except Exception:
            pass

    return file_bytes, mime_type, filename


MAX_QUEUE_FILES = 40              # room for a month of receipts, small enough to hold in memory


class QueuedReceipt(io.BytesIO):
    """A receipt held in the upload queue, shaped like a Streamlit UploadedFile."""

    def __init__(self, data, name, mime_type):
        super().__init__(data)
        self.name = name
        self.type = mime_type
        self.size = len(data)


def read_uploaded_bytes(file_obj):
    """Return the raw bytes of an uploaded file without disturbing later reads."""
    try:
        if hasattr(file_obj, "getvalue"):
            return file_obj.getvalue() or b""
        if hasattr(file_obj, "seek"):
            file_obj.seek(0)
        return file_obj.read() or b""
    except Exception:
        return b""


def add_to_queue(uploaded_files):
    """Fold a new picker selection into the queue that survives across sessions.

    A phone's file picker hands over only a few files at a time, so every pick is
    kept until Process is pressed. Returns (added_count, skipped_notes).
    """
    queue = st.session_state.upload_queue
    known = {(item["name"], item["size"]) for item in queue}
    added = 0
    skipped = []

    for file_obj in uploaded_files or []:
        name = getattr(file_obj, "name", f"receipt_{int(time.time())}")
        data = read_uploaded_bytes(file_obj)
        size = len(data)

        if not data:
            skipped.append(f"{name} (could not be read)")
            continue
        if (name, size) in known:
            skipped.append(f"{name} (already in the queue)")
            continue
        if len(queue) >= MAX_QUEUE_FILES:
            skipped.append(f"{name} (queue is full at {MAX_QUEUE_FILES})")
            continue

        queue.append({
            "id": uuid.uuid4().hex,
            "name": name,
            "size": size,
            "type": getattr(file_obj, "type", "") or "application/octet-stream",
            "bytes": data,
        })
        known.add((name, size))
        added += 1

    return added, skipped


def upload_to_drive(file_bytes, filename, mime_type):
    try:
        script_url = st.secrets["APPS_SCRIPT_URL"]
        payload = {
            "base64": base64.b64encode(file_bytes).decode('utf-8'),
            "filename": filename,
            "mimeType": mime_type
        }
        response = requests.post(script_url, json=payload)
        result = response.json()
        if result.get("status") == "success":
            return result.get("link", "")
        else:
            st.error(f"⚠️ Apps Script Error: {result.get('message')}")
            return ""
    except Exception as e:
        st.error(f"⚠️ Drive Upload Error: {e}")
        return ""

def is_duplicate_record(new_item, existing_df, current_batch):
    new_date = str(new_item.get("Date", "")).strip()
    new_merchant = str(new_item.get("Merchant", "")).strip().lower()
    try:
        new_amount = float(new_item.get("Original Amount", 0))
    except (ValueError, TypeError):
        new_amount = 0.0

    if not existing_df.empty:
        for _, row in existing_df.iterrows():
            row_date = str(row.get("Date", "")).strip()
            row_merchant = str(row.get("Merchant", "")).strip().lower()
            try:
                row_amount = float(row.get("Original Amount", 0))
            except (ValueError, TypeError):
                row_amount = 0.0
            
            if new_date == row_date and new_merchant == row_merchant and abs(new_amount - row_amount) < 0.01:
                return True

    for item in current_batch:
        b_date = str(item.get("Date", "")).strip()
        b_merchant = str(item.get("Merchant", "")).strip().lower()
        try:
            b_amount = float(item.get("Original Amount", 0))
        except (ValueError, TypeError):
            b_amount = 0.0
        
        if new_date == b_date and new_merchant == b_merchant and abs(new_amount - b_amount) < 0.01:
            return True

    return False

class ReceiptSchema(BaseModel):
    Date: str
    Merchant: str
    Original_Currency: str
    Original_Amount: float
    Exchange_Rate: float
    Amount_SGD: float
    GST_Amt_SGD: float
    GST_Rate: str
    Category: str
    Payment_Method: str
    Purpose_Notes: str
    Status: str

def render_smartscan(target_sheet, staff_mode=False, staff_label=""):
    st.subheader("Upload Receipts")

    paid_via = None
    staff_note = ""
    if staff_mode:
        col_pay, col_note = st.columns([1, 1.5])
        with col_pay:
            paid_via = st.radio(
                "Payment Type",
                ["Personal (To Reimburse)", "Company Card"],
                horizontal=True
            )
        with col_note:
            staff_note = st.text_input(
                "Event / Purpose Note (Optional)",
                placeholder="e.g., Grab to client meeting, event props"
            )

    uploaded_files = st.file_uploader(
        "Add receipts - pick a few at a time, they all add up in the queue below",
        type=["pdf", "png", "jpg", "jpeg"],
        accept_multiple_files=True,
        key=f"uploader_{st.session_state.uploader_key}"
    )

    # Every pick is folded into the queue and the picker is then reset, so the
    # next pick starts empty. That is what lets a phone picker capped at 3 files
    # build a 20-receipt batch: 3 + 3 + 3 ... then one Process.
    if uploaded_files:
        added, skipped = add_to_queue(uploaded_files)
        st.session_state.uploader_key += 1
        if skipped:
            st.session_state.queue_notice = "Not added: " + "; ".join(skipped)
        elif added:
            st.session_state.queue_notice = ""
        st.rerun()

    queue = st.session_state.upload_queue

    if st.session_state.queue_notice:
        st.warning(st.session_state.queue_notice)

    if queue:
        total_mb = sum(item["size"] for item in queue) / (1024 * 1024)
        st.caption(
            f"📎 {len(queue)} receipt(s) in the queue - {total_mb:.1f} MB before resizing. "
            "Keep adding, then press Process once."
        )
        with st.container(border=True):
            for item in list(queue):
                col_file, col_remove = st.columns([8, 1])
                with col_file:
                    st.markdown(f"`{item['name']}` · {item['size'] / (1024 * 1024):.1f} MB")
                with col_remove:
                    if st.button("✕", key=f"remove_{item['id']}", help="Remove this receipt from the queue"):
                        st.session_state.upload_queue = [q for q in queue if q["id"] != item["id"]]
                        st.rerun()
        if st.button("🧹 Clear queue"):
            st.session_state.upload_queue = []
            st.session_state.batch_report = ""
            st.session_state.queue_notice = ""
            st.rerun()

    if st.session_state.batch_report:
        st.warning(st.session_state.batch_report)

    if st.button("Process & Save to Cloud", disabled=not queue):
        if not queue:
            st.warning("Please add at least one receipt first.")
        else:
            try:
                api_key = st.secrets["GEMINI_API_KEY"]
                client = genai.Client(api_key=api_key)
                target_df = load_ledger(target_sheet)

                new_rows = []
                duplicates_found = 0
                failures = []
                unsaved_items = []
                total_files = len(queue)
                progress = st.progress(0.0, text="Getting ready...")

                for position, item in enumerate(list(queue), start=1):
                    original_name = item["name"]
                    file_obj = QueuedReceipt(item["bytes"], item["name"], item["type"])
                    progress.progress(
                        (position - 1) / total_files,
                        text=f"Resizing & scanning {position} of {total_files}: {original_name}"
                    )
                    try:
                        comp_bytes, comp_mime, comp_name = compress_file(file_obj)

                        if not comp_bytes:
                            failures.append(f"{original_name} (could not read the file)")
                            unsaved_items.append(item)
                            continue

                        drive_link = upload_to_drive(comp_bytes, comp_name, comp_mime)

                        prompt = """
                        Parse this receipt into JSON strictly following Singapore IRAS guidelines:
                        Rules:
                        1. Date: DD/MM/YYYY
                        2. Merchant: Full official name
                        3. Original Currency: 3-letter code
                        4. Original Amount: Total numeric amount
                        5. Exchange Rate: Rate applied to convert to SGD (SGD = 1.0)
                        6. Amount_SGD: Original Amount * Exchange Rate
                        7. GST RULE (CRITICAL COMPLIANCE): 
                           - OVERSEAS: If the receipt is from outside Singapore, the GST_Rate MUST strictly be "Exempt".
                           - SINGAPORE: By IRAS law, a business can only charge GST if they print their "GST Registration Number" on the receipt. Scan the receipt for a GST No. If it is MISSING, you MUST set GST_Rate to "Exempt" and GST_Amt_SGD to 0.00, even if the merchant mistakenly printed a tax line. If a GST No. IS present, apply "9%" or "0%" as printed.
                        8. GST_Amt_SGD: If GST_Rate is "9%", calculate (Amount_SGD / 1.09) * 0.09. If 0% or Exempt, return 0.00.
                        9. Category: STRICTLY ONE of ['Travel & Transport', 'Accommodation', 'Meals & Entertainment', 'Office & Supplies', 'Communication', 'Professional Fees', 'Marketing & Business Dev', 'Utilities & Premises', 'Staff & Welfare', 'Bank & Finance', 'Other Business Costs', 'Personal / Non-Deductible']
                        10. Payment_Method: Cash, Card, PayNow, Bank Transfer, etc.
                        11. Purpose_Notes: Brief business purpose
                        12. Status: "Unreviewed"
                        """
                        max_retries = 3
                        raw_pydantic_data = None
                        for attempt in range(max_retries):
                            try:
                                response = client.models.generate_content(
                                    model="gemini-3.6-flash",
                                    contents=[types.Part.from_bytes(data=comp_bytes, mime_type=comp_mime), prompt],
                                    config=types.GenerateContentConfig(
                                        response_mime_type="application/json", 
                                        response_schema=ReceiptSchema, 
                                        temperature=0.1
                                    )
                                )

                                raw_pydantic_data = json.loads(response.text)
                                break

                            except Exception as e:
                                err_msg = str(e)
                                if ("429" in err_msg or "RESOURCE_EXHAUSTED" in err_msg) and attempt < max_retries - 1:
                                    st.toast("Quota rate limit reached. Pausing 17s...", icon="⏱️")
                                    time.sleep(17)
                                elif "503" in err_msg and attempt < max_retries - 1:
                                    time.sleep(3)
                                else:
                                    raise e

                        if raw_pydantic_data is None:
                            failures.append(f"{original_name} (no data returned)")
                            unsaved_items.append(item)
                            continue

                        ai_notes = raw_pydantic_data.get("Purpose_Notes", "")
                        if staff_mode:
                            note_parts = [f"[{staff_label}]"]
                            if staff_note.strip():
                                note_parts.append(staff_note.strip())
                            if ai_notes:
                                note_parts.append(ai_notes)
                            final_notes = " - ".join(note_parts)
                            final_payment = paid_via
                            final_status = "Pending Review"
                        else:
                            final_notes = ai_notes
                            final_payment = raw_pydantic_data.get("Payment_Method", "")
                            final_status = raw_pydantic_data.get("Status", "Unreviewed")

                        extracted_data = {
                            "Date": raw_pydantic_data.get("Date", ""),
                            "Merchant": raw_pydantic_data.get("Merchant", ""),
                            "Original Currency": raw_pydantic_data.get("Original_Currency", ""),
                            "Original Amount": raw_pydantic_data.get("Original_Amount", 0.0),
                            "Exchange Rate": raw_pydantic_data.get("Exchange_Rate", 1.0),
                            "Amount (SGD)": raw_pydantic_data.get("Amount_SGD", 0.0),
                            "GST Amt (SGD)": raw_pydantic_data.get("GST_Amt_SGD", 0.0),
                            "GST Rate": raw_pydantic_data.get("GST_Rate", ""),
                            "Category": raw_pydantic_data.get("Category", ""),
                            "Payment Method": final_payment,
                            "Purpose/Notes": final_notes,
                            "Status": final_status,
                            "Receipt Link": drive_link
                        }

                        if is_duplicate_record(extracted_data, target_df, new_rows):
                            extracted_data["Status"] = "Potential Duplicate"
                            duplicates_found += 1

                        new_rows.append(extracted_data)

                    except Exception as e:
                        # One bad receipt must not throw away the rest of the batch.
                        failures.append(f"{original_name} ({e})")
                        unsaved_items.append(item)

                    finally:
                        progress.progress(
                            position / total_files,
                            text=f"Scanned {position} of {total_files}"
                        )
                        time.sleep(2)

                progress.empty()

                if new_rows:
                    new_data_df = pd.DataFrame(new_rows)
                    updated_df = pd.concat([target_df, new_data_df], ignore_index=True)
                    conn.update(worksheet=target_sheet, data=updated_df)

                    # Saved receipts leave the queue; anything that failed stays
                    # there so it can be retried without re-picking everything.
                    st.session_state.upload_queue = unsaved_items
                    st.session_state.uploader_key += 1
                    st.cache_data.clear()

                    if staff_mode:
                        st.session_state["last_staff_batch"] = new_rows

                    if failures:
                        st.session_state.batch_report = (
                            f"Saved {len(new_rows)} of {total_files} receipt(s). "
                            f"Kept in the queue to retry: " + "; ".join(failures)
                        )
                    else:
                        st.session_state.batch_report = ""

                    if duplicates_found > 0:
                        st.toast(f"⚠️ Saved! {duplicates_found} potential duplicate(s) flagged.", icon="⚠️")
                    else:
                        st.toast("✅ Successfully synced to Cloud!", icon="✅")
                    st.rerun()

                elif failures:
                    st.session_state.upload_queue = unsaved_items
                    st.session_state.batch_report = (
                        f"Nothing saved. None of the {total_files} receipt(s) could be processed; "
                        f"they are still in the queue: " + "; ".join(failures)
                    )
                    st.rerun()

            except KeyError:
                st.error("🚨 Missing Cloud Secret. Please configure your App Secrets.")
            except Exception as e:
                st.error(f"Error processing: {e}")


    if staff_mode and "last_staff_batch" in st.session_state and st.session_state["last_staff_batch"]:
        st.success("✅ Just submitted:")
        batch_df = pd.DataFrame(st.session_state["last_staff_batch"])[
            ["Date", "Merchant", "Original Currency", "Original Amount", "Category", "Payment Method", "Purpose/Notes"]
        ]
        st.dataframe(batch_df, width="stretch", hide_index=True)

# 4. Role-Based Routing
if not is_admin:
    # Staff View: SmartScan + Personal Claims Ledger (strictly isolated to current_user_sheet)
    tab1, tab2 = st.tabs(["📷 SmartScan", f"🧾 {current_user_name}'s Ledger"])

    with tab1:
        render_smartscan(target_sheet=current_user_sheet, staff_mode=True, staff_label=current_user_name)

    with tab2:
        col_head, col_btn = st.columns([4, 1])
        with col_head:
            st.subheader(f"{current_user_name}'s Expense History")
        with col_btn:
            if st.button("🔄 Refresh Data", width="stretch"):
                st.cache_data.clear()
                st.rerun()

        staff_df = load_ledger(current_user_sheet)

        if staff_df.empty:
            st.info("No receipts logged under your account yet.")
        else:
            amounts_sgd = pd.to_numeric(staff_df["Amount (SGD)"], errors="coerce").fillna(0.0)
            total_logged = amounts_sgd.sum()

            is_personal = staff_df["Payment Method"].astype(str).str.contains("Personal|Reimburse", case=False, na=False)
            is_unpaid = ~staff_df["Status"].astype(str).str.contains("Reimbursed|Paid", case=False, na=False)
            pending_reimburse = amounts_sgd[is_personal & is_unpaid].sum()

            col1, col2, col3 = st.columns(3)
            col1.markdown(f'<div class="metric-card"><div class="metric-label">Total Logged (SGD)</div><div class="metric-value">${total_logged:,.2f}</div></div>', unsafe_allow_html=True)
            col2.markdown(f'<div class="metric-card"><div class="metric-label">Pending Reimbursement</div><div class="metric-value">${pending_reimburse:,.2f}</div></div>', unsafe_allow_html=True)
            col3.markdown(f'<div class="metric-card"><div class="metric-label">Total Receipts</div><div class="metric-value">{len(staff_df)}</div></div>', unsafe_allow_html=True)

            st.markdown("<br>", unsafe_allow_html=True)
            staff_df["Receipt Link"] = staff_df["Receipt Link"].fillna("").astype(str)
            st.caption("💡 **Tip:** You can edit **Category**, **Payment Method**, or **Purpose/Notes** for unapproved items below. Approved/Reimbursed rows are locked.")

            locked_cols = [
                "Date", "Merchant", "Original Currency", "Original Amount",
                "Exchange Rate", "Amount (SGD)", "GST Amt (SGD)", "GST Rate",
                "Status", "Receipt Link"
            ]

            edited_staff_df = st.data_editor(
                staff_df,
                width="stretch",
                hide_index=True,
                num_rows="fixed",
                disabled=locked_cols,
                column_config={
                    "Receipt Link": st.column_config.LinkColumn("Receipt Link", display_text="View Receipt 🔗")
                }
            )

            if st.button("💾 Save Updates"):
                # Protect rows already marked Approved/Reimbursed/Paid from edits
                final_staff_df = staff_df.copy()
                for idx in range(len(final_staff_df)):
                    row_status = str(final_staff_df.loc[idx, "Status"])
                    if not any(tag in row_status.lower() for tag in ["approved", "reimbursed", "paid"]):
                        final_staff_df.loc[idx, "Category"] = edited_staff_df.loc[idx, "Category"]
                        final_staff_df.loc[idx, "Payment Method"] = edited_staff_df.loc[idx, "Payment Method"]
                        final_staff_df.loc[idx, "Purpose/Notes"] = edited_staff_df.loc[idx, "Purpose/Notes"]

                conn.update(worksheet=current_user_sheet, data=final_staff_df)
                st.toast("✅ Your claims have been updated!", icon="✅")
                st.cache_data.clear()
                st.rerun()

else:
    # Admin View: Full access to SmartScan (Tab 1) & Cloud Ledger (Tab 1 + all Staff Tabs)
    tab1, tab2 = st.tabs(["📷 SmartScan", "📊 Cloud Ledger"])

    with tab1:
        render_smartscan(target_sheet=0, staff_mode=False)

    with tab2:
        sheet_options = {"📒 Main Ledger (Tab 1)": 0}
        for info in staff_directory.values():
            label = f"🧾 {info['name']} Claims"
            sheet_options[label] = info["sheet"]

        col_switch, col_btn = st.columns([4, 1])
        with col_switch:
            ledger_choice = st.radio(
                "Active Sheet",
                list(sheet_options.keys()),
                horizontal=True,
                label_visibility="collapsed"
            )
        with col_btn:
            if st.button("🔄 Refresh Data", width="stretch"):
                st.cache_data.clear()
                st.rerun()

        active_sheet = sheet_options[ledger_choice]
        active_df = load_ledger(active_sheet)

        col1, col2, col3 = st.columns(3)
        total_sgd = pd.to_numeric(active_df["Amount (SGD)"], errors="coerce").fillna(0.0).sum() if not active_df.empty else 0.0
        gst_sgd = pd.to_numeric(active_df["GST Amt (SGD)"], errors="coerce").fillna(0.0).sum() if not active_df.empty else 0.0
        
        col1.markdown(f'<div class="metric-card"><div class="metric-label">Total Spend (SGD)</div><div class="metric-value">${total_sgd:,.2f}</div></div>', unsafe_allow_html=True)
        col2.markdown(f'<div class="metric-card"><div class="metric-label">Claimable GST (SGD)</div><div class="metric-value">${gst_sgd:,.2f}</div></div>', unsafe_allow_html=True)
        col3.markdown(f'<div class="metric-card"><div class="metric-label">Total Receipts</div><div class="metric-value">{len(active_df)}</div></div>', unsafe_allow_html=True)
        
        st.markdown("<br>", unsafe_allow_html=True)
        
        if active_df.empty:
            st.info("No records found in this tab yet.")
        else:
            active_df["Receipt Link"] = active_df["Receipt Link"].fillna("").astype(str)
            st.caption("💡 **Tip:** Edit cells directly. To delete a row, check the box on the left and click the 'Trash' icon on the top right.")
            
            edited_ledger = st.data_editor(
                active_df, 
                width="stretch", 
                hide_index=True, 
                num_rows="dynamic",
                column_config={
                    "Receipt Link": st.column_config.LinkColumn("Receipt Link", display_text="View Receipt 🔗")
                }
            )
            
            if st.button("💾 Save Ledger Changes to Cloud"):
                conn.update(worksheet=active_sheet, data=edited_ledger)
                st.toast("✅ Master Google Sheet updated!", icon="✅")
                st.cache_data.clear()
                st.rerun()
