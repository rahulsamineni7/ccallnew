#!/bin/bash
set -e

echo "=== Starting Full Project Deployment on EC2 ==="
cd /opt/zyphra

echo "1. Creating backup of current files..."
BACKUP_DIR="/opt/zyphra/backups_$(date +%Y%m%d_%H%M%S)"
mkdir -p "$BACKUP_DIR"
cp -r /opt/zyphra/routes /opt/zyphra/backend /opt/zyphra/templates /opt/zyphra/static "$BACKUP_DIR/" 2>/dev/null || true
[ -f /opt/zyphra/server.py ] && cp -f /opt/zyphra/server.py "$BACKUP_DIR/"
[ -f /opt/zyphra/agent_groq.py ] && cp -f /opt/zyphra/agent_groq.py "$BACKUP_DIR/"
[ -f /opt/zyphra/vobiz_sdk_routes.py ] && cp -f /opt/zyphra/vobiz_sdk_routes.py "$BACKUP_DIR/"
echo "Backup created at $BACKUP_DIR"

echo "2. Extracting project archive over /opt/zyphra..."
if [ -f /tmp/project_deploy.tar.gz ]; then
    tar -xzf /tmp/project_deploy.tar.gz -C /opt/zyphra/
    rm -f /tmp/project_deploy.tar.gz
    echo "Extracted project_deploy.tar.gz successfully."
else
    echo "ERROR: /tmp/project_deploy.tar.gz not found!"
    exit 1
fi

echo "3. Cleaning up obsolete or conflicting files from other projects..."
[ -f /opt/zyphra/routes/vobiz_sdk_routes.py ] && rm -f /opt/zyphra/routes/vobiz_sdk_routes.py
[ -f /opt/zyphra/routes/waitlist_poller.py ] && rm -f /opt/zyphra/routes/waitlist_poller.py
[ -f /opt/zyphra/agent_scheduled.py ] && rm -f /opt/zyphra/agent_scheduled.py
[ -f /opt/zyphra/aws_agent_scheduled.py ] && rm -f /opt/zyphra/aws_agent_scheduled.py
rm -f /opt/zyphra/fish_tts.py /opt/zyphra/smallest_tts.py /opt/zyphra/cal_com_integration.py /opt/zyphra/twilio_audio_interface.py
rm -f /opt/zyphra/routes/calcom_webhook.py /opt/zyphra/backend/twilio_subaccount.py


