#!/usr/bin/env python3
"""Tests POST /api/templates/pdf on a throwaway DocuSeal container.

    python3 test/api_template_pdf.py [CONTAINER] [URL] [OUTPUT_DIR]

It makes a first user and an API key inside the container, and leaves test
templates there: never point it at a service that holds real documents.
Standard library only. OUTPUT_DIR, if given, receives the signed PDF and the
audit trail. DOCKER_CONTEXT picks the Docker context, as for any docker command.
"""
import base64
import copy
import http.client
import http.cookiejar
import json
import re
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib
from pathlib import Path

CONTAINER = sys.argv[1] if len(sys.argv) > 1 else "docuseal-b1"
URL = (sys.argv[2] if len(sys.argv) > 2 else "http://127.0.0.1:3055").rstrip("/")
OUT = Path(sys.argv[3]) if len(sys.argv) > 3 else None
RUN = uuid.uuid4().hex[:8]
MB = 1024 * 1024
failures = 0
passed = 0


def check(label, ok, detail=""):
    global failures, passed
    passed += bool(ok)
    failures += not ok
    print(("ok    " if ok else "FAIL  ") + label + ("" if ok else f"  {str(detail)[:400]}"))


# --- PDFs, with invented text ---------------------------------------------------

def make_pdf(pages, form=False, padding=0, width=612, height=792):
    objects = {1: b"<< /Type /Catalog /Pages 2 0 R%s >>" % (b" /AcroForm 5 0 R" if form else b""),
               3: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>"}
    kids = []
    if form:
        objects[5] = b"<< /Fields [6 0 R 7 0 R] /DR << /Font << /Helv 3 0 R >> >> /DA (/Helv 11 Tf 0 g) >>"
        objects[6] = (b"<< /Type /Annot /Subtype /Widget /FT /Tx /T (Project title) /Ff 2 "
                      b"/Rect [72 600 372 622] /P 10 0 R /DA (/Helv 11 Tf 0 g) >>")
        objects[7] = (b"<< /Type /Annot /Subtype /Widget /FT /Sig /T (Client signature) "
                      b"/Rect [72 400 272 450] /P 10 0 R >>")
    for number, lines in enumerate(pages):
        page, content = 10 + number * 2, 11 + number * 2
        text = b"BT /F1 12 Tf 72 720 Td 18 TL " + b" ".join(
            b"(" + re.sub(rb"([()\\])", rb"\\\1", line.encode("cp1252")) + b") '" for line in lines) + b" ET"
        objects[content] = b"<< /Length %d >>\nstream\n%s\nendstream" % (len(text), text)
        objects[page] = (b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %d %d] /Contents %d 0 R "
                         b"/Resources << /Font << /F1 3 0 R >> >>%s >>"
                         % (width, height, content, b" /Annots [6 0 R 7 0 R]" if form and number == 0 else b""))
        kids.append(b"%d 0 R" % page)
    objects[2] = b"<< /Type /Pages /Count %d /Kids [%s] >>" % (len(kids), b" ".join(kids))
    if padding:
        objects[9] = b"<< /Length %d >>\nstream\n%s\nendstream" % (padding, b"0" * padding)

    out, offsets = bytearray(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n"), {}
    for number in sorted(objects):
        offsets[number] = len(out)
        out += b"%d 0 obj\n%s\nendobj\n" % (number, objects[number])
    xref, size = len(out), max(objects) + 1
    out += b"xref\n0 %d\n0000000000 65535 f \n" % size
    for number in range(1, size):
        out += b"%010d 00000 n \n" % offsets[number] if number in offsets else b"0000000000 00000 f \n"
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (size, xref)
    return bytes(out)


PAGE_1 = ["Test agreement: a garden studio at the forest's edge", "",
          "Façade en mélèze, fenêtres côté sud, clé à la réception.",
          "The Office draws the plans. The Client reads and signs them.", "",
          "Project title:", "", "", "Agreed on:"]
PAGE_2 = ["Page 2: where to sign", "", "Größe, señal, déjà vu, œuvre, 100 €.", "", "Office:", "", "", "", "", "Client:"]
PDF = make_pdf([PAGE_1, PAGE_2])
FORM_PDF = make_pdf([["A form with its own fields"], ["Page 2, sans champs"]], form=True)


def make_png():
    """A scribble, since DocuSeal refuses an empty signature."""
    width, height = 300, 100
    rows = bytearray()
    for y in range(height):
        rows.append(0)
        for x in range(width):
            wave = 50 + 35 * (1 if (x // 30) % 2 else -1) * ((x % 30) / 15 - 1)
            rows += b"\x10\x10\x60\xff" if abs(y - wave) < 4 else b"\0\0\0\0"

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(rows))) + chunk(b"IEND", b""))


