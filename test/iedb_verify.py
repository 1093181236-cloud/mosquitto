#!/usr/bin/env python3
"""End-to-end verification for TSRANGEQUERY and aggregation timestamp alignment.

Runs against a built mosquitto tree. Typical usage inside the local docker
build environment (see CLAUDE.md):

    docker run --platform linux/amd64 --rm -v /tmp/mosq-src:/src \
        -v $PWD/test/iedb_verify.py:/verify.py -w /src \
        mosq-build:20.04 python3 /verify.py

The script:
1. Starts the broker with the iedb plugin.
2. Publishes 8 samples via MQTT (/edge/property/gw001/post) using the
   plugin's HMAC-SHA256 auth scheme.
3. TSAGGQUERY: asserts output Timestamps are aligned to the bucket boundary
   (multiples of 300s) and the averages are exact.
4. TSRANGEQUERY: asserts accumulated in-range time is exactly 320s.
5. CSV upload (UPLOAD/tsdata): asserts LF and CRLF CSVs are both inserted
   and queryable, and that an empty CSV is not reported as a success.
"""
import subprocess, time, json, hashlib, hmac, urllib.request, os, sys

SRC = os.environ.get("SRC", "/src")
BASE = 1756800000  # epoch seconds, divisible by 300 (5-min boundary)

def fail(msg):
    print("FAIL:", msg)
    sys.exit(1)

def ok(msg):
    print("OK:", msg)

# ---------- 1. broker ----------
conf = "/tmp/verify.conf"
with open(conf, "w") as f:
    f.write("user root\n"
            "listener 1883\n"
            "allow_anonymous true\n"
            "plugin %s/plugins/iedb/iedb.so\n"
            "plugin_opt_iedb_dir /tmp/iedbdata\n"
            "plugin_opt_iedb_retention_hours 72000\n"
            "listener 8080\n"
            "protocol websockets\n"
            "http_dir /tmp/www\n" % SRC)
os.makedirs("/tmp/iedbdata", exist_ok=True)
os.makedirs("/tmp/www", exist_ok=True)
os.chmod("/tmp/iedbdata", 0o777)

