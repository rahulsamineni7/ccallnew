import subprocess

cmd = 'ssh -i zyphra-deploy-key.pem -o StrictHostKeyChecking=no ubuntu@15.252.140.156 "ls -la /tmp/*.py /tmp/*.md"'
res = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=10)
print("STDOUT:\n", res.stdout)
print("STDERR:\n", res.stderr)

cmd2 = 'ssh -i zyphra-deploy-key.pem -o StrictHostKeyChecking=no ubuntu@15.252.140.156 "ps aux | grep python"'
res2 = subprocess.run(cmd2, shell=True, capture_output=True, text=True, timeout=10)
print("PS:\n", res2.stdout)