# --- Talking to the container ---------------------------------------------------

def rails(code, *stdin):
    """Runs Ruby inside the app. What it prints between two marks comes back."""
    script = "$in = STDIN.read.split(%q(\x1f)); $out = {}; " + code + "; print '<<<' + $out.to_json + '>>>'"
    done = subprocess.run(["docker", "exec", "-i", "-w", "/app", CONTAINER, "bin/rails", "runner", script],
                          input="\x1f".join(stdin), capture_output=True, text=True)
    found = re.search(r"<<<(.*)>>>", done.stdout, re.S)
    if not found:
        sys.exit(f"The Rails runner failed ({done.returncode}):\n{done.stderr[-3000:]}")
    return json.loads(found.group(1))


def http_call(method, path, body=None, headers=None, opener=None):
    request = urllib.request.Request(path if path.startswith("http") else URL + path, data=body, method=method,
                                     headers=headers or {})
    try:
        with (opener or urllib.request.build_opener()).open(request, timeout=180) as reply:
            return reply.status, reply.read(), reply
    except urllib.error.HTTPError as error:
        return error.code, error.read(), error


def api(method, path, payload=None, key=None, raw=None):
    body = raw if raw is not None else (json.dumps(payload).encode() if payload is not None else None)
    headers = {"Content-Type": "application/json"}
    if key is None:
        headers["X-Auth-Token"] = KEY
    elif key:
        headers["X-Auth-Token"] = key
    status, reply, _ = http_call(method, path, body, headers)
    try:
        return status, json.loads(reply)
    except ValueError:
        return status, {"not_json": reply[:300].decode(errors="replace")}


def show(template):
    """As GET answers now, without the links to its files: each answer signs new ones."""
    if isinstance(template, int):
        template = api("GET", f"/api/templates/{template}")[1]
    return re.sub(r'"(preview_image_)?url": "[^"]*"', "", json.dumps(template))


def make(payload, **options):
    return api("POST", "/api/templates/pdf", payload, **options)


def multipart(fields, files):
    mark = uuid.uuid4().hex
    body = b""
    for name, value in fields:
        body += f'--{mark}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
    for name, filename, kind, data in files:
        body += (f'--{mark}\r\nContent-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
                 f"Content-Type: {kind}\r\n\r\n").encode() + data + b"\r\n"
    return body + f"--{mark}--\r\n".encode(), {"Content-Type": f"multipart/form-data; boundary={mark}"}


def b64(data):
    return base64.b64encode(data).decode()


SETUP = """
account = Account.first || Account.create!(name: 'Test office', timezone: 'UTC', locale: 'en-US')
user = User.find_by(email: 'office@example.com') ||
       account.users.create!(email: 'office@example.com', first_name: 'Office', password: SecureRandom.hex)
user.update!(password: $in[0])
unless EncryptedConfig.exists?(key: EncryptedConfig::APP_URL_KEY)
  account.encrypted_configs.create!(key: EncryptedConfig::APP_URL_KEY, value: $in[1])
  account.encrypted_configs.create!(key: EncryptedConfig::ESIGN_CERTS_KEY,
                                    value: GenerateCertificate.call.transform_values(&:to_pem))
end
gone = User.find_by(email: 'former@example.com') ||
       account.users.create!(email: 'former@example.com', first_name: 'Former', password: SecureRandom.hex,
                             archived_at: Time.current)
locked = HexaPDF::Document.new(io: StringIO.new(Base64.decode64($in[2])))
make = lambda do |password|
  locked.encrypt(user_password: password, owner_password: 'owner')
  io = StringIO.new
  locked.write(io)
  Base64.strict_encode64(io.string)
end
$out = { key: user.access_token.token, former_key: gone.access_token.token,
         encrypted: make.call('secret'), owner_only: make.call('') }
"""

