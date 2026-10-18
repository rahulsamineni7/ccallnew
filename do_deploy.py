import subprocess
import os
import sys
import tarfile

KEY = os.path.abspath("zyphra-deploy-key.pem")
HOST = "ubuntu@15.252.140.156"
TAR_PATH = os.path.abspath("project_deploy.tar.gz")

# Files/dirs to exclude from deployment archive
EXCLUDE_DIRS = {
    ".git", "venv", "__pycache__", "recordings", "scratch", "tests", ".vscode"
}
EXCLUDE_EXTS = {
    ".pem", ".db", ".wav", ".mp3", ".log", ".bak", ".pyc"
}
EXCLUDE_FILES = {
    "zyphra-deploy-key.pem", "zyphra.db", "local_dev.db", ".env",
    "agent_groq_ec2.py", "vobiz_sdk_routes_ec2.py", "dr_konduru_prompt_ec2.md",
    "project_deploy.tar.gz"
}

def filter_tar(tarinfo):
    name = tarinfo.name
    parts = name.split("/")
    for p in parts:
        if p in EXCLUDE_DIRS:
            return None
        if p.startswith("backup"):
            return None
    basename = os.path.basename(name)
    if basename in EXCLUDE_FILES:
        return None
    if any(basename.endswith(ext) for ext in EXCLUDE_EXTS):
        return None
    return tarinfo

print("=== 1. Building full project deployment archive ===")
if os.path.exists(TAR_PATH):
    os.remove(TAR_PATH)

with tarfile.open(TAR_PATH, "w:gz") as tar:
    for item in os.listdir("."):
        if item in EXCLUDE_DIRS or item in EXCLUDE_FILES:
            continue
        if any(item.endswith(ext) for ext in EXCLUDE_EXTS):
            continue
        if item.startswith("."):
            continue
        tar.add(item, arcname=item, filter=filter_tar)

tar_size_mb = os.path.getsize(TAR_PATH) / (1024 * 1024)
print(f"Archive built: {TAR_PATH} ({tar_size_mb:.2f} MB)")

files_to_scp = [
    (TAR_PATH, "/tmp/project_deploy.tar.gz"),
    (os.path.abspath("remote_deploy.sh"), "/tmp/remote_deploy.sh"),
]

print("\n=== 2. Uploading deployment files via SCP ===")
for local_file, remote_file in files_to_scp:
    cmd = [
        "scp",
        "-i", KEY,
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        local_file,
        f"{HOST}:{remote_file}"
    ]
    print(f"Uploading {os.path.basename(local_file)} -> {remote_file}...")
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        print(f"SCP failed for {local_file}: {res.stderr}")
        sys.exit(1)

print("\n=== 3. Executing remote_deploy.sh on EC2 ===")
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

# Clean up local archive
if os.path.exists(TAR_PATH):
    os.remove(TAR_PATH)

if res.returncode == 0:
    print("\n>>> FULL PROJECT DEPLOYMENT SUCCEEDED! <<<")
else:
    print(f"\n>>> DEPLOYMENT FAILED with code {res.returncode}! <<<")
    sys.exit(res.returncode)
