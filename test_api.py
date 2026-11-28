"""Integration verification against a running CrowdWatch server (`server.py --mock`).

Authenticates as the seeded `demo` tenant (`demo@crowdwatch.ai` / `demo123`) so multi-tenant
access controls stay strictly enforced while keeping the full batch workflow verified.
"""

import time
import requests

BASE_URL = "http://localhost:8000"

print("--- 1. Testing /api/info ---")
res = requests.get(f"{BASE_URL}/api/info")
print("Status:", res.status_code)
info = res.json()
print("Info response:", info)
assert res.status_code == 200
assert info["product"] == "CrowdWatch"

print("\n--- 2. Testing Frontend root / & unauthenticated protection ---")
res = requests.get(f"{BASE_URL}/")
print("Status:", res.status_code)
assert res.status_code == 200
assert "Neural Topology Mapping" in res.text
assert "CrowdWatch" in res.text

assert requests.get(f"{BASE_URL}/api/history").status_code == 401

print("\n--- 3. Signing in to Demo Organization ---")
auth_res = requests.post(
    f"{BASE_URL}/api/auth/login",
    json={"email": "demo@crowdwatch.ai", "password": "demo123"},
)
assert auth_res.status_code == 200, auth_res.text
token = auth_res.json()["access_token"]
HEADERS = {"Authorization": f"Bearer {token}"}

print("\n--- 4. Testing POST /api/sample ---")
res = requests.post(f"{BASE_URL}/api/sample", headers=HEADERS, json={"capacity": 30})
print("Status:", res.status_code)
sample_data = res.json()
print("Sample response:", sample_data)
assert res.status_code == 200
job_id = sample_data["job_id"]

print(f"\n--- 5. Polling Job {job_id} to completion ---")
while True:
    res = requests.get(f"{BASE_URL}/api/jobs/{job_id}", headers=HEADERS)
    assert res.status_code == 200
    st = res.json()
    print(f"Status: {st['status']}, Progress: {st.get('progress')}%, Msg: {st.get('message')}")
    if st["status"] in ("done", "error"):
        break
    time.sleep(1.0)

assert st["status"] == "done"
print("Job completed successfully!")

print("\n--- 6. Testing HTTP Range request on /api/jobs/{id}/video ---")
headers = {**HEADERS, "Range": "bytes=0-1023"}
v_res = requests.get(f"{BASE_URL}/api/jobs/{job_id}/video", headers=headers)
print("Video status with Range header:", v_res.status_code)
assert v_res.status_code == 206
assert len(v_res.content) == 1024

print("\n--- 7. Testing /api/jobs/{id}/results ---")
r_res = requests.get(f"{BASE_URL}/api/jobs/{job_id}/results", headers=HEADERS)
results = r_res.json()
assert r_res.status_code == 200
assert "max_people" in results and "peak_density" in results and "events" in results

print("\n--- 8. Testing /api/jobs/{id}/alerts.csv ---")
c_res = requests.get(f"{BASE_URL}/api/jobs/{job_id}/alerts.csv", headers=HEADERS)
assert c_res.status_code == 200
assert "time_s" in c_res.text

print("\n--- 9. Testing SHA-256 Cache: Calling /api/sample again ---")
sample_res2 = requests.post(f"{BASE_URL}/api/sample", headers=HEADERS, json={"capacity": 30})
sample_data2 = sample_res2.json()
assert sample_data2["cached"] is True
print("SHA-256 Cache hit verified!")

print("\n--- 10. Testing /api/history ---")
h_res = requests.get(f"{BASE_URL}/api/history", headers=HEADERS)
history = h_res.json()
assert h_res.status_code == 200 and len(history) > 0
print(f"History records verified: {len(history)}")

print("\n==========================================")
print("ALL BACKEND ENDPOINTS TESTED & PASSED!")
print("==========================================")