COUNTS = """
$out = { templates: Template.count, folders: TemplateFolder.count, blobs: ActiveStorage::Blob.count,
         attachments: ActiveStorage::Attachment.count,
         files: Dir.glob("#{ActiveStorage::Blob.service.root}/**/*").count { |e| File.file?(e) } }
"""

# In-process, since neither state can be reached from outside: DocuSeal's open-source
# edition has one role, which may do everything, and a checked PDF does not fail later.
FORCED = """
call = lambda do
  app = ActionDispatch::Integration::Session.new(Rails.application)
  app.host = '127.0.0.1'
  app.post('/api/templates/pdf', params: $in[0],
           headers: { 'X-Auth-Token' => $in[1], 'Content-Type' => 'application/json' })
  [app.response.status, app.response.body]
end
Templates::ProcessDocument.singleton_class.prepend(Module.new do
  def call(...) = super.tap { raise 'forced' if $fail }
end)
$fail = true
$out[:failed] = call.call
$fail = false
Ability.prepend(Module.new do
  def initialize(user)
    super
    cannot :create, Template
  end
end)
$out[:forbidden] = call.call
"""

password = uuid.uuid4().hex
setup = rails(SETUP, password, URL, b64(PDF))
KEY = setup["key"]

# --- A PDF becomes a template ---------------------------------------------------

print(f"\nA PDF becomes a template ({URL}, run {RUN})")
OFFICE, CLIENT = str(uuid.uuid4()), str(uuid.uuid4())
AREAS = {
    "Project title": {"page": 0, "x": 0.29, "y": 0.205, "w": 0.45, "h": 0.028},
    "Agreed on": {"page": 0, "x": 0.29, "y": 0.273, "w": 0.2, "h": 0.028},
    "Office signature": {"page": 1, "x": 0.24, "y": 0.165, "w": 0.3, "h": 0.07},
    "Client signature": {"page": 1, "x": 0.24, "y": 0.28, "w": 0.3, "h": 0.07},
}
BODY = {
    "name": f"Garden studio, façade {RUN}",
    "folder_name": f"Agreements {RUN}",
    "external_id": f"agreement-{RUN}-v1",
    "file": b64(PDF),
    "submitters": [{"name": "Office", "uuid": OFFICE}, {"name": "Client", "uuid": CLIENT}],
    "fields": [
        {"name": "Project title", "type": "text", "required": True, "submitter_uuid": OFFICE,
         "areas": [AREAS["Project title"]]},
        {"name": "Agreed on", "type": "date", "required": True, "submitter_uuid": CLIENT,
         "areas": [AREAS["Agreed on"]]},
        {"name": "Office signature", "type": "signature", "required": True, "submitter_uuid": OFFICE,
         "areas": [AREAS["Office signature"]]},
        {"name": "Client signature", "type": "signature", "required": True, "submitter_uuid": CLIENT,
         "areas": [AREAS["Client signature"]]},
    ],
}


def variant(**changes):
    body = copy.deepcopy(BODY)
    body.pop("external_id")
    body.update(changes)
    return {key: value for key, value in body.items() if value is not None}


def without_attachment(field):
    return [{key: value for key, value in area.items() if key != "attachment_uuid"} for area in field["areas"]]


status, template = make(BODY)
check("a new template answers 201", status == 201, template)
if status != 201:
    sys.exit(1)
check("name, folder and reference are kept",
      (template["name"], template["folder_name"], template["external_id"], template["archived_at"])
      == (BODY["name"], BODY["folder_name"], BODY["external_id"], None), template)
