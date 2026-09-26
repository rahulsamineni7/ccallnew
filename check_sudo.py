import subprocess

cmd = 'ssh -i zyphra-deploy-key.pem -o StrictHostKeyChecking=no ubuntu@15.252.140.156 "sudo -n true && echo SUDO_OK || echo SUDO_FAIL"'
res = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=10)
print(res.stdout)
