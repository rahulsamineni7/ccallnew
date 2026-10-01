import subprocess
import os
import sys

KEY = os.path.abspath("zyphra-deploy-key.pem")
HOST = "ubuntu@15.252.140.156"

files_to_scp = [
    ("remote_deploy.sh", "/tmp/remote_deploy.sh"),
    ("agent_groq.py", "/tmp/agent_groq.py"),
    ("vobiz_sdk_routes.py", "/tmp/vobiz_sdk_routes.py"),
    ("sarvam_pipeline.py", "/tmp/sarvam_pipeline.py"),
    ("server.py", "/tmp/server.py"),
    (os.path.join("routes", "sarvam_api.py"), "/tmp/sarvam_api.py"),
    (os.path.join("routes", "scheduled_calls_worker.py"), "/tmp/scheduled_calls_worker.py"),
    (os.path.join("routes", "scheduled_calls_api.py"), "/tmp/scheduled_calls_api.py"),
    (os.path.join("templates", "scheduled_calls.html"), "/tmp/scheduled_calls.html"),
    (os.path.join("templates", "agents.html"), "/tmp/agents.html"),
    (os.path.join("templates", "agent_dashboard.html"), "/tmp/agent_dashboard.html"),
    (os.path.join("backend", "whatsapp_client.py"), "/tmp/whatsapp_client.py"),
    (os.path.join("backend", "doctor_timings_store.py"), "/tmp/doctor_timings_store.py"),
    (os.path.join("backend", "doctor_post_call_layer.py"), "/tmp/doctor_post_call_layer.py"),
    ("automation_engine.py", "/tmp/automation_engine.py"),
    ("sarvam_tts.py", "/tmp/sarvam_tts.py"),
    ("smallest_tts.py", "/tmp/smallest_tts.py"),
    ("dr_konduru_prompt.md", "/tmp/dr_konduru_prompt.md"),
    ("update_konduru_prompt.py", "/tmp/update_konduru_prompt.py"),
    (os.path.join("backend", "bahmni_openmrs_client.py"), "/tmp/bahmni_openmrs_client.py"),
    (os.path.join("routes", "concierge_api.py"), "/tmp/concierge_api.py"),
    (os.path.join("static", "prompt_flow_panel.js"), "/tmp/prompt_flow_panel.js"),
]

print("=== 1. Uploading files via SCP ===")
for local_file, remote_file in files_to_scp:
    if not os.path.exists(local_file):
        print(f"Warning: {local_file} not found, skipping.")
        continue
    cmd = [
        "scp",
        "-i", KEY,
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        local_file,
        f"{HOST}:{remote_file}"
    ]
    print(f"Uploading {local_file} -> {remote_file}...")
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        print(f"SCP failed for {local_file}: {res.stderr}")
        sys.exit(1)

print("\n=== 2. Running remote_deploy.sh on EC2 ===")
ssh_cmd = [
    "ssh",
    "-i", KEY,
    "-o", "StrictHostKeyChecking=no",
    "-o", "UserKnownHostsFile=/dev/null",
    HOST,
    "bash -x /tmp/remote_deploy.sh"
]
res = subprocess.run(ssh_cmd, capture_output=True, text=True)
print("STDOUT:\n", res.stdout)
if res.stderr:
    print("STDERR:\n", res.stderr)

if res.returncode == 0:
    print("\n>>> DEPLOYMENT SUCCEEDED! <<<")
else:
    print(f"\n>>> DEPLOYMENT FAILED with code {res.returncode}! <<<")
    sys.exit(res.returncode)