check("both signers are there", [s["name"] for s in template["submitters"]] == ["Office", "Client"])
check("each field is on its place, for its signer",
      {f["name"]: (without_attachment(f), f["submitter_uuid"]) for f in template["fields"]}
      == {f["name"]: (f["areas"], f["submitter_uuid"]) for f in BODY["fields"]}, template["fields"])
check("the fields point at the new document",
      {a["attachment_uuid"] for f in template["fields"] for a in f["areas"]} == {template["documents"][0]["uuid"]})
status, stored, _ = http_call("GET", template["documents"][0]["url"])
check("the stored PDF is the one sent", stored == PDF, status)
status, preview, _ = http_call("GET", template["documents"][0]["preview_image_url"])
check("page 1 has a preview", status == 200 and preview.startswith(b"\x89PNG"), status)
status, put = api("PUT", f"/api/templates/{template['id']}",
                  {"submitters": template["submitters"], "fields": template["fields"]})
after_put = api("GET", f"/api/templates/{template['id']}")[1]
check("PUT /api/templates/:id takes the same fields back",
      status == 200 and after_put["fields"] == template["fields"], put)
template = after_put

# --- Same reference -------------------------------------------------------------

print("\nSame reference")
status, again = make(BODY)
check("the same request answers 200 with the same template", (status, show(again)) == (200, show(template)), again)
status, again = make({**BODY, "name": "Another name", "folder_name": f"Never made {RUN}"})
check("another name or folder changes nothing", (status, show(again)) == (200, show(template)), again)
other = copy.deepcopy(BODY)
other["fields"][0]["areas"][0]["x"] = 0.3
status, conflict = make(other)
check("other fields are refused with 409", status == 409 and str(template["id"]) in conflict.get("error", ""), conflict)
status, conflict = make({**BODY, "file": b64(make_pdf([PAGE_1, PAGE_2 + ["One more line"]]))})
check("another PDF is refused with 409", status == 409, conflict)
check("the template is unchanged", show(template["id"]) == show(template))

# --- Signing --------------------------------------------------------------------

print("\nA submission is signed to completion")
status, signers = api("POST", "/api/submissions", {
    "template_id": template["id"], "send_email": False, "order": "preserved",
    "submitters": [{"role": "Office", "email": "office@example.com"}, {"role": "Client", "email": "client@example.com"}]})
check("the submission is created", status == 200 and len(signers) == 2, signers)


def sign(signer, values):
    """What the signing page does, by its own addresses."""
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    page = http_call("GET", f"/s/{signer['slug']}", opener=opener)[1].decode()
    token = re.search(r'name="csrf-token" content="([^"]+)"', page)
    fields = [f for f in template["fields"] if f["submitter_uuid"] == signer_uuid(signer)]
    credit = "docuseal" in page.lower()
    for field in fields:
        value = values.get(field["type"])
        if field["type"] == "signature":
            body, headers = multipart([("submitter_slug", signer["slug"]), ("name", "attachments"),
                                       ("type", "signature")], [("file", "signature.png", "image/png", make_png())])
            status, reply, _ = http_call("POST", "/api/attachments", body, headers, opener)
            if status != 200:
                return status, reply, credit
            value = json.loads(reply)["uuid"]
        form = {"_method": "put", f"values[{field['uuid']}]": value}
        if field is fields[-1]:
            form["completed"] = "true"
        if token:
            form["authenticity_token"] = token.group(1)
        status, reply, _ = http_call("POST", f"/s/{signer['slug']}", urllib.parse.urlencode(form).encode(),
                                     {"Content-Type": "application/x-www-form-urlencoded"}, opener)
        if status != 200:
            return status, reply, credit
    return status, reply, credit


def signer_uuid(signer):
    return next(s["uuid"] for s in template["submitters"] if s["name"] == signer["role"])


TITLE = "Cabane près du chêne"
for signer in signers:
    status, reply, credit = sign(signer, {"text": TITLE, "date": "2026-05-14"})
    check(f"{signer['role']} signs", status == 200, (status, reply[:300]))
    check(f"{signer['role']}'s page credits DocuSeal", credit)