echo "4. Ensuring .env settings..."
if [ -f /opt/zyphra/.env ]; then
    sed -i 's/^SARVAM_PACE=.*/SARVAM_PACE=1.08/' /opt/zyphra/.env
    if grep -q '^SARVAM_TTS_MODEL=' /opt/zyphra/.env; then
        sed -i 's/^SARVAM_TTS_MODEL=.*/SARVAM_TTS_MODEL=bulbul:v4-flash/' /opt/zyphra/.env
    else
        echo "SARVAM_TTS_MODEL=bulbul:v4-flash" >> /opt/zyphra/.env
    fi
    if grep -q '^SARVAM_SPEAKER=' /opt/zyphra/.env; then
        sed -i 's/^SARVAM_SPEAKER=.*/SARVAM_SPEAKER=kavitha_te_conversation/' /opt/zyphra/.env
    else
        echo "SARVAM_SPEAKER=kavitha_te_conversation" >> /opt/zyphra/.env
    fi
    if grep -q '^SARVAM_VOICE_ID=' /opt/zyphra/.env; then
        sed -i 's/^SARVAM_VOICE_ID=.*/SARVAM_VOICE_ID=kavitha_te_conversation/' /opt/zyphra/.env
    else
        echo "SARVAM_VOICE_ID=kavitha_te_conversation" >> /opt/zyphra/.env
    fi
    if grep -q '^SARVAM_STT_MODEL=' /opt/zyphra/.env; then
        sed -i 's/^SARVAM_STT_MODEL=.*/SARVAM_STT_MODEL=saaras:v4/' /opt/zyphra/.env
    else
        echo "SARVAM_STT_MODEL=saaras:v4" >> /opt/zyphra/.env
    fi
    if grep -q '^TELEPHONY_PROVIDER=' /opt/zyphra/.env; then
        sed -i 's/^TELEPHONY_PROVIDER=.*/TELEPHONY_PROVIDER=plivo/' /opt/zyphra/.env
    else
        echo "TELEPHONY_PROVIDER=plivo" >> /opt/zyphra/.env
    fi
    # Set Plivo credentials for active Dr. Lakshmi number (+918065491422)
    sed -i 's/^# *PLIVO_AUTH_ID=/PLIVO_AUTH_ID=/' /opt/zyphra/.env
    sed -i 's/^# *PLIVO_AUTH_TOKEN=/PLIVO_AUTH_TOKEN=/' /opt/zyphra/.env
    sed -i 's/^# *PLIVO_VIRTUAL_NUMBER=/PLIVO_VIRTUAL_NUMBER=/' /opt/zyphra/.env
    sed -i 's/^PLIVO_AUTH_ID=.*/PLIVO_AUTH_ID=REDACTED_PLIVO_AUTH_ID/' /opt/zyphra/.env
    sed -i 's/^PLIVO_AUTH_TOKEN=.*/PLIVO_AUTH_TOKEN=REDACTED_PLIVO_AUTH_TOKEN/' /opt/zyphra/.env
    sed -i 's/^PLIVO_VIRTUAL_NUMBER=.*/PLIVO_VIRTUAL_NUMBER=+918065491422/' /opt/zyphra/.env
    if ! grep -q '^PLIVO_AUTH_ID=' /opt/zyphra/.env; then
        echo "PLIVO_AUTH_ID=REDACTED_PLIVO_AUTH_ID" >> /opt/zyphra/.env
    fi
    if ! grep -q '^PLIVO_AUTH_TOKEN=' /opt/zyphra/.env; then
        echo "PLIVO_AUTH_TOKEN=REDACTED_PLIVO_AUTH_TOKEN" >> /opt/zyphra/.env
    fi
    if ! grep -q '^PLIVO_VIRTUAL_NUMBER=' /opt/zyphra/.env; then
        echo "PLIVO_VIRTUAL_NUMBER=+918065491422" >> /opt/zyphra/.env
    fi
    if ! grep -q '^PLIVO_AUTH_ID_FINEDENT=' /opt/zyphra/.env; then
        echo "PLIVO_AUTH_ID_FINEDENT=REDACTED_PLIVO_AUTH_ID" >> /opt/zyphra/.env
    fi
    if ! grep -q '^PLIVO_AUTH_TOKEN_FINEDENT=' /opt/zyphra/.env; then
        echo "PLIVO_AUTH_TOKEN_FINEDENT=REDACTED_PLIVO_AUTH_TOKEN" >> /opt/zyphra/.env
    fi
    if ! grep -q '^PLIVO_VIRTUAL_NUMBER_FINEDENT=' /opt/zyphra/.env; then
        echo "PLIVO_VIRTUAL_NUMBER_FINEDENT=+918065491422" >> /opt/zyphra/.env
    fi
    # Ensure Vobiz credentials remain intact as secondary
    sed -i 's/^# *VOBIZ_AUTH_ID=/VOBIZ_AUTH_ID=/' /opt/zyphra/.env
    sed -i 's/^# *VOBIZ_AUTH_TOKEN=/VOBIZ_AUTH_TOKEN=/' /opt/zyphra/.env
    sed -i 's/^# *VOBIZ_VIRTUAL_NUMBER=/VOBIZ_VIRTUAL_NUMBER=/' /opt/zyphra/.env
    if ! grep -q '^VOBIZ_AUTH_ID=' /opt/zyphra/.env; then
        echo "VOBIZ_AUTH_ID=REDACTED_VOBIZ_AUTH_ID" >> /opt/zyphra/.env
    fi
    if ! grep -q '^VOBIZ_AUTH_TOKEN=' /opt/zyphra/.env; then
        echo "VOBIZ_AUTH_TOKEN=REDACTED_VOBIZ_AUTH_TOKEN" >> /opt/zyphra/.env
    fi
    if ! grep -q '^VOBIZ_VIRTUAL_NUMBER=' /opt/zyphra/.env; then
        echo "VOBIZ_VIRTUAL_NUMBER=+918065481676" >> /opt/zyphra/.env
    fi
fi

echo "5. Compiling Python files with venv python..."
PY_BIN="/opt/zyphra/venv/bin/python3"
if [ ! -f "$PY_BIN" ]; then
    PY_BIN="python3"
fi

$PY_BIN -m compileall -q /opt/zyphra/routes /opt/zyphra/backend
$PY_BIN -m py_compile /opt/zyphra/dependencies.py
$PY_BIN -m py_compile /opt/zyphra/server.py
$PY_BIN -m py_compile /opt/zyphra/agent_groq.py
$PY_BIN -m py_compile /opt/zyphra/vobiz_sdk_routes.py
$PY_BIN -m py_compile /opt/zyphra/sarvam_pipeline.py
$PY_BIN -m py_compile /opt/zyphra/sarvam_tts.py
$PY_BIN -m py_compile /opt/zyphra/tts_normalizer.py
$PY_BIN -m py_compile /opt/zyphra/automation_engine.py
echo "All Python files compiled successfully on EC2!"

echo "6. Skipping automatic prompt overwrites (prompts are managed via dashboard)..."
# Prompts are managed directly via dashboard config and preserved across deploys.

echo "7. Restarting zyphra.service..."
sudo systemctl restart zyphra.service
sleep 3

STATUS=$(sudo systemctl is-active zyphra.service)
echo "zyphra.service status: $STATUS"

if [ "$STATUS" != "active" ]; then
    echo "ERROR: zyphra.service is not active!"
    sudo journalctl -u zyphra -n 40 --no-pager
    exit 1
fi

echo "=== Deployment completed successfully! ==="
sudo journalctl -u zyphra -n 25 --no-pager
