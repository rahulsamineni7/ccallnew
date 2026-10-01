#!/bin/bash
set -e

echo "=== Starting deployment on EC2 ==="
cd /opt/zyphra

echo "Backing up before overwrite..."
mkdir -p /opt/zyphra/backups_$(date +%Y%m%d_%H%M%S)

echo "Copying files from /tmp to /opt/zyphra..."
[ -f /tmp/agent_groq.py ] && cp -f /tmp/agent_groq.py /opt/zyphra/agent_groq.py
[ -f /tmp/vobiz_sdk_routes.py ] && cp -f /tmp/vobiz_sdk_routes.py /opt/zyphra/vobiz_sdk_routes.py
[ -f /tmp/sarvam_pipeline.py ] && cp -f /tmp/sarvam_pipeline.py /opt/zyphra/sarvam_pipeline.py
[ -f /tmp/sarvam_api.py ] && cp -f /tmp/sarvam_api.py /opt/zyphra/routes/sarvam_api.py
[ -f /tmp/scheduled_calls_worker.py ] && cp -f /tmp/scheduled_calls_worker.py /opt/zyphra/routes/scheduled_calls_worker.py
[ -f /tmp/server.py ] && cp -f /tmp/server.py /opt/zyphra/server.py
[ -f /tmp/scheduled_calls.html ] && cp -f /tmp/scheduled_calls.html /opt/zyphra/templates/scheduled_calls.html
[ -f /tmp/agents.html ] && cp -f /tmp/agents.html /opt/zyphra/templates/agents.html
[ -f /tmp/agent_dashboard.html ] && cp -f /tmp/agent_dashboard.html /opt/zyphra/templates/agent_dashboard.html
[ -f /tmp/scheduled_calls_api.py ] && cp -f /tmp/scheduled_calls_api.py /opt/zyphra/routes/scheduled_calls_api.py
[ -f /tmp/whatsapp_client.py ] && cp -f /tmp/whatsapp_client.py /opt/zyphra/backend/whatsapp_client.py
[ -f /tmp/doctor_timings_store.py ] && cp -f /tmp/doctor_timings_store.py /opt/zyphra/backend/doctor_timings_store.py
[ -f /tmp/doctor_post_call_layer.py ] && cp -f /tmp/doctor_post_call_layer.py /opt/zyphra/backend/doctor_post_call_layer.py
[ -f /tmp/automation_engine.py ] && cp -f /tmp/automation_engine.py /opt/zyphra/automation_engine.py
[ -f /tmp/sarvam_tts.py ] && cp -f /tmp/sarvam_tts.py /opt/zyphra/sarvam_tts.py
[ -f /tmp/smallest_tts.py ] && cp -f /tmp/smallest_tts.py /opt/zyphra/smallest_tts.py
[ -f /tmp/dr_konduru_prompt.md ] && cp -f /tmp/dr_konduru_prompt.md /opt/zyphra/dr_konduru_prompt.md
[ -f /tmp/update_konduru_prompt.py ] && cp -f /tmp/update_konduru_prompt.py /opt/zyphra/update_konduru_prompt.py
[ -f /tmp/bahmni_openmrs_client.py ] && cp -f /tmp/bahmni_openmrs_client.py /opt/zyphra/backend/bahmni_openmrs_client.py
[ -f /tmp/concierge_api.py ] && cp -f /tmp/concierge_api.py /opt/zyphra/routes/concierge_api.py
[ -f /tmp/prompt_flow_panel.js ] && cp -f /tmp/prompt_flow_panel.js /opt/zyphra/static/prompt_flow_panel.js

echo "Updating SARVAM_PACE=1.10 and SARVAM_STT_MODEL=saaras:v4 in /opt/zyphra/.env..."
if [ -f /opt/zyphra/.env ]; then
    sed -i 's/^SARVAM_PACE=.*/SARVAM_PACE=1.10/' /opt/zyphra/.env
    if grep -q '^SARVAM_STT_MODEL=' /opt/zyphra/.env; then
        sed -i 's/^SARVAM_STT_MODEL=.*/SARVAM_STT_MODEL=saaras:v4/' /opt/zyphra/.env
    else
        echo "SARVAM_STT_MODEL=saaras:v4" >> /opt/zyphra/.env
    fi
fi

echo "Compiling python files with venv python..."
PY_BIN="/opt/zyphra/venv/bin/python3"
if [ ! -f "$PY_BIN" ]; then
    PY_BIN="python3"
fi

$PY_BIN -m py_compile /opt/zyphra/routes/scheduled_calls_worker.py
$PY_BIN -m py_compile /opt/zyphra/routes/scheduled_calls_api.py
$PY_BIN -m py_compile /opt/zyphra/routes/concierge_api.py
$PY_BIN -m py_compile /opt/zyphra/backend/bahmni_openmrs_client.py
$PY_BIN -m py_compile /opt/zyphra/vobiz_sdk_routes.py
$PY_BIN -m py_compile /opt/zyphra/agent_groq.py
$PY_BIN -m py_compile /opt/zyphra/sarvam_pipeline.py
$PY_BIN -m py_compile /opt/zyphra/sarvam_tts.py
$PY_BIN -m py_compile /opt/zyphra/smallest_tts.py
$PY_BIN -m py_compile /opt/zyphra/routes/sarvam_api.py
$PY_BIN -m py_compile /opt/zyphra/backend/whatsapp_client.py
$PY_BIN -m py_compile /opt/zyphra/backend/doctor_timings_store.py
$PY_BIN -m py_compile /opt/zyphra/backend/doctor_post_call_layer.py
$PY_BIN -m py_compile /opt/zyphra/automation_engine.py
$PY_BIN -m py_compile /opt/zyphra/server.py
echo "All python files compiled successfully on EC2!"

echo "Running update_konduru_prompt.py on EC2..."
$PY_BIN /opt/zyphra/update_konduru_prompt.py

echo "Restarting zyphra.service..."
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