submission = {}
for _ in range(60):
    submission = api("GET", f"/api/submissions/{signers[0]['submission_id']}")[1]
    if submission.get("status") == "completed" and submission.get("audit_log_url") and submission.get("documents"):
        break
    time.sleep(1)
check("the submission is completed", submission.get("status") == "completed", submission)
signed = http_call("GET", submission["documents"][0]["url"])[1]
audit = http_call("GET", submission["audit_log_url"])[1]
check("there is a signed PDF", signed.startswith(b"%PDF") and b"/ByteRange" in signed and signed != PDF)
check("there is an audit trail", audit.startswith(b"%PDF"))
verified = api("POST", "/api/tools/verify", {"file": b64(signed)})[1]
check("DocuSeal verifies its own signature", verified.get("checksum_status") == "verified"
      and len(verified.get("signatures", [])) >= 1, verified)
if OUT:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "signed.pdf").write_bytes(signed)
    (OUT / "audit.pdf").write_bytes(audit)

where = rails("""
Pdfium::Document.open_bytes(Base64.decode64($in[0])) do |doc|
  nodes = doc.get_page(0).text_nodes.reject { |e| e.content.strip.empty? }
  start = nodes.map(&:content).join.index($in[1].delete(' '))
  found = nodes[start.to_i, $in[1].delete(' ').size]
  ratio = doc.get_page(0).width / doc.get_page(0).height
  $out = { found: !start.nil?, x: found.map(&:x).min, y: found.map(&:y).min,
           endx: found.map(&:endx).max, endy: found.map(&:endy).max, ratio: ratio }
end
""", b64(signed), TITLE)
box = AREAS["Project title"]
tops = [(where["y"], where["endy"]), (where["y"] * where["ratio"], where["endy"] * where["ratio"])]
check("the typed title, accents included, sits in its field",
      where["found"] and box["x"] - 0.01 <= where["x"] and where["endx"] <= box["x"] + box["w"] + 0.01
      and any(box["y"] - 0.01 <= top and end <= box["y"] + box["h"] + 0.01 for top, end in tops), where)
status, conflict = make(other)
check("with a submission, other content is still refused", status == 409, conflict)
check("and the template is still unchanged", show(template["id"]) == show(template))

# --- Two at once ----------------------------------------------------------------

print("\nSeveral at once")


def at_once(bodies):
    replies = [None] * len(bodies)
    gate = threading.Barrier(len(bodies))

    def run(index):
        gate.wait()
        replies[index] = make(bodies[index])
    threads = [threading.Thread(target=run, args=(index,)) for index in range(len(bodies))]
    [thread.start() for thread in threads]
    [thread.join() for thread in threads]
    return replies


for count in (2, 5):
    twin = {**BODY, "external_id": f"twin-{RUN}-{count}", "folder_name": f"Twins {RUN} {count}"}
    replies = at_once([twin] * count)
    check(f"{count} identical requests make one template",
          sorted(r[0] for r in replies) == [200] * (count - 1) + [201] and len({r[1].get("id") for r in replies}) == 1,
          [(r[0], r[1].get("id"), r[1].get("error")) for r in replies])
    listed = api("GET", f"/api/templates?external_id=twin-{RUN}-{count}")[1]["data"]
    check("the list shows one", len(listed) == 1, listed)
    folders = rails("$out = TemplateFolder.where(name: $in[0]).count", twin["folder_name"])
    check("in one folder", folders == 1, folders)
replies = at_once([{**BODY, "external_id": f"rival-{RUN}"}, {**other, "external_id": f"rival-{RUN}"}])
check("two different requests with one reference: one made, one refused",
      sorted(r[0] for r in replies) == [201, 409], replies)

# --- A PDF's own form fields, and the web upload --------------------------------

print("\nThe web upload")
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))


def csrf(path):
    page = http_call("GET", path, opener=opener)[1].decode()
    return re.search(r'name="csrf-token" content="([^"]+)"', page).group(1)


