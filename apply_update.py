import subprocess

KEY = "zyphra-deploy-key.pem"
IP = "15.252.140.156"

commands = [
    "sudo cp /tmp/dr_konduru_prompt.md /opt/zyphra/dr_konduru_prompt.md",
    "sudo cp /tmp/agent_groq.py /opt/zyphra/agent_groq.py",
    "sudo cp /tmp/sarvam_pipeline.py /opt/zyphra/sarvam_pipeline.py",
    "sudo cp /tmp/sarvam_api.py /opt/zyphra/routes/sarvam_api.py",
    "sudo cp /tmp/update_konduru_prompt.py /opt/zyphra/update_konduru_prompt.py",
    "sudo cp /tmp/verify_konduru_production.py /opt/zyphra/verify_konduru_production.py",
    "sudo chown -R ubuntu:ubuntu /opt/zyphra",
    "/opt/zyphra/venv/bin/python3 /opt/zyphra/update_konduru_prompt.py",
    "sudo systemctl restart zyphra",
    "sleep 2",
    "sudo systemctl is-active zyphra",
    "/opt/zyphra/venv/bin/python3 /opt/zyphra/verify_konduru_production.py"
]

remote_script = " && ".join(commands)

cmd = f'ssh -i {KEY} -o StrictHostKeyChecking=no ubuntu@{IP} "{remote_script}"'
print("Running remote update & verification...")
res = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=180)
print("STDOUT:\n", res.stdout)
if res.stderr:
    print("STDERR:\n", res.stderr)
print("Return code:", res.returncode)