env = dict(os.environ)
env["LD_LIBRARY_PATH"] = SRC + "/lib"
broker = subprocess.Popen([SRC + "/src/mosquitto", "-c", conf],
                          env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
time.sleep(3)
if broker.poll() is not None:
    fail("broker exited at startup")
ok("broker started with iedb plugin")

# ---------- 2. HMAC credentials (mirror of auth.c check_hmac_sha256) ----------
uname_part = "gw001"       # gateway sn part of the MQTT username
un = "abcde"               # username after '|' - must be same length as the sn part
clientid = uname_part + "|" + "x" * 45 + "9876543210"
username = uname_part + "|" + un
id_len = len(uname_part)
ts_len = len(clientid) - id_len - 47
if ts_len < 0:
    ts_part = clientid[id_len + 46:]
else:
    ts_part = clientid[id_len + 46: id_len + 46 + ts_len]
msg = ("clientId" + uname_part + "devicename" + un +
       "productkey" + un + "timestamp" + ts_part)
secret = hashlib.md5((un + "Luomi@4321").encode()).hexdigest().upper()
password = hmac.new(secret.encode(), msg.encode(), hashlib.sha256).hexdigest()
ok("hmac password computed (len=%d)" % len(password))

# ---------- 3. ingest 8 samples over two 5-minute buckets ----------
# bucket1 = [BASE, BASE+300): offsets 60..240 (4 samples, avg 25)
# bucket2 = [BASE+300, BASE+600): offsets 320..440 (3 samples, avg 60)
# offset 620 is the first sample of bucket3, triggers finalize of bucket2
samples = [(60, 10), (120, 20), (180, 30), (240, 40),
           (320, 50), (380, 60), (440, 70), (620, 80)]
pub = SRC + "/client/mosquitto_pub"
for off, val in samples:
    payload = json.dumps([{"dn": "sensor1", "time": BASE + off,
                           "properties": {"temp": val}}])
    r = subprocess.run([pub, "-h", "127.0.0.1", "-i", clientid,
                        "-u", username, "-P", password,
                        "-t", "/edge/property/gw001/post", "-m", payload],
                       env=env, capture_output=True, timeout=10)
    if r.returncode != 0:
        fail("publish offset %d failed: %s" % (off, r.stderr.decode(errors="replace")))
    time.sleep(0.1)
ok("8 samples published via MQTT")

# a password matching only the first 32 hex chars of the HMAC must be rejected
bad_pw = password[:32] + ("0" * 32 if password[32:] != "0" * 32 else "1" * 32)
r = subprocess.run([pub, "-h", "127.0.0.1", "-i", clientid,
                    "-u", username, "-P", bad_pw,
                    "-t", "/edge/property/gw001/post",
                    "-m", json.dumps([{"dn": "sensor1", "time": BASE + 700,
                                       "properties": {"temp": 99}}])],
                   env=env, capture_output=True, timeout=10)
if r.returncode == 0:
    fail("HMAC check accepted a password with only the first 32 hex chars correct")
ok("HMAC check verifies the full 64 hex chars")

# ---------- 4. TSAGGQUERY: boundary-aligned timestamps + exact averages ----------
url = "http://127.0.0.1:8080/TSAGGQUERY/%d/%d/sensor1/avg(temp,300,300)" % (BASE, BASE + 700)
body = json.loads(urllib.request.urlopen(url, timeout=10).read())
rows = body.get("sensor1")
if not rows:
    fail("TSAGGQUERY returned no rows: %s" % body)
timestamps = [row["Timestamp"] for row in rows]
for ts in timestamps:
    if ts % 300 != 0:
        fail("timestamp %d not aligned to 300s boundary (old anchor-at-first-sample bug?)" % ts)
if timestamps != [BASE, BASE + 300]:
    fail("expected bucket timestamps [%d, %d], got %s" % (BASE, BASE + 300, timestamps))
avgs = [row["Fields"]["avg(temp,300,300)"] for row in rows]
if abs(avgs[0] - 25.0) > 0.001 or abs(avgs[1] - 60.0) > 0.001:
    fail("expected avgs [25, 60], got %s" % avgs)
ok("TSAGGQUERY aligned: timestamps=%s avgs=%s" % (timestamps, avgs))

# ---------- 5. TSRANGEQUERY: in-range duration ----------
# values: 10,20,30,40,50,60,70,80 at +60..+620; range [15,65]
# in-range from +120 (20) through +380 (60); leaves range at +440 (70)
# expected accumulated time = 440-120 = 320 s
url = "http://127.0.0.1:8080/TSRANGEQUERY/%d/%d/15/65/sensor1/" % (BASE, BASE + 700)
body = json.loads(urllib.request.urlopen(url, timeout=10).read())
dev = body.get("sensor1")
if not dev:
    fail("TSRANGEQUERY returned no device data: %s" % body)
got = dev.get("temp")
if got != 320:
    fail("expected in-range time 320s, got %s" % got)
ok("TSRANGEQUERY in-range time: %ss" % got)

# ---------- 6. CSV upload (UPLOAD/tsdata): line-ending agnostic ----------
def upload_csv(dev, text):
    boundary = "----iedbverifyboundary"
    body = ("--%s\r\n"
            "Content-Disposition: form-data; name=\"content\"; filename=\"d.csv\"\r\n"
            "Content-Type: text/csv\r\n\r\n"
            "%s\r\n"
            "--%s--\r\n" % (boundary, text, boundary)).encode()
    req = urllib.request.Request("http://127.0.0.1:8080/UPLOAD/tsdata/" + dev,
                                 data=body, method="POST")
    req.add_header("Content-Type", "multipart/form-data; boundary=" + boundary)
    return json.loads(urllib.request.urlopen(req, timeout=10).read())

def csv_rows(eol):
    lines = ["ts,f1,f2"]
    for i in range(3):
        lines.append("%d,%d,kk%d" % (BASE + 700 + i * 10, 1 + i, i))
    return eol.join(lines) + eol

for tag, eol in (("lf", "\n"), ("crlf", "\r\n")):
    dev = "csv_" + tag
    resp = upload_csv(dev, csv_rows(eol))
    if resp.get(dev) != "Upload successfully!":
        fail("CSV upload (%s) unexpected response: %s" % (tag, resp))
    url = "http://127.0.0.1:8080/TSQUERY/%d/%d/%s" % (BASE + 600, BASE + 900, dev)
    body = json.loads(urllib.request.urlopen(url, timeout=10).read())
    rows = body.get(dev) or []
    if len(rows) != 3:
        fail("CSV upload (%s line endings) returned %d rows, expected 3: %s"
             % (tag, len(rows), body))
    if rows[0]["Timestamp"] != BASE + 700 or rows[0]["Fields"].get("f1") != 1:
        fail("CSV upload (%s) wrong first row: %s" % (tag, rows[0]))
    ok("CSV upload with %s line endings queryable (%d rows)" % (tag, len(rows)))

# COUNT / FILTER_FIRST_NONE are global options and must work after the device name too
dev = "csv_lf"
for suffix in ("COUNT/10", "FILTER_FIRST_NONE"):
    url = "http://127.0.0.1:8080/TSQUERY/%d/%d/%s/%s" % (BASE + 600, BASE + 900, dev, suffix)
    body = json.loads(urllib.request.urlopen(url, timeout=10).read())
    rows = body.get(dev) or []
    if len(rows) != 3:
        fail("TSQUERY with trailing %s returned %d rows, expected 3: %s"
             % (suffix, len(rows), body))
ok("TSQUERY COUNT/FILTER_FIRST_NONE accepted after device name")

# empty path segments (a double slash, e.g. COUNT/10//device) must be ignored
url = "http://127.0.0.1:8080/TSQUERY/%d/%d/COUNT/10//%s" % (BASE + 600, BASE + 900, dev)
body = json.loads(urllib.request.urlopen(url, timeout=10).read())
rows = body.get(dev) or []
if len(rows) != 3:
    fail("TSQUERY with double slash returned %d rows, expected 3: %s" % (len(rows), body))
ok("TSQUERY tolerates empty path segments (//)")

# overlapping blocks: a realtime block spanning an uploaded CSV row must still
# come back in timestamp order (COUNT must trim by time, not by block order)
dev = "csv_overlap"
for off, val in ((1000, 11), (2000, 22)):
    payload = json.dumps([{"dn": dev, "time": BASE + off,
                           "properties": {"f1": val}}])
    r = subprocess.run([pub, "-h", "127.0.0.1", "-i", clientid,
                        "-u", username, "-P", password,
                        "-t", "/edge/property/gw001/post", "-m", payload],
                       env=env, capture_output=True, timeout=10)
    if r.returncode != 0:
        fail("publish %s failed: %s" % (dev, r.stderr.decode(errors="replace")))
    time.sleep(0.1)
resp = upload_csv(dev, "ts,f1\n%d,15\n" % (BASE + 1500))
if resp.get(dev) != "Upload successfully!":
    fail("upload (%s) unexpected response: %s" % (dev, resp))
url = "http://127.0.0.1:8080/TSQUERY/%d/%d/%s" % (BASE + 900, BASE + 2100, dev)
rows = json.loads(urllib.request.urlopen(url, timeout=10).read()).get(dev) or []
got = [row["Timestamp"] for row in rows]
if got != [BASE + 1000, BASE + 1500, BASE + 2000]:
    fail("overlapping-block TSQUERY wrong order: %s" % got)
url = "http://127.0.0.1:8080/TSREVQUERY/%d/%d/%s" % (BASE + 2100, BASE + 900, dev)
rows = json.loads(urllib.request.urlopen(url, timeout=10).read()).get(dev) or []
got = [row["Timestamp"] for row in rows]
if got != [BASE + 2000, BASE + 1500, BASE + 1000]:
    fail("overlapping-block TSREVQUERY wrong order: %s" % got)
ok("TSQUERY/TSREVQUERY merge overlapping blocks in timestamp order")

# a CSV with no data rows must not report success
dev = "csv_empty"
resp = upload_csv(dev, "ts,f1,f2\n")
if resp.get(dev) == "Upload successfully!":
    fail("empty CSV upload should not report success: %s" % resp)
ok("empty CSV upload rejected: %s" % resp.get(dev))

# TSDIFFQUERY: each period uses its own earliest sample as the "0点" start value
# (no sample at 0点 -> nearest sample inside the period); empty periods skipped
dev = "csv_diff"
rows_csv = ["ts,f1"]
for off, val in ((60, 10), (240, 100), (360, 105), (540, 200), (840, 300)):
    rows_csv.append("%d,%d" % (BASE + off, val))
resp = upload_csv(dev, "\r\n".join(rows_csv) + "\r\n")
if resp.get(dev) != "Upload successfully!":
    fail("upload (%s) unexpected response: %s" % (dev, resp))
url = "http://127.0.0.1:8080/TSDIFFQUERY/5/%d/%d/%s/f1" % (BASE, BASE + 1200, dev)
rows = json.loads(urllib.request.urlopen(url, timeout=10).read()).get(dev) or []
got = [r["f1"] for r in rows]
if got != [90, 95, 0]:
    fail("TSDIFFQUERY per-period start value unexpected: %s" % got)
stamps = [r["timestamp"] for r in rows]
if stamps != [BASE + 300, BASE + 600, BASE + 900]:
    fail("TSDIFFQUERY timestamps unexpected: %s" % stamps)
ok("TSDIFFQUERY uses in-period earliest sample as period start: %s" % got)

# a sample exactly at the period start is used as the start value
dev = "csv_diff2"
rows_csv = ["ts,f1"]
for off, val in ((60, 10), (240, 100), (360, 105), (540, 200), (600, 205), (840, 300)):
    rows_csv.append("%d,%d" % (BASE + off, val))
resp = upload_csv(dev, "\r\n".join(rows_csv) + "\r\n")
url = "http://127.0.0.1:8080/TSDIFFQUERY/5/%d/%d/%s/f1" % (BASE, BASE + 900, dev)
rows = json.loads(urllib.request.urlopen(url, timeout=10).read()).get(dev) or []
got = [r["f1"] for r in rows]
if got != [90, 100, 95]:
    fail("TSDIFFQUERY with period-start sample unexpected: %s" % got)
ok("TSDIFFQUERY uses sample at period start when present: %s" % got)

# TSDIFFQUERY all-fields form (no field names given): each field must keep its own name
dev = "csv_diff_all"
resp = upload_csv(dev, "ts,f1,f2\n%d,5,7\n%d,9,1\n" % (BASE, BASE + 300))
if resp.get(dev) != "Upload successfully!":
    fail("upload (%s) unexpected response: %s" % (dev, resp))
url = "http://127.0.0.1:8080/TSDIFFQUERY/5/%d/%d/%s" % (BASE, BASE + 300, dev)
rows = json.loads(urllib.request.urlopen(url, timeout=10).read()).get(dev) or []
if not rows or rows[0].get("f1") != 4 or rows[0].get("f2") != -6:
    fail("TSDIFFQUERY all-fields form field names wrong: %s" % rows)
ok("TSDIFFQUERY all-fields form keeps distinct field names: %s" % rows[0])

# ---------- 7. review regressions (crashes / SQL / auth / validation) ----------
import sqlite3

def http_get(path):
    try:
        r = urllib.request.urlopen("http://127.0.0.1:8080" + path, timeout=10)
        return r.status, r.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")

def http_post(path, content):
    boundary = "----iedbverifyboundary"
    body = ("--%s\r\n"
            "Content-Disposition: form-data; name=\"content\"\r\n\r\n"
            "%s\r\n"
            "--%s--\r\n" % (boundary, content, boundary)).encode()
    req = urllib.request.Request("http://127.0.0.1:8080" + path,
                                 data=body, method="POST")
    req.add_header("Content-Type", "multipart/form-data; boundary=" + boundary)
    try:
        r = urllib.request.urlopen(req, timeout=10)
        return r.status, r.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")

def sqlite_rows(query):
    db = sqlite3.connect("/tmp/iedbdata/iedb.db")
    try:
        return db.execute(query).fetchall()
    finally:
        db.close()

# TSFLQUERY with a field that doesn't exist on the device (empty field list)
status, body = http_get("/TSFLQUERY/%d/%d/csv_lf/nofield" % (BASE + 600, BASE + 900))
if status != 200:
    fail("TSFLQUERY with unknown field returned %s: %s" % (status, body))
if broker.poll() is not None:
    fail("broker died on TSFLQUERY with unknown field")
ok("TSFLQUERY unknown field returns an empty result without crashing")

# TSAGGQUERY with an over-long aggregate token (was a stack buffer overflow)
status, body = http_get("/TSAGGQUERY/%d/%d/csv_lf/%s"
                        % (BASE + 600, BASE + 900, "x" * 300 + "(f1,60,60)"))
if status != 200 or broker.poll() is not None:
    fail("TSAGGQUERY over-long aggregate token failed: %s %s" % (status, body))
ok("TSAGGQUERY over-long aggregate name is rejected safely")

# CSV row with more columns than the header (was a heap out-of-bounds read)
resp = upload_csv("csv_extra_cols", "ts,f1\n%d,1,2,3,4,5,6,7,8,9,10\n" % (BASE + 700))
if resp.get("csv_extra_cols") != "Upload successfully!":
    fail("CSV with extra columns unexpected response: %s" % resp)
url = "http://127.0.0.1:8080/TSQUERY/%d/%d/csv_extra_cols" % (BASE + 600, BASE + 900)
rows = json.loads(urllib.request.urlopen(url, timeout=10).read()).get("csv_extra_cols") or []
if len(rows) != 1 or rows[0]["Fields"].get("f1") != 1:
    fail("CSV with extra columns produced wrong rows: %s" % rows)
if broker.poll() is not None:
    fail("broker died on CSV row with extra columns")
ok("CSV row with more columns than the header is truncated safely")

# TSADDRULE / TSDELRULE must persist to / delete from the rule table
http_get("/TSADDRULE/csv_lf/avg(f1,60,60)")
if ("csv_lf", "avg(f1,60,60)") not in sqlite_rows("SELECT dname, func FROM rule"):
    fail("TSADDRULE did not persist the rule")
http_get("/TSDELRULE/csv_lf/avg(f1,60,60)")
if ("csv_lf", "avg(f1,60,60)") in sqlite_rows("SELECT dname, func FROM rule"):
    fail("TSDELRULE did not delete the rule")
ok("TSADDRULE/TSDELRULE persist and delete rules in the database")

# TSSCAN over deeply nested device names (was: outer rax iterator stopped mid-loop)
for i in range(1, 41):
    http_get("/NEWDEVICE/" + "a" * i)
status, body = http_get("/TSSCAN/*/*/0/0/100")
if status != 200 or broker.poll() is not None:
    fail("TSSCAN over nested device names failed: %s %s" % (status, body))
ok("TSSCAN over deeply nested device names")

# aggregation where alignment < bucket duration must be accepted (was skipped)
resp = upload_csv("csv_agg_align", "ts,f1\n%d,10\n%d,20\n" % (BASE, BASE + 300))
if resp.get("csv_agg_align") != "Upload successfully!":
    fail("upload (csv_agg_align) unexpected response: %s" % resp)
url = ("http://127.0.0.1:8080/TSAGGQUERY/%d/%d/csv_agg_align/avg(f1,300,60)"
       % (BASE - 300, BASE + 400))
rows = json.loads(urllib.request.urlopen(url, timeout=10).read()).get("csv_agg_align") or []
if not rows or rows[0]["Timestamp"] != BASE - 240:
    fail("TSAGGQUERY with alignment < bucket returned unexpected rows: %s" % rows)
ok("TSAGGQUERY accepts alignment < bucket duration: %s" % rows)

# dynsec HTTP admin endpoints: create/persist and delete without crashing
status, body = http_post("/role/create", json.dumps({"rolename": "r1"}))
if status != 200 or '"SUCCESS"' not in body:
    fail("role/create failed: %s %s" % (status, body))
status, body = http_post("/user/createClient", json.dumps({"username": "alice"}))
if status != 200 or '"SUCCESS"' not in body:
    fail("user/createClient failed: %s %s" % (status, body))
status, body = http_post("/user/createClient",
                         json.dumps({"username": "bob",
                                     "roles": [{"rolename": "r1", "priority": 1}]}))
if status != 200 or '"SUCCESS"' not in body:
    fail("user/createClient with roles failed: %s %s" % (status, body))
status, body = http_post("/group/createGroup", json.dumps({"groupname": "g1"}))
if status != 200 or '"SUCCESS"' not in body:
    fail("group/createGroup failed: %s %s" % (status, body))
if broker.poll() is not None:
    fail("broker died on dynsec admin commands")
if ("r1",) not in sqlite_rows("SELECT rolename FROM roles"):
    fail("role was not persisted")
users = sqlite_rows("SELECT username FROM users")
if ("alice",) not in users or ("bob",) not in users:
    fail("users were not persisted: %s" % users)
if ("g1",) not in sqlite_rows("SELECT groupname FROM groups"):
    fail("group was not persisted")
if ("bob", "r1") not in sqlite_rows(
        "SELECT u.username, r.rolename FROM user_role ur "
        "JOIN users u ON u.id=ur.uid JOIN roles r ON r.id=ur.rid"):
    fail("user_role was not persisted")
status, body = http_get("/role/list")
if status != 200:
    fail("GET /role/list returned HTTP %s" % status)
status, body = http_post("/user/deleteClient", json.dumps({"username": "alice"}))
if status != 200 or '"SUCCESS"' not in body:
    fail("user/deleteClient failed: %s %s" % (status, body))
if ("alice",) in sqlite_rows("SELECT username FROM users"):
    fail("user/deleteClient did not remove the users row")
ok("dynsec HTTP admin commands persist and delete correctly")

# ---------- 8. cleanup ----------
broker.terminate()
broker.wait(timeout=5)
print("ALL_VERIFICATIONS_PASSED")
