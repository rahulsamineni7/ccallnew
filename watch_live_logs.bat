@echo off
title Zyphra EC2 Production Server Live Logs
echo ========================================================
echo        Streaming Zyphra EC2 Server Live Logs
echo ========================================================
echo.
ssh -o StrictHostKeyChecking=no -i zyphra-deploy-key.pem ubuntu@15.252.140.156 "journalctl -u zyphra.service -f -n 100"
pause