status, _, reply = http_call("POST", "/sign_in", urllib.parse.urlencode({
    "authenticity_token": csrf("/sign_in"), "user[email]": "office@example.com", "user[password]": password}).encode(),
    {"Content-Type": "application/x-www-form-urlencoded"}, opener)
check("the user signs in", status == 200 and "sign_in" not in reply.url, (status, reply.url))
body, headers = multipart([("authenticity_token", csrf("/"))],
                          [("files[]", "Web form.pdf", "application/pdf", FORM_PDF)])
status, _, reply = http_call("POST", "/templates_upload", body, headers, opener)
found = re.search(r"/templates/(\d+)/edit", reply.url)
check("the web upload makes a template and opens the editor", status == 200 and found, (status, reply.url))
web = api("GET", f"/api/templates/{found.group(1)}")[1]
status, own = make({"name": "Web form", "file": b64(FORM_PDF)})
check("by API, a PDF's own fields are picked up", status == 201 and len(own["fields"]) == 2, own)


def shape(item):
    uuids = {}
    text = re.sub(r"\h{8}-\h{4}-\h{4}-\h{4}-\h{12}".replace(r"\h", "[0-9a-f]"),
                  lambda m: uuids.setdefault(m[0], f"uuid{len(uuids)}"),
                  json.dumps([item[key] for key in ("submitters", "schema", "fields")]))
    return json.loads(text)


check("they are the ones the web upload finds", shape(web) == shape(own), (shape(web), shape(own)))
status, two = make({"name": "Two roles", "roles": ["Office", "Client"], "file": b64(FORM_PDF)})
check("roles alone name the signers", status == 201 and [s["name"] for s in two["submitters"]] == ["Office", "Client"], two)
status, plain = make({"name": "Plain", "file": b64(PDF)})
check("no fields and none in the PDF is fine", status == 201 and plain["fields"] == [], plain)
status, big = make({"name": "Large", "file": b64(make_pdf([PAGE_1, PAGE_2], form=True, padding=19 * MB))})
check("19 MB is accepted, with the PDF's own fields", status == 201 and len(big["fields"]) == 2, big.get("error"))
status, again = make({"name": "No reference", "file": b64(PDF)})
check("without a reference, each request makes a template", status == 201 and again["id"] != plain["id"])

# --- Refusals -------------------------------------------------------------------

print("\nRefusals")
before = rails(COUNTS)


def refused(label, expected, reply, words=""):
    status, body = reply
    error = body.get("error") if isinstance(body, dict) else None
    check(f"{label}: {expected}", status == expected and isinstance(error, str) and words.lower() in error.lower(),
          (status, body))


def field(**changes):
    return variant(folder_name=f"Never made {RUN}", fields=[{**copy.deepcopy(BODY["fields"][0]), **changes}])


def area(**changes):
    return field(areas=[{**AREAS["Project title"], **changes}])


NEW = f"Never made {RUN}"
refused("no key", 401, make(variant(), key=""))
refused("a wrong key", 401, make(variant(), key="wrong"))
refused("the key of a removed user", 401, make(variant(), key=setup["former_key"]))
refused("no name", 422, make(variant(name=None)), "name")
refused("a name that is not text", 422, make(variant(name=["a"])), "name")
refused("no file", 422, make(variant(file=None)), "file")
refused("not base64", 422, make(variant(file="https://example.com/a.pdf")), "base64")
for key in ("url", "document_url", "file_url"):
    refused(f"a {key}", 422, make(variant(**{key: "https://example.com/a.pdf", "folder_name": NEW})), key)
refused("an unknown parameter", 422, make(variant(html="<p>Hello</p>")), "html")
refused("an image", 422, make(variant(file=b64(make_png()))), "not a PDF")
refused("a text file called PDF", 422, make(variant(file=b64(b"Agreement, not a PDF"))), "not a PDF")
refused("a zip", 422, make(variant(file=b64(b"PK\x03\x04" + b"\0" * 100))), "not a PDF")
refused("an encrypted PDF", 422, make(variant(file=setup["encrypted"], folder_name=NEW)), "encrypted")
refused("a PDF locked by its owner", 422, make(variant(file=setup["owner_only"], folder_name=NEW)), "encrypted")
refused("a PDF cut short", 422, make(variant(file=b64(PDF[:-700]), folder_name=NEW)), "broken")
refused("a PDF header, then noise", 422,
        make(variant(file=b64(b"%PDF-1.7\n" + b"\x01\x02noise" * 400 + b"\n%%EOF"), folder_name=NEW)), "broken")
