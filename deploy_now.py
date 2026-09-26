import subprocess
import os
import sys

KEY = "zyphra-deploy-key.pem"
IP = "15.252.140.156"

print("1. Uploading modified files using relative paths...")
cmd_scp = f"scp -i {KEY} -o StrictHostKeyChecking=no dr_konduru_prompt.md agent_groq.py vobiz_sdk_routes.py sarvam_pipeline.py sarvam_tts.py update_konduru_prompt.py verify_konduru_production.py ubuntu@{IP}:/tmp/"
res = subprocess.run(cmd_scp, shell=True, capture_output=True, text=True, timeout=60)
print("SCP STDOUT:", res.stdout)
print("SCP STDERR:", res.stderr)
if res.returncode != 0:
    print("SCP failed!")
    sys.exit(1)

cmd_scp2 = f"scp -i {KEY} -o StrictHostKeyChecking=no routes/sarvam_api.py routes/tools_routes.py backend/custom_tools_engine.py ubuntu@{IP}:/tmp/"
res2 = subprocess.run(cmd_scp2, shell=True, capture_output=True, text=True, timeout=60)
if res2.returncode != 0:
    print("SCP 2 failed:", res2.stderr)
    sys.exit(1)
print("All files uploaded to /tmp successfully!")

remote_script = """
set -e
echo "=== Moving files to /opt/zyphra ==="
sudo cp /tmp/dr_konduru_prompt.md /opt/zyphra/dr_konduru_prompt.md
sudo cp /tmp/agent_groq.py /opt/zyphra/agent_groq.py
sudo cp /tmp/vobiz_sdk_routes.py /opt/zyphra/vobiz_sdk_routes.py
sudo cp /tmp/sarvam_pipeline.py /opt/zyphra/sarvam_pipeline.py
sudo cp /tmp/sarvam_tts.py /opt/zyphra/sarvam_tts.py
sudo cp /tmp/sarvam_api.py /opt/zyphra/routes/sarvam_api.py
sudo cp /tmp/tools_routes.py /opt/zyphra/routes/tools_routes.py
sudo cp /tmp/custom_tools_engine.py /opt/zyphra/backend/custom_tools_engine.py
sudo cp /tmp/update_konduru_prompt.py /opt/zyphra/update_konduru_prompt.py
sudo cp /tmp/verify_konduru_production.py /opt/zyphra/verify_konduru_production.py
sudo chown -R ubuntu:ubuntu /opt/zyphra

echo "=== Syncing Supabase Agents ==="
/opt/zyphra/venv/bin/python3 /opt/zyphra/update_konduru_prompt.py

echo "=== Restarting zyphra.service ==="
sudo systemctl restart zyphra
sleep 2

echo "=== Checking Service Status ==="
sudo systemctl status zyphra --no-pager
"""

print("2. Executing remote install, DB sync, and restart...")
cmd_ssh = f'ssh -i {KEY} -o StrictHostKeyChecking=no ubuntu@{IP} "{remote_script}"'
res3 = subprocess.run(cmd_ssh, shell=True, capture_output=True, text=True, timeout=120)
print("SSH STDOUT:\n", res3.stdout)
if res3.stderr:
    print("SSH STDERR:\n", res3.stderr)

if res3.returncode != 0:
    print("Deployment failed!")
    sys.exit(1)

print("DEPLOYMENT & SUPABASE UPDATE COMPLETE!")