refused("a PDF with no pages", 422, make(variant(file=b64(make_pdf([])), folder_name=NEW)), "no pages")
refused("a page like a till receipt", 422, make(variant(file=b64(make_pdf([["x"]], width=50, height=5000)))), "too long")
refused("a PDF of 21 MB", 413, make(variant(file=b64(make_pdf([PAGE_1], padding=21 * MB)))), "20 MB")
refused("a body of 40 MB", 413, make(None, raw=b"{" + b" " * (40 * MB)), "20 MB")
refused("fields that are not a list", 422, make(variant(fields={"a": 1})), "fields")
refused("a field that is not an object", 422, make(variant(fields=["text"])), "fields")
refused("an unknown field type", 422, make(field(type="telepathy")), "type")
refused("a paid field type", 422, make(field(type="payment")), "type")
refused("an unknown key in a field", 422, make(field(url="https://example.com")), "fields[0].url")
refused("a field for nobody", 422, make(field(submitter_uuid=str(uuid.uuid4()))), "submitter_uuid")
refused("two signers, a field for neither", 422, make(field(submitter_uuid=None)), "submitter_uuid")
refused("required that is not true or false", 422, make(field(required="maybe")), "required")
refused("a field on page 3 of 2", 422, make(area(page=2)), "page")
refused("a field without a page", 422, make(area(page=None)), "page")
refused("a field off the page", 422, make(area(x=0.8)), "on the page")
refused("a place in points", 422, make(area(x=72, y=500)), "on the page")
refused("a place in words", 422, make(area(x="left")), "on the page")
refused("a choice without options", 422, make(field(type="select")), "options")
refused("the same field uuid twice", 422,
        make(variant(fields=[{**f, "uuid": OFFICE} for f in BODY["fields"][:2]])), "unique")
refused("the same signer twice", 422, make(variant(fields=None, submitters=None, roles=["Client", "Client"])), "unique")
refused("roles and submitters together", 422, make(variant(roles=["Client"])), "not both")
refused("broken JSON", 422, make(None, raw=b'{"name": '), "JSON")
refused("a JSON list", 422, make(None, raw=b"[1]"), "unknown")
body, headers = multipart([("name", "Form")], [("file", "a.pdf", "application/pdf", PDF)])
status, reply, _ = http_call("POST", "/api/templates/pdf", body, {**headers, "X-Auth-Token": KEY})
refused("a multipart form", 422, (status, json.loads(reply)), "JSON")

connection = http.client.HTTPConnection(urllib.parse.urlparse(URL).netloc, timeout=120)
connection.request("POST", "/api/templates/pdf", body=(b" " * MB for _ in range(40)), encode_chunked=True,
                   headers={"X-Auth-Token": KEY, "Content-Type": "application/json", "Transfer-Encoding": "chunked"})
reply = connection.getresponse()
refused("40 MB without saying so first", 413, (reply.status, json.loads(reply.read())), "20 MB")

forced = rails(FORCED, json.dumps(variant(folder_name=NEW)), KEY)
refused("a user without the right to make templates", 403, (forced["forbidden"][0], json.loads(forced["forbidden"][1])))
check("a failure halfway answers 500 in JSON",
      forced["failed"][0] == 500 and json.loads(forced["failed"][1]) == {"status": 500}, forced["failed"])
after = rails(COUNTS)
check("nothing is left behind: templates, folders, attachments, files", before == after, (before, after))
check("the template from the web upload is unchanged", show(web["id"]) == show(web))

print(f"\n{passed} passed, {failures} failed")
sys.exit(1 if failures else 0)
