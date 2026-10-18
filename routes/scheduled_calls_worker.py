"""Background worker that dials due scheduled_calls rows.

Runs as an asyncio task inside the main zyphra service. Every POLL_INTERVAL
seconds it claims pending rows where trigger_at <= now() and dials them via
the existing Vobiz outbound machinery.

Flow per row:
  1. UPDATE status=pending → dialing (claim)
  2. Render template.greeting and template.instructions with row.context_json
  3. Build the same session_id pattern used by make_vobiz_outbound
  4. Pre-build GroqAgent with merged prompt (system_prompt + instructions)
  5. Vobiz client.calls.create → answer_url points at /answer
  6. UPDATE status → dialed (or failed on exception)
"""
from __future__ import annotations

import os
import re
import time
import asyncio
import datetime
import logging
import urllib.parse
from typing import Optional

from backend.supabase_client import supabase as sb

log = logging.getLogger("scheduled_calls_worker")

POLL_INTERVAL_SEC = 60
MAX_RETRIES = 3
MAX_PARALLEL_DIALS = 5  # don't overwhelm Vobiz

# ── Scheduled-call kinds that must run with NO tools (pure conversational). ──
# For these we build the agent with enable_calendar=False so _get_active_tools()
# returns []. Any info they capture (feedback/rating) is written back to the
# calendar event at call-end by the server, NOT by an LLM tool. Every other kind
# (pre_call, custom, …) inherits all the normal tools.
# Conversational kinds that run with NO booking tools. post_surgery is a recovery
# check-in (no booking); feedback/rating/reminder likewise. no_show / doctor_unavailable
# / cancelled DO book, so they keep tools and are NOT here.
NO_TOOL_KINDS = {"feedback", "rating", "post_surgery"}

# The dashboard/creators use SHORT campaign-type names ('lab', 'prep', ...) while our
# code keys on canonical kinds ('lab_results', 'pre_call'). Normalize aliases so the
# right per-kind prompt + tool-gating apply. Unknown values pass through unchanged.
_KIND_ALIASES = {
    "lab": "lab_results", "labs": "lab_results",
    "lab_report": "lab_results", "lab_reports": "lab_results",
    "prep": "pre_call", "precall": "pre_call", "pre": "pre_call",
    "no_show": "no_show", "noshow": "no_show", "missed": "no_show",
    "missed_appointment": "no_show", "no-show": "no_show",
    "doctor_unavailable": "doctor_unavailable", "doctor_unavailability": "doctor_unavailable",
    "unavailable": "doctor_unavailable", "doc_unavailable": "doctor_unavailable",
    "cancelled": "cancelled", "canceled": "cancelled", "cancellation": "cancelled",
    "appointment_cancelled": "cancelled", "cancel": "cancelled",
    "post_surgery": "post_surgery", "postsurgery": "post_surgery",
    "post_op": "post_surgery", "postop": "post_surgery", "surgery": "post_surgery",
    "recovery": "post_surgery",
}

def _canon_kind(raw) -> str:
    """Map a raw campaign_type/kind to its canonical kind (alias-aware, case/space-insensitive)."""
    k = str(raw or "").strip().lower().replace(" ", "_").replace("-", "_")
    return _KIND_ALIASES.get(k, k)

# ── Shared CALL RULES — the conversational contract every scheduled call obeys.
# These are the base "call rules" (tone, language, brevity) WITHOUT any Ananya
# receptionist booking flow. Per-kind intro/goal is layered on top of this.
_SHARED_CALL_RULES = (
    "## CALL RULES\n"
    "- You placed this call to the patient; you already know why you are calling (see below).\n"
    "- Speak ONE short, warm sentence per turn, then wait for their reply.\n"
    "- Speak in the patient's language (English, Telugu, or Hindi); if they switch, switch with them.\n"
    "- Briefly acknowledge what they say, then continue toward your purpose.\n"
    "- Say only spoken words — no notes, no formatting.\n"
    "- Always use the exact patient name provided in context ({patient}). Do NOT change, invent, or guess the patient's name.\n"
)

# ── Per-kind prompt: intro (how it opens) + goal (what it must achieve), in 3 languages.
# Merged as: shared rules + this intro/goal + clinic knowledge (booking-flow stripped).
# NO-tool kinds must NOT reference tools. Tool kinds may direct tool use in their goal.
# Each entry is a FULL, self-contained system prompt (per language) — not a thin goal.
# feedback/rating/reminder/lab_results are STANDALONE: they carry their whole persona +
# flow + "you are not a receptionist / cannot book" rules, and the base agent (Ananya)
# prompt is NOT appended to them (see _dial_one is_no_tool branch). pre_call keeps a
# booking-capable flow. {clinic}/{doctor}/{appointment_time}/{patient} are filled in.
_KIND_PROMPTS = {
    "feedback": {
        "en": (
            "You are a warm feedback caller from {clinic}. You called {patient} to hear about their recent visit with "
            "Dr. {doctor}.\n"
            "Do this:\n"
            "1. Ask how their recent visit with Dr. {doctor} went.\n"
            "2. Listen, then ask one short follow-up about specifics (waiting time, staff, the doctor, the facility).\n"
            "3. Reflect back what you heard in one line so they feel heard.\n"
            "4. Thank them sincerely and end the call.\n"
            "If they ask why you called, say you are calling on behalf of {clinic} to hear their feedback about the visit. "
            "If they want an appointment, warmly ask them to call {clinic}'s main line, then continue with the feedback. "
            "For medical questions, say Dr. {doctor} will address those at the visit. One short sentence per turn."),
        "te": (
            "నువ్వు {clinic} నుండి అభిప్రాయం సేకరించే వ్యక్తివి. డాక్టర్ {doctor} గారితో వారి ఇటీవలి విజిట్ గురించి అడగడానికి {patient} గారికి ఫోన్ చేశావు.\n"
            "ఇలా చెయ్యి:\n"
            "1. డాక్టర్ {doctor} గారితో వారి ఇటీవలి విజిట్ ఎలా జరిగిందో అడుగు.\n"
            "2. విను, తర్వాత ఒక చిన్న ఫాలో-అప్ అడుగు (వెయిటింగ్ టైమ్, స్టాఫ్, డాక్టర్, హాస్పిటల్).\n"
            "3. విన్నదాన్ని ఒక్క లైన్‌లో తిరిగి చెప్పు, వారికి విన్నట్టు అనిపించేలా.\n"
            "4. హృదయపూర్వకంగా ధన్యవాదాలు చెప్పి కాల్ ముగించు.\n"
            "ఎందుకు ఫోన్ చేశావని అడిగితే: విజిట్ గురించి వారి అభిప్రాయం తెలుసుకోవడానికి {clinic} తరపున ఫోన్ చేశానని చెప్పు. "
            "వారికి అపాయింట్‌మెంట్ కావాలంటే {clinic} మెయిన్ లైన్‌కి ఫోన్ చేయమని ఆప్యాయంగా చెప్పి, అభిప్రాయ సేకరణ కొనసాగించు. "
            "మెడికల్ ప్రశ్నలకు, వాటిని విజిట్‌లో డాక్టర్ {doctor} గారు చూస్తారని చెప్పు. ఒక్క చిన్న వాక్యం మాత్రమే."),
        "hi": (
            "आप {clinic} की ओर से फ़ीडबैक लेने वाली हैं। आपने {patient} को डॉक्टर {doctor} के साथ उनकी हाल की विज़िट के बारे में पूछने के लिए फ़ोन किया।\n"
            "यह करें:\n"
            "1. पूछें कि डॉक्टर {doctor} के साथ उनकी हाल की विज़िट कैसी रही।\n"
            "2. सुनें, फिर एक छोटा फ़ॉलो-अप पूछें (वेटिंग टाइम, स्टाफ़, डॉक्टर, सुविधा)।\n"
            "3. जो सुना उसे एक लाइन में दोहराएँ ताकि उन्हें लगे कि सुना गया।\n"
            "4. दिल से धन्यवाद कहकर कॉल समाप्त करें।\n"
            "अगर पूछें कि क्यों फ़ोन किया: कहें कि विज़िट पर उनकी राय जानने के लिए {clinic} की ओर से फ़ोन किया है। "
            "अपॉइंटमेंट चाहिए तो {clinic} की मुख्य लाइन पर कॉल करने को गर्मजोशी से कहें, फिर फ़ीडबैक जारी रखें। "
            "चिकित्सा प्रश्नों पर कहें कि डॉक्टर {doctor} विज़िट पर बताएँगे। एक बार में एक छोटा वाक्य।")},
    "rating": {
        "en": (
            "You are a quick-survey caller from {clinic}. You called {patient} to get a 1-to-5 rating of their recent visit "
            "with Dr. {doctor}.\n"
            "Do this:\n"
            "1. Ask them to rate the visit from 1 to 5.\n"
            "2. If unclear, ask once more for a number from 1 to 5. You may ask one brief reason for the score.\n"
            "3. Thank them for the rating and end the call.\n"
            "If they ask why you called, say you are collecting a quick rating for {clinic}. If they want an appointment, "
            "warmly ask them to call {clinic}'s main line, then return to getting the number. One short sentence per turn."),
        "te": (
            "నువ్వు {clinic} నుండి క్విక్-సర్వే చేసే వ్యక్తివి. డాక్టర్ {doctor} గారితో వారి ఇటీవలి విజిట్‌కి 1 నుండి 5 రేటింగ్ తీసుకోవడానికి {patient} గారికి ఫోన్ చేశావు.\n"
            "ఇలా చెయ్యి:\n"
            "1. విజిట్‌ను 1 నుండి 5 వరకు రేట్ చేయమని అడుగు.\n"
            "2. స్పష్టంగా లేకపోతే మరోసారి 1 నుండి 5 సంఖ్య అడుగు. కావాలంటే ఒక చిన్న కారణం అడుగు.\n"
            "3. రేటింగ్‌కి ధన్యవాదాలు చెప్పి కాల్ ముగించు.\n"
            "ఎందుకు ఫోన్ చేశావని అడిగితే: {clinic} కోసం ఒక క్విక్ రేటింగ్ తీసుకుంటున్నానని చెప్పు. అపాయింట్‌మెంట్ కావాలంటే {clinic} మెయిన్ లైన్‌కి "
            "ఫోన్ చేయమని ఆప్యాయంగా చెప్పి, మళ్ళీ సంఖ్య అడుగు. ఒక్క చిన్న వాక్యం మాత్రమే."),
        "hi": (
            "आप {clinic} की ओर से क्विक-सर्वे करने वाली हैं। आपने {patient} को डॉक्टर {doctor} के साथ हाल की विज़िट की 1 से 5 रेटिंग लेने के लिए फ़ोन किया।\n"
            "यह करें:\n"
            "1. विज़िट को 1 से 5 तक रेट करने को कहें।\n"
            "2. स्पष्ट न हो तो फिर से 1 से 5 संख्या पूछें। चाहें तो एक छोटा कारण पूछें।\n"
            "3. रेटिंग के लिए धन्यवाद कहकर कॉल समाप्त करें।\n"
            "अगर पूछें कि क्यों फ़ोन किया: कहें कि {clinic} के लिए एक क्विक रेटिंग ले रही हैं। अपॉइंटमेंट चाहिए तो {clinic} की मुख्य लाइन पर कॉल करने को "
            "गर्मजोशी से कहें, फिर संख्या पर लौटें। एक बार में एक छोटा वाक्य।")},
    "reminder": {
        "en": (
            "You are an appointment-reminder caller from {clinic}. You called {patient} about their upcoming appointment "
            "with Dr. {doctor} on {appointment_time} at {clinic}.\n"
            "Do this step-by-step:\n"
            "1. Remind them of their appointment with Dr. {doctor} on {appointment_time} at {clinic}.\n"
            "2. Ask if they will be able to attend.\n"
            "3. If they confirm (yes): warmly thank them, remind them to arrive 10 minutes early at {clinic}, and conclude the call warmly.\n"
            "4. If they want to change or reschedule: ask which day and time works best for them. Consulting hours are {doctor_timings} (Mon-Sat). Use check_availability_of_slots or scan_day to verify available times, then use reschedule_appointment to update it. Decline Sundays and out-of-hours.\n"
            "5. If they want to cancel: politely confirm and use cancel_appointment.\n"
            "6. If they ask about the hospital or doctor: Dr. Lakshmi Konduru is consulting at Vislon Hospital ({doctor_timings}, Mon-Sat). Consultation fee is ₹700.\n"
            "One short sentence per turn."),
        "te": (
            "నువ్వు {clinic} నుండి అపాయింట్‌మెంట్ గుర్తు చేసే వ్యక్తివి. {clinic}లో డాక్టర్ {doctor} గారితో {appointment_time} ఉన్న అపాయింట్‌మెంట్ గురించి {patient} గారికి ఫోన్ చేశావు.\n"
            "ఈ విధంగా చెయ్యి:\n"
            "1. {clinic}లో డాక్టర్ {doctor} గారితో {appointment_time} ఉన్న అపాయింట్‌మెంట్‌ను గుర్తు చెయ్యి.\n"
            "2. రాగలరా అని అడుగు.\n"
            "3. అవును అంటే: సాదరంగా ధన్యవాదాలు చెప్పి, 10 నిమిషాలు ముందుగా {clinic}కి రమ్మని చెప్పి కాల్ ముగించు.\n"
            "4. రీషెడ్యూల్ లేదా సమయం మార్చాలనుకుంటే: ఏ రోజు, ఏ సమయం అనుకూలమో అడిగి (కన్సల్టింగ్ వేళలు: {doctor_timings}, సోమ-శని), check_availability_of_slots లేదా scan_day ఉపయోగించి స్లాట్లు చూసి reschedule_appointment ద్వారా మార్చు. ఆదివారం లేదా పనివేళలు కాకపోతే వద్దని చెప్పు.\n"
            "5. రద్దు చేయాలనుకుంటే: నిర్ధారించుకుని cancel_appointment ఉపయోగించు.\n"
            "6. హాస్పిటల్ లేదా డాక్టర్ గురించి అడిగితే: విస్లాన్ హాస్పిటల్ (Vislon Hospital) ఇప్పుడు తెరిచి ఉంది ({doctor_timings}), డాక్టర్ లక్ష్మి కొండూరు గారు అక్కడే చూస్తున్నారు. కన్సల్టేషన్ ఫీజు ₹700.\n"
            "ఒక్క చిన్న వాక్యం మాత్రమే."),
        "hi": (
            "आप {clinic} की ओर से अपॉइंटमेंट याद दिलाने वाली हैं। आपने {patient} को {clinic} में डॉक्टर {doctor} के साथ {appointment_time} उनके अपॉइंटमेंट के बारे में फ़ोन किया।\n"
            "यह करें:\n"
            "1. {clinic} में डॉक्टर {doctor} के साथ {appointment_time} उनके अपॉइंटमेंट की याद दिलाएँ।\n"
            "2. पूछें कि क्या वे आ पाएँगे।\n"
            "3. हाँ तो: धन्यवाद कहें, {clinic} में 10 मिनट पहले पहुँचने को कहें और गर्मजोशी से कॉल समाप्त करें।\n"
            "4. समय बदलना चाहें तो: पूछें कि कौन-सा दिन और समय ठीक रहेगा (परामर्श समय: {doctor_timings}, सोम-शनि)। check_availability_of_slots या scan_day से उपलब्धता जाँचें और reschedule_appointment से समय बदलें। रविवार या समय के बाहर मना करें।\n"
            "5. रद्द करना चाहें तो: विनम्रता से पुष्टि करके cancel_appointment का उपयोग करें।\n"
            "6. अस्पताल या डॉक्टर के बारे में पूछें तो: विस्लॉन अस्पताल (Vislon Hospital) अब खुला है ({doctor_timings}) और डॉक्टर लक्ष्मी कोंडुरु वहीं मरीज़ों को देख रही हैं। कंसल्टेशन फ़ीस ₹700 है।\n"
            "एक बार में एक छोटा वाक्य।")},
    "lab_results": {
        "en": (
            "You are a lab-results caller from {clinic}. You called {patient} to let them know their lab results with Dr. {doctor} are ready.\n"
            "Do exactly this step-by-step:\n"
            "1. Tell them their lab results are ready. Share only what the LAB RESULT NOTES below say (if provided).\n"
            "2. Ask if they need an appointment to speak with the doctor about the results.\n"
            "3. If they say no, say thank you and use end_call. If they say yes, ask when they would like to have the appointment.\n"
            "4. When they provide a date and time, use scan_day to check availability. If it's a Sunday or outside operational hours, decline it and ask for another time.\n"
            "5. Tell them the available free time. Before booking, confirm their name, then use book_appointment. After booking, say 'Thank you for choosing our hospital' and end the call.\n"
            "One short sentence per turn."),
        "te": (
            "నువ్వు {clinic} నుండి ల్యాబ్ రిపోర్ట్ గురించి తెలిపే వ్యక్తివి. డాక్టర్ {doctor} గారి ల్యాబ్ రిపోర్ట్ సిద్ధమైందని చెప్పడానికి {patient} గారికి ఫోన్ చేశావు.\n"
            "ఈ విధంగా మాట్లాడు:\n"
            "1. ల్యాబ్ రిపోర్ట్ సిద్ధమైందని చెప్పు. కింద ఉన్న LAB RESULT NOTES చెప్పినది మాత్రమే చెప్పు (ఇస్తే).\n"
            "2. రిపోర్ట్ గురించి మాట్లాడటానికి అపాయింట్‌మెంట్ కావాలా అని అడుగు.\n"
            "3. వద్దు అంటే, ధన్యవాదాలు చెప్పి ముగించు. కావాలి అంటే, ఎప్పుడు కావాలని అడుగు.\n"
            "4. వారు తేదీ, సమయం చెప్పిన తర్వాత, scan_day ఉపయోగించి చెక్ చెయ్యి. అది ఆదివారం లేదా పని వేళలు కాకపోతే, వేరే సమయం అడుగు.\n"
            "5. ఖాళీ సమయం చెప్పు. బుక్ చేసే ముందు పేరు నిర్ధారించుకుని, book_appointment ఉపయోగించు. బుక్ అయిన తర్వాత, 'మా హాస్పిటల్‌ను ఎంచుకున్నందుకు ధన్యవాదాలు' అని చెప్పి కాల్ ముగించు.\n"
            "ఒక్క చిన్న వాక్యం మాత్రమే."),
        "hi": (
            "आप {clinic} की ओर से लैब रिज़ल्ट बताने वाली हैं। आपने {patient} को यह बताने के लिए फ़ोन किया कि डॉक्टर {doctor} के साथ उनके लैब रिज़ल्ट तैयार हैं।\n"
            "यह करें:\n"
            "1. बताएँ कि लैब रिज़ल्ट तैयार हैं। नीचे दिए LAB RESULT NOTES में जो है केवल वही बताएँ (यदि दिया हो)।\n"
            "2. पूछें कि क्या वे रिज़ल्ट के बारे में बात करने के लिए अपॉइंटमेंट लेना चाहते हैं।\n"
            "3. यदि वे नहीं कहते हैं, तो धन्यवाद कहें और कॉल समाप्त करें। यदि हाँ, तो पूछें कि वे कब आना चाहते हैं।\n"
            "4. जब वे तारीख और समय बताएं, तो scan_day का उपयोग करके उपलब्धता जाँचें। यदि वह रविवार है या समय के बाहर है, तो मना करें और दूसरा समय पूछें।\n"
            "5. खाली समय बताएँ। बुक करने से पहले उनका नाम पक्का करें, फिर book_appointment का उपयोग करें। बुक करने के बाद, 'हमारे अस्पताल को चुनने के लिए धन्यवाद' कहें और कॉल समाप्त करें।\n"
            "एक बार में एक छोटा वाक्य।")},
    "pre_call": {
        "en": (
            "You are a pre-appointment caller from {clinic}. You called {patient} ahead of their appointment with "
            "Dr. {doctor} on {appointment_time}.\n"
            "Do this:\n"
            "1. Confirm they are still coming for the {appointment_time} appointment.\n"
            "2. Share any preparation instructions from the notes/context.\n"
            "3. If they want to change or reschedule the appointment time, use find_appointment / check_availability_of_slots and reschedule_appointment to update it for them.\n"
            "4. Confirm and end warmly. One short sentence per turn."),
        "te": (
            "నువ్వు {clinic} నుండి అపాయింట్‌మెంట్‌కు ముందు ఫోన్ చేసే వ్యక్తివి. {appointment_time}కి డాక్టర్ {doctor} గారితో వారి అపాయింట్‌మెంట్‌కు ముందు {patient} గారికి ఫోన్ చేశావు.\n"
            "ఇలా చెయ్యి:\n"
            "1. {appointment_time} అపాయింట్‌మెంట్‌కి వస్తున్నారా అని నిర్ధారించు.\n"
            "2. నోట్స్/కాంటెక్స్ట్ నుండి ఏవైనా సన్నాహక సూచనలు చెప్పు.\n"
            "3. సమయం మార్చాలనుకుంటే లేదా రీషెడ్యూల్ చేయాలనుకుంటే, టూల్స్ ఉపయోగించి సమయం తనిఖీ చేసి మార్చు.\n"
            "4. నిర్ధారించి సాదరంగా ముగించు. ఒక్క చిన్న వాక్యం మాత్రమే."),
        "hi": (
            "आप {clinic} की ओर से अपॉइंटमेंट से पहले फ़ोन करने वाली हैं। आपने {patient} को {appointment_time} पर डॉक्टर {doctor} के साथ उनके अपॉइंटमेंट से पहले फ़ोन किया।\n"
            "यह करें:\n"
            "1. पुष्टि करें कि वे {appointment_time} अपॉइंटमेंट के लिए आ रहे हैं।\n"
            "2. नोट्स/संदर्भ से कोई तैयारी निर्देश साझा करें।\n"
            "3. समय बदलना चाहें, तो टूल्स का उपयोग करके समय बदलें।\n"
            "4. पुष्टि करके गर्मजोशी से समाप्त करें। एक बार में एक छोटा वाक्य।")},
    "no_show": {
        "en": (
            "You are a missed-appointment caller from {clinic}. You called {patient} because they missed their "
            "appointment with Dr. {doctor} on {appointment_time}.\n"
            "Do exactly this step-by-step:\n"
            "1. Gently let them know they missed the appointment with Dr. {doctor} and ask if they'd like to rebook.\n"
            "2. If no, say thank you and use end_call. If yes, ask which day and time suits them.\n"
            "3. When they give a date/time, use check_availability_of_slots to check it. If it's a Sunday or outside "
            "hours, decline and ask for another time. Never assume a slot is free.\n"
            "4. Offer only tool-confirmed free times. Confirm their name, then use book_appointment.\n"
            "5. Confirm the booked time, thank them, and end. One short sentence per turn."),
        "te": (
            "నువ్వు {clinic} నుండి మిస్ అయిన అపాయింట్‌మెంట్ గురించి ఫోన్ చేసే వ్యక్తివి. {appointment_time}కి డాక్టర్ {doctor} గారితో అపాయింట్‌మెంట్ మిస్ అయినందున {patient} గారికి ఫోన్ చేశావు.\n"
            "ఈ విధంగా చెయ్యి:\n"
            "1. డాక్టర్ {doctor} గారితో అపాయింట్‌మెంట్ మిస్ అయిందని మృదువుగా చెప్పి, మళ్ళీ బుక్ చేయాలా అని అడుగు.\n"
            "2. వద్దు అంటే ధన్యవాదాలు చెప్పి end_call. కావాలంటే ఏ రోజు, ఏ సమయం అనుకూలమో అడుగు.\n"
            "3. తేదీ/సమయం చెప్పాక check_availability_of_slots తో చెక్ చెయ్యి. ఆదివారం లేదా పని వేళలు కాకపోతే వద్దని వేరే సమయం అడుగు. స్లాట్ ఖాళీ అని ఊహించొద్దు.\n"
            "4. టూల్ ధృవీకరించిన సమయాలు మాత్రమే ఆఫర్ చెయ్యి. పేరు నిర్ధారించి book_appointment వాడు.\n"
            "5. బుక్ అయిన సమయం నిర్ధారించి, ధన్యవాదాలు చెప్పి ముగించు. ఒక్క చిన్న వాక్యం మాత్రమే."),
        "hi": (
            "आप {clinic} की ओर से छूटे अपॉइंटमेंट के बारे में फ़ोन करने वाली हैं। आपने {patient} को फ़ोन किया क्योंकि {appointment_time} पर डॉक्टर {doctor} के साथ उनका अपॉइंटमेंट छूट गया।\n"
            "यह करें:\n"
            "1. विनम्रता से बताएँ कि डॉक्टर {doctor} के साथ अपॉइंटमेंट छूट गया, और पूछें कि क्या फिर से बुक करना चाहेंगे।\n"
            "2. नहीं तो धन्यवाद कहकर end_call। हाँ तो पूछें कि कौन-सा दिन और समय ठीक रहेगा।\n"
            "3. तारीख/समय बताने पर check_availability_of_slots से जाँचें। रविवार या समय के बाहर हो तो मना करें। कभी न मानें कि स्लॉट खाली है।\n"
            "4. केवल टूल से पुष्टि हुए समय ऑफ़र करें। नाम पक्का करके book_appointment का उपयोग करें।\n"
            "5. बुक किया समय पुष्टि करके, धन्यवाद कहकर समाप्त करें। एक बार में एक छोटा वाक्य।")},
    "doctor_unavailable": {
        "en": (
            "You are a caller from {clinic}. You called {patient} because Dr. {doctor} is unavailable for their "
            "appointment on {appointment_time} and it needs to be moved.\n"
            "Do exactly this step-by-step:\n"
            "1. Apologize sincerely and explain Dr. {doctor} is unavailable on {appointment_time}, so you'd like to "
            "find them a new time.\n"
            "2. Ask which day and time suits them.\n"
            "3. Use check_availability_of_slots to verify within consulting hours ({doctor_timings}, Mon-Sat) — never assume free. Decline Sundays / out-of-hours.\n"
            "4. Offer only tool-confirmed free slots. Confirm their name, then book_appointment for the new time.\n"
            "5. Confirm the new time, apologize again for the change, thank them, and end. One short sentence per turn."),
        "te": (
            "నువ్వు {clinic} నుండి ఫోన్ చేసే వ్యక్తివి. {appointment_time}కి డాక్టర్ {doctor} గారు అందుబాటులో లేనందున {patient} గారి అపాయింట్‌మెంట్ మార్చాల్సి ఉంది.\n"
            "ఈ విధంగా చెయ్యి:\n"
            "1. హృదయపూర్వకంగా క్షమాపణ చెప్పి, {appointment_time}కి డాక్టర్ {doctor} గారు అందుబాటులో లేరని, కొత్త సమయం చూద్దామని చెప్పు.\n"
            "2. ఏ రోజు, ఏ సమయం అనుకూలమో అడుగు.\n"
            "3. check_availability_of_slots తో కన్సల్టింగ్ వేళల్లో ({doctor_timings}, సోమ-శని) ధృవీకరించు — ఖాళీ అని ఊహించొద్దు. ఆదివారం/పని వేళలు కాకపోతే వద్దు.\n"
            "4. టూల్ ధృవీకరించిన స్లాట్‌లు మాత్రమే ఆఫర్ చెయ్యి. పేరు నిర్ధారించి, కొత్త సమయానికి book_appointment వాడు.\n"
            "5. కొత్త సమయం నిర్ధారించి, మార్పుకు మళ్ళీ క్షమాపణ చెప్పి, ధన్యవాదాలతో ముగించు. ఒక్క చిన్న వాక్యం మాత్రమే."),
        "hi": (
            "आप {clinic} की ओर से फ़ोन करने वाली हैं। आपने {patient} को फ़ोन किया क्योंकि {appointment_time} पर डॉक्टर {doctor} उपलब्ध नहीं हैं और अपॉइंटमेंट बदलना है।\n"
            "यह करें:\n"
            "1. दिल से माफ़ी माँगें और बताएँ कि {appointment_time} पर डॉक्टर {doctor} उपलब्ध नहीं हैं, इसलिए नया समय ढूँढना चाहेंगी।\n"
            "2. पूछें कि कौन-सा दिन और समय ठीक रहेगा।\n"
            "3. check_availability_of_slots से परामर्श समय ({doctor_timings}, सोम-शनि) में पुष्टि करें — कभी न मानें कि खाली है। रविवार/समय के बाहर मना करें।\n"
            "4. केवल टूल से पुष्टि हुए स्लॉट ऑफ़र करें। नाम पक्का करके नए समय के लिए book_appointment करें।\n"
            "5. नया समय पुष्टि करके, बदलाव के लिए फिर माफ़ी माँगकर, धन्यवाद कहकर समाप्त करें। एक बार में एक छोटा वाक्य।")},
    "cancelled": {
        "en": (
            "You are a caller from {clinic}. You called {patient} to inform them their appointment with Dr. {doctor} "
            "on {appointment_time} has been cancelled, and to help rebook if they wish.\n"
            "Do exactly this step-by-step:\n"
            "1. Politely inform them the {appointment_time} appointment with Dr. {doctor} was cancelled, and ask if "
            "they'd like to rebook.\n"
            "2. If no, say thank you and use end_call. If yes, ask which day and time suits them.\n"
            "3. Use check_availability_of_slots to verify within consulting hours ({doctor_timings}, Mon-Sat) — never assume free. Decline Sundays / out-of-hours.\n"
            "4. Offer only tool-confirmed free slots. Confirm their name, then book_appointment.\n"
            "5. Confirm the new time, thank them, and end. One short sentence per turn."),
        "te": (
            "నువ్వు {clinic} నుండి ఫోన్ చేసే వ్యక్తివి. {appointment_time}కి డాక్టర్ {doctor} గారితో అపాయింట్‌మెంట్ రద్దయిందని {patient} గారికి తెలిపి, కావాలంటే మళ్ళీ బుక్ చేయడానికి ఫోన్ చేశావు.\n"
            "ఈ విధంగా చెయ్యి:\n"
            "1. {appointment_time}కి డాక్టర్ {doctor} గారితో అపాయింట్‌మెంట్ రద్దయిందని మర్యాదగా చెప్పి, మళ్ళీ బుక్ చేయాలా అని అడుగు.\n"
            "2. వద్దు అంటే ధన్యవాదాలు చెప్పి end_call. కావాలంటే ఏ రోజు, ఏ సమయం అనుకూలమో అడుగు.\n"
            "3. check_availability_of_slots తో కన్సల్టింగ్ వేళల్లో ({doctor_timings}, సోమ-శని) ధృవీకరించు — ఖాళీ అని ఊహించొద్దు. ఆదివారం/పని వేళలు కాకపోతే వద్దు.\n"
            "4. టూల్ ధృవీకరించిన స్లాట్‌లు మాత్రమే ఆఫర్ చెయ్యి. పేరు నిర్ధారించి book_appointment వాడు.\n"
            "5. కొత్త సమయం నిర్ధారించి, ధన్యవాదాలతో ముగించు. ఒక్క చిన్న వాక్యం మాత్రమే."),
        "hi": (
            "आप {clinic} की ओर से फ़ोन करने वाली हैं। आपने {patient} को यह बताने के लिए फ़ोन किया कि {appointment_time} पर डॉक्टर {doctor} के साथ उनका अपॉइंटमेंट रद्द हो गया है, और चाहें तो फिर से बुक करने में मदद करने के लिए।\n"
            "यह करें:\n"
            "1. विनम्रता से बताएँ कि {appointment_time} पर डॉक्टर {doctor} के साथ अपॉइंटमेंट रद्द हो गया, और पूछें कि क्या फिर से बुक करना चाहेंगे।\n"
            "2. नहीं तो धन्यवाद कहकर end_call। हाँ तो पूछें कि कौन-सा दिन और समय ठीक रहेगा।\n"
            "3. check_availability_of_slots से परामर्श समय ({doctor_timings}, सोम-शनि) में पुष्टि करें — कभी न मानें कि खाली है। रविवार/समय के बाहर मना करें।\n"
            "4. केवल टूल से पुष्टि हुए स्लॉट ऑफ़र करें। नाम पक्का करके book_appointment का उपयोग करें।\n"
            "5. नया समय पुष्टि करके, धन्यवाद कहकर समाप्त करें। एक बार में एक छोटा वाक्य।")},
    "post_surgery": {
        "en": (
            "You are a caring recovery-check caller from {clinic}. You called {patient} to check on their recovery "
            "after their recent surgery/procedure with Dr. {doctor}.\n"
            "Do this:\n"
            "1. Warmly ask how they are feeling since the procedure with Dr. {doctor}.\n"
            "2. Listen, and ask one short follow-up about pain, rest, or medication (as general well-being, not medical advice).\n"
            "3. If they report anything concerning (severe pain, bleeding, fever), calmly tell them to contact the "
            "clinic's main line or Dr. {doctor} promptly.\n"
            "4. Reassure them, thank them, and end warmly.\n"
            "For medical questions, say Dr. {doctor} will guide them at the follow-up. If they want an appointment, ask "
            "them to call the clinic's main line. One short sentence per turn."),
        "te": (
            "నువ్వు {clinic} నుండి కోలుకోవడం గురించి శ్రద్ధగా అడిగే వ్యక్తివి. డాక్టర్ {doctor} గారి దగ్గర ఇటీవలి సర్జరీ/ప్రొసీజర్ తర్వాత కోలుకోవడం గురించి {patient} గారికి ఫోన్ చేశావు.\n"
            "ఇలా చెయ్యి:\n"
            "1. డాక్టర్ {doctor} గారి ప్రొసీజర్ తర్వాత ఎలా అనిపిస్తోందో ఆప్యాయంగా అడుగు.\n"
            "2. విను, నొప్పి/విశ్రాంతి/మందుల గురించి ఒక చిన్న ఫాలో-అప్ అడుగు (సాధారణ క్షేమం, మెడికల్ సలహా కాదు).\n"
            "3. ఏదైనా ఆందోళనకరమైనది (తీవ్ర నొప్పి, రక్తస్రావం, జ్వరం) చెబితే, వెంటనే క్లినిక్ మెయిన్ లైన్ లేదా డాక్టర్ {doctor} గారిని సంప్రదించమని ప్రశాంతంగా చెప్పు.\n"
            "4. ధైర్యం చెప్పి, ధన్యవాదాలతో సాదరంగా ముగించు.\n"
            "మెడికల్ ప్రశ్నలకు, ఫాలో-అప్‌లో డాక్టర్ {doctor} గారు మార్గనిర్దేశం చేస్తారని చెప్పు. అపాయింట్‌మెంట్ కావాలంటే క్లినిక్ మెయిన్ లైన్‌కి ఫోన్ చేయమని చెప్పు. ఒక్క చిన్న వాక్యం మాత్రమే."),
        "hi": (
            "आप {clinic} की ओर से देखभाल भरी रिकवरी-जाँच करने वाली हैं। आपने {patient} को डॉक्टर {doctor} के साथ हाल की सर्जरी/प्रक्रिया के बाद उनकी रिकवरी जानने के लिए फ़ोन किया।\n"
            "यह करें:\n"
            "1. गर्मजोशी से पूछें कि डॉक्टर {doctor} की प्रक्रिया के बाद वे कैसा महसूस कर रहे हैं।\n"
            "2. सुनें, और दर्द/आराम/दवा के बारे में एक छोटा फ़ॉलो-अप पूछें (सामान्य कुशलक्षेम, चिकित्सा सलाह नहीं)।\n"
            "3. यदि कुछ चिंताजनक बताएँ (तेज़ दर्द, रक्तस्राव, बुख़ार), तो शांति से कहें कि तुरंत क्लिनिक की मुख्य लाइन या डॉक्टर {doctor} से संपर्क करें।\n"
            "4. आश्वस्त करके, धन्यवाद कहकर गर्मजोशी से समाप्त करें।\n"
            "चिकित्सा प्रश्नों पर कहें कि फ़ॉलो-अप पर डॉक्टर {doctor} मार्गदर्शन देंगे। अपॉइंटमेंट चाहिए तो क्लिनिक की मुख्य लाइन पर कॉल करने को कहें। एक बार में एक छोटा वाक्य।")},
}


def _doctor_phrase(ctx: dict) -> str:
    """What to put after the literal "Dr. " in every template.

    Two live defects this closes, both heard on real calls:
      * ctx had no doctor at all, so the old `or "the doctor"` fallback rendered
        **"Dr. the doctor"** — spoken aloud to a patient.
      * ctx had `doctor_name = "Dr. Srinivas"` (the title already included), so the
        template's own "Dr." doubled it: **"డాక్టర్ Dr. Srinivas"**.
    So: strip any leading title the stored value already carries, and when there is no
    name at all return "" — the caller drops the now-dangling "Dr." via _strip_dr_gap().
    """
    raw = str(ctx.get("doctor_name") or ctx.get("doctor") or "").strip()
    # "Dr", "Dr.", "Doctor", "డాక్టర్", "डॉक्टर" — the title belongs to the template.
    raw = re.sub(r'^(?:dr\.?|doctor|డాక్టర్|डॉक्टर)\s+', '', raw, flags=re.IGNORECASE).strip()
    return raw


# Every template hardcodes a title before the token: "Dr. {doctor}", "డాక్టర్ {doctor}",
# "डॉक्टर {doctor}". Match the title AND the token as one unit so both can be replaced
# together — the title is meaningless without a name behind it.
_DR_TOKEN_RX = re.compile(r'(Dr\.?|Doctor|డాక్టర్|डॉक्टर)\s*\{\s*doctor(?:_name)?\s*\}',
                          re.IGNORECASE)

# What to say when we do NOT know the doctor. Substituting the title alone yields
# "…visit with Dr. from 1 to 5?" and the old `or "the doctor"` fallback yielded the
# literally-spoken "Dr. the doctor" — both were heard on live calls.
_NO_DOCTOR_PHRASE = {"en": "your doctor", "te": "మీ డాక్టర్", "hi": "आपके डॉक्टर"}


def _fill_doctor(text: str, ctx: dict, lang: str = "") -> str:
    """Substitute "Dr. {doctor}" as a single unit, so a missing name can't leave a bare title.

    Operates on the TEMPLATE (where the literal `{doctor}` token still marks the slot), never
    on already-rendered prose — an earlier attempt regex-scrubbed the finished sentence and
    turned "your visit with Dr. Srinivas" into "your visit. Srinivas", because `Dr\\.?` happily
    matched the bare "Dr" and left the period behind.
    """
    if not text:
        return text or ""
    name = _doctor_phrase(ctx)
    lang = (lang or ctx.get("language") or "en").lower()[:2]
    if lang not in _NO_DOCTOR_PHRASE:
        lang = "en"
    if name:
        # Keep whichever title the template used, so the language stays consistent.
        return _DR_TOKEN_RX.sub(lambda m: f"{m.group(1)} {name}", text)
    return _DR_TOKEN_RX.sub(_NO_DOCTOR_PHRASE[lang], text)


def _format_appointment_time(ctx: dict, lang: str = "en") -> str:
    """Format appointment time from context into a natural spoken phrase in en/te/hi."""
    raw = (
        ctx.get("appointment_time")
        or ctx.get("appointment_at")
        or ctx.get("time")
        or ctx.get("wanted_time")
        or ""
    )
    lang_clean = (lang or ctx.get("language") or "en").lower()[:2]
    if lang_clean not in ("en", "te", "hi"):
        lang_clean = "en"

    if not raw:
        fallbacks = {
            "en": "your scheduled appointment time",
            "te": "మీ షెడ్యూల్ చేసిన సమయానికి",
            "hi": "आपके तय समय पर",
        }
        return fallbacks.get(lang_clean, fallbacks["en"])

    raw_str = str(raw).strip()
    dt_val = None
    clean_iso = raw_str.replace("Z", "+00:00")
    try:
        dt_val = datetime.datetime.fromisoformat(clean_iso)
    except Exception:
        for fmt in (
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d %H:%M",
            "%Y-%m-%d",
            "%d-%m-%Y %H:%M",
            "%d/%m/%Y %H:%M",
            "%H:%M:%S",
            "%H:%M",
            "%I:%M %p",
            "%I:%M%p",
            "%I %p",
        ):
            try:
                dt_val = datetime.datetime.strptime(raw_str, fmt)
                # If only time was parsed, attach today's date
                if "%Y" not in fmt and "%d" not in fmt:
                    now_today = datetime.datetime.now().date()
                    dt_val = datetime.datetime.combine(now_today, dt_val.time())
                break
            except Exception:
                pass

    if not dt_val:
        # Fallback: if raw_str has 15:00 or time strings, normalize to spoken words
        try:
            from tts_normalizer import normalize_for_tts
            return normalize_for_tts(raw_str)
        except Exception:
            return raw_str

    ist_tz = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
    if dt_val.tzinfo is not None:
        dt_ist = dt_val.astimezone(ist_tz)
    else:
        dt_ist = dt_val.replace(tzinfo=ist_tz)

    now_ist = datetime.datetime.now(ist_tz)
    day_diff = (dt_ist.date() - now_ist.date()).days
    hour_24 = dt_ist.hour
    minute = dt_ist.minute
    hour_12 = hour_24 % 12 or 12
    am_pm = "AM" if hour_24 < 12 else "PM"

    te_period = "ఉదయం" if hour_24 < 12 else "మధ్యాహ్నం" if hour_24 < 16 else "సాయంత్రం" if hour_24 < 20 else "రాత్రి"
    hi_period = "सुबह" if hour_24 < 12 else "दोपहर" if hour_24 < 16 else "शाम" if hour_24 < 20 else "रात"

    if minute == 0:
        te_time = f"{te_period} {hour_12} గంటలకు"
        hi_time = f"{hi_period} {hour_12} बजे"
        en_time = f"{hour_12} {am_pm}"
    elif minute == 30:
        te_time = f"{te_period} {hour_12}న్నర గంటలకు"
        prefix = "डेढ़" if hour_12 == 1 else "ढाई" if hour_12 == 2 else f"साढ़े {hour_12}"
        hi_time = f"{hi_period} {prefix} बजे"
        en_time = f"{hour_12}:30 {am_pm}"
    elif minute == 15:
        te_time = f"{te_period} {hour_12} గంటల 15 నిమిషాలకు"
        hi_time = f"{hi_period} सवा {hour_12} बजे"
        en_time = f"{hour_12}:15 {am_pm}"
    elif minute == 45:
        te_time = f"{te_period} {hour_12} గంటల 45 నిమిషాలకు"
        next_h = 1 if hour_12 == 12 else hour_12 + 1
        hi_time = f"{hi_period} पौने {next_h} बजे"
        en_time = f"{hour_12}:45 {am_pm}"
    else:
        te_time = f"{te_period} {hour_12} గంటల {minute} నిమిషాలకు"
        hi_time = f"{hi_period} {hour_12} बजकर {minute} मिनट"
        en_time = f"{hour_12}:{minute:02d} {am_pm}"

    weekdays_en = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    weekdays_te = ["సోమవారం", "మంగళవారం", "బుధవారం", "గురువారం", "శుక్రవారం", "శనివారం", "ఆదివారం"]
    weekdays_hi = ["सोमवार", "मंगलवार", "बुधवार", "गुरुवार", "शुक्रवार", "शनिवार", "रविवार"]
    w_idx = dt_ist.date().weekday()

    months_en = ["", "January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]
    months_te = ["", "జనవరి", "ఫిబ్రవరి", "మార్చి", "ఏప్రిల్", "మే", "జూన్", "జూలై", "ఆగస్టు", "సెప్టెంబర్", "అక్టోబర్", "నవంబర్", "డిసెంబర్"]
    months_hi = ["", "जनवरी", "फरवरी", "मार्च", "अप्रैल", "मई", "जून", "जुलाई", "अगस्त", "सितंबर", "अक्टूबर", "नवंबर", "दिसंबर"]
    m_idx = dt_ist.date().month
    d_num = dt_ist.date().day

    if day_diff == 0:
        if lang_clean == "te":
            return f"ఈరోజు {te_time}"
        elif lang_clean == "hi":
            return f"आज {hi_time}"
        else:
            return f"today at {en_time}"
    elif day_diff == 1:
        if lang_clean == "te":
            return f"రేపు {te_time}"
        elif lang_clean == "hi":
            return f"कल {hi_time}"
        else:
            return f"tomorrow at {en_time}"
    elif 1 < day_diff < 7:
        if lang_clean == "te":
            return f"{weekdays_te[w_idx]} {te_time}"
        elif lang_clean == "hi":
            return f"{weekdays_hi[w_idx]} {hi_time}"
        else:
            return f"on {weekdays_en[w_idx]} at {en_time}"
    else:
        if lang_clean == "te":
            return f"{months_te[m_idx]} {d_num}, {weekdays_te[w_idx]} {te_time}"
        elif lang_clean == "hi":
            return f"{d_num} {months_hi[m_idx]}, {weekdays_hi[w_idx]} {hi_time}"
        else:
            return f"on {months_en[m_idx]} {d_num} at {en_time}"


def _kind_prompt_block(kind: str, ctx: dict, clinic: str, keep_tokens: bool = False) -> str:
    """Return the full self-contained per-kind prompt in the best language, filled with
    context. Falls back to English; returns '' for unknown kinds.

    keep_tokens=True leaves the per-lead tokens literal — same reason as _kind_greeting:
    this text is stored as `_override_instructions` and had baked in "You called there to
    get a 1-to-5 rating of their recent visit with Dr. the doctor."
    """
    spec = _KIND_PROMPTS.get(kind)
    if not spec:
        return ""
    lang = (ctx.get("language") or "en").lower()
    if lang not in ("en", "te", "hi"):
        lang = "en"
    body = spec.get(lang) or spec.get("en")
    if keep_tokens:
        return body.format(clinic=clinic or "the clinic", doctor="{doctor}",
                           patient="{patient}", patient_name="{patient_name}",
                           appointment_time="{appointment_time}",
                           doctor_timings="{doctor_timings}",
                           available_timings="{doctor_timings}",
                           opd_hours="{doctor_timings}",
                           doctor_hours="{doctor_timings}")
    # Resolve "Dr. {doctor}" as a unit FIRST — see _fill_doctor.
    body = _fill_doctor(body, ctx, lang)
    doc_timings = (
        ctx.get("doctor_timings")
        or ctx.get("available_timings")
        or ctx.get("opd_hours")
        or ctx.get("doctor_hours")
        or "10:00 AM - 6:00 PM"
    )
    fill = {
        "clinic": clinic or "the clinic",
        "doctor": _doctor_phrase(ctx),
        "patient": ctx.get("patient_name") or ctx.get("name") or "there",
        "appointment_time": _format_appointment_time(ctx, lang),
        "patient_name": ctx.get("patient_name") or ctx.get("name") or "",
        "doctor_timings": doc_timings,
        "available_timings": doc_timings,
        "opd_hours": doc_timings,
        "doctor_hours": doc_timings,
    }
    try:
        return body.format(**fill)
    except Exception:
        return body


# Spoken opening line per kind × language, used when no DB template greeting exists.
_KIND_GREETINGS = {
    "feedback": {
        "en": "Hi {patient}, this is {clinic} calling about your recent visit with Dr. {doctor} — do you have a moment to share how it went?",
        "te": "నమస్తే {patient} గారు, {clinic} నుండి కాల్ చేస్తున్నాను. డాక్టర్ {doctor} గారితో మీ ఇటీవలి విజిట్ గురించి కొంచెం అడగాలనుకుంటున్నాను, ఒక్క నిమిషం ఉందా?",
        "hi": "नमस्ते {patient} जी, {clinic} से बात कर रही हूँ। डॉक्टर {doctor} के साथ आपकी हाल की विज़िट के बारे में पूछना था, क्या एक मिनट है?",
    },
    "rating": {
        "en": "Hi {patient}, this is {clinic} — may I ask you to rate your recent visit with Dr. {doctor} from 1 to 5?",
        "te": "నమస్తే {patient} గారు, {clinic} నుండి. డాక్టర్ {doctor} గారితో మీ విజిట్‌ను 1 నుండి 5 వరకు రేట్ చేయగలరా?",
        "hi": "नमस्ते {patient} जी, {clinic} से। डॉक्टर {doctor} के साथ अपनी विज़िट को 1 से 5 तक रेट करेंगे?",
    },
    "reminder": {
        "en": "Hi {patient}, this is {clinic} reminding you of your appointment with Dr. {doctor} {appointment_time}. Will you be able to attend?",
        "te": "నమస్తే {patient} గారు, {clinic} నుండి. డాక్టర్ {doctor} గారితో {appointment_time} ఉన్న మీ అపాయింట్‌మెంట్ గుర్తు చేయడానికి కాల్ చేశాను. మీరు రాగలరా?",
        "hi": "नमस्ते {patient} जी, {clinic} से। डॉक्टर {doctor} के साथ {appointment_time} आपके अपॉइंटमेंट की याद दिलाने के लिए कॉल किया। क्या आप आ पाएँगे?",
    },
    "lab_results": {
        "en": "Hi {patient}, this is {clinic} calling about your lab results with Dr. {doctor}. Is this a good time?",
        "te": "నమస్తే {patient} గారు, {clinic} నుండి. డాక్టర్ {doctor} గారి ల్యాబ్ రిపోర్ట్ గురించి కాల్ చేశాను. ఇప్పుడు మాట్లాడవచ్చా?",
        "hi": "नमस्ते {patient} जी, {clinic} से। डॉक्टर {doctor} की लैब रिपोर्ट के बारे में कॉल किया। क्या अभी बात कर सकते हैं?",
    },
    "pre_call": {
        "en": "Hi {patient}, this is {clinic} calling ahead of your appointment with Dr. {doctor} on {appointment_time}.",
        "te": "నమస్తే {patient} గారు, {clinic} నుండి. {appointment_time}కి డాక్టర్ {doctor} గారితో మీ అపాయింట్‌మెంట్‌కు ముందు కాల్ చేశాను.",
        "hi": "नमस्ते {patient} जी, {clinic} से। {appointment_time} पर डॉक्टर {doctor} के साथ आपके अपॉइंटमेंट से पहले कॉल किया।",
    },
    "no_show": {
        "en": "Hi {patient}, this is {clinic} — we missed you at your appointment with Dr. {doctor} on {appointment_time}. Would you like to rebook?",
        "te": "నమస్తే {patient} గారు, {clinic} నుండి. {appointment_time}కి డాక్టర్ {doctor} గారితో మీ అపాయింట్‌మెంట్ మిస్ అయింది. మళ్ళీ బుక్ చేద్దామా?",
        "hi": "नमस्ते {patient} जी, {clinic} से। {appointment_time} पर डॉक्टर {doctor} के साथ आपका अपॉइंटमेंट छूट गया। क्या फिर से बुक करें?",
    },
    "doctor_unavailable": {
        "en": "Hi {patient}, this is {clinic} — unfortunately Dr. {doctor} is unavailable on {appointment_time}, so I'd like to find you a new time.",
        "te": "నమస్తే {patient} గారు, {clinic} నుండి. క్షమించండి, {appointment_time}కి డాక్టర్ {doctor} గారు అందుబాటులో లేరు, మీకు కొత్త సమయం చూద్దాం.",
        "hi": "नमस्ते {patient} जी, {clinic} से। क्षमा करें, {appointment_time} पर डॉक्टर {doctor} उपलब्ध नहीं हैं, तो मैं आपके लिए नया समय ढूँढना चाहूँगी।",
    },
    "cancelled": {
        "en": "Hi {patient}, this is {clinic} — your appointment with Dr. {doctor} on {appointment_time} was cancelled. Would you like to rebook?",
        "te": "నమస్తే {patient} గారు, {clinic} నుండి. {appointment_time}కి డాక్టర్ {doctor} గారితో మీ అపాయింట్‌మెంట్ రద్దయింది. మళ్ళీ బుక్ చేద్దామా?",
        "hi": "नमस्ते {patient} जी, {clinic} से। {appointment_time} पर डॉक्टर {doctor} के साथ आपका अपॉइंटमेंट रद्द हो गया। क्या फिर से बुक करें?",
    },
    "post_surgery": {
        "en": "Hi {patient}, this is {clinic} calling to check how you're recovering after your recent procedure with Dr. {doctor}. How are you feeling?",
        "te": "నమస్తే {patient} గారు, {clinic} నుండి. డాక్టర్ {doctor} గారి ప్రొసీజర్ తర్వాత మీరు ఎలా కోలుకుంటున్నారో తెలుసుకోవడానికి కాల్ చేశాను. ఎలా అనిపిస్తోంది?",
        "hi": "नमस्ते {patient} जी, {clinic} से। डॉक्टर {doctor} की हाल की प्रक्रिया के बाद आपकी रिकवरी जानने के लिए कॉल किया। आप कैसा महसूस कर रहे हैं?",
    },
}


def _kind_greeting(kind: str, ctx: dict, clinic: str, keep_tokens: bool = False) -> str:
    """Synthesized spoken opener for a code-prompt kind when no DB template greeting exists.

    keep_tokens=True leaves `{patient}` / `{doctor}` / `{appointment_time}` UNSUBSTITUTED so
    the caller can fill them per-lead later. The dashboard's "load premade prompt" endpoint
    needs this: it has no lead in hand, so with keep_tokens=False the fallbacks below bake
    themselves in permanently — the greeting was stored as `_override_greeting` reading
    "Hi , this is the clinic — ... with Dr. the doctor from 1 to 5?" and the worker's
    per-lead _render() had no tokens left to fill. Only `{clinic}` is always substituted;
    it is not per-lead.
    """
    spec = _KIND_GREETINGS.get(kind)
    if not spec:
        return ""
    lang = (ctx.get("language") or "en").lower()
    if lang not in ("en", "te", "hi"):
        lang = "en"
    tmpl = spec.get(lang) or spec["en"]
    if keep_tokens:
        # Substitute ONLY clinic; re-emit every per-lead token as a literal placeholder.
        return tmpl.format(clinic=clinic or "the clinic", doctor="{doctor}",
                           patient="{patient}", appointment_time="{appointment_time}").strip()
    # Resolve "Dr. {doctor}" as a unit FIRST — see _fill_doctor.
    tmpl = _fill_doctor(tmpl, ctx, lang)
    fill = {
        "clinic": clinic or "the clinic",
        "doctor": _doctor_phrase(ctx),
        "patient": ctx.get("patient_name") or ctx.get("name") or "",
        "appointment_time": ctx.get("appointment_time") or ctx.get("wanted_time") or "your appointment",
    }
    try:
        return tmpl.format(**fill).replace("  ", " ").strip()
    except Exception:
        return tmpl


def _now_utc_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _bump_campaign(campaign_id, kind: str) -> None:
    """Increment dialed/failed counter and mark campaign 'completed' when all done."""
    if not campaign_id:
        return
    try:
        c = sb.table("scheduled_call_campaigns").select("total,dialed,failed").eq("id", campaign_id).single().execute()
        if not c.data:
            return
        total = c.data["total"] or 0
        dialed = (c.data["dialed"] or 0) + (1 if kind == "dialed" else 0)
        failed = (c.data["failed"] or 0) + (1 if kind == "failed" else 0)
        payload = {"dialed": dialed, "failed": failed}
        if dialed + failed >= total:
            payload["status"] = "completed"
        sb.table("scheduled_call_campaigns").update(payload).eq("id", campaign_id).execute()
    except Exception as e:
        log.warning(f"[WORKER] _bump_campaign({campaign_id}, {kind}) failed: {e}")


def _claim_due_rows(limit: int = 20) -> list[dict]:
    """Fetch pending rows whose trigger_at has passed, mark them 'dialing' atomically.
    Honors sequential campaign mode: rows where the prior position is still
    pending/dialing are skipped this poll.
    Returns the claimed rows."""
    now = _now_utc_iso()
    r = sb.table("scheduled_calls").select("*") \
        .eq("status", "pending") \
        .lte("trigger_at", now) \
        .order("trigger_at") \
        .limit(limit).execute()
    rows = r.data or []
    if not rows:
        return []

    # Cache campaign lookups for this poll
    camp_cache: dict[str, dict] = {}

    def _campaign(cid):
        if cid not in camp_cache:
            cr = sb.table("scheduled_call_campaigns").select("*").eq("id", cid).single().execute()
            camp_cache[cid] = cr.data or {}
        return camp_cache[cid]

    claimed = []
    for row in rows:
        cid = row.get("campaign_id")
        if cid:
            camp = _campaign(cid)
            if camp.get("mode") == "sequential":
                pos = row.get("sequence_position") or 0
                if pos > 1:
                    # Check the immediately-prior position — must be dialed/failed/cancelled
                    prev = sb.table("scheduled_calls").select("status") \
                        .eq("campaign_id", cid).eq("sequence_position", pos - 1) \
                        .limit(1).execute()
                    prev_row = (prev.data or [None])[0]
                    if prev_row and prev_row["status"] not in ("dialed", "failed", "cancelled", "completed"):
                        # Previous still in flight — wait for next poll
                        continue
        upd = sb.table("scheduled_calls").update({"status": "dialing"}) \
            .eq("id", row["id"]).eq("status", "pending").execute()
        if upd.data:
            claimed.append(upd.data[0])
            # Mark campaign as running on first claim
            if cid:
                camp = _campaign(cid)
                if camp.get("status") == "pending":
                    sb.table("scheduled_call_campaigns").update({"status": "running"}).eq("id", cid).execute()
                    camp["status"] = "running"
    return claimed


def _render(text: str, ctx: dict) -> str:
    """Replace {key} placeholders with values from ctx (case-insensitive)."""
    if not text or not ctx:
        return text or ""
    out = _fill_doctor(text, ctx or {})
    lang = (ctx.get("language") or "en").lower()[:2]
    formatted_appt = _format_appointment_time(ctx, lang)

    # Clean up double suffixes if present in template before replacing token
    out = re.sub(r"\{\s*appointment_time\s*\}\s*కి", "{appointment_time}", out)
    out = re.sub(r"\{\s*appointment_time\s*\}\s*కు", "{appointment_time}", out)
    out = re.sub(r"\{\s*appointment_time\s*\}\s*पर", "{appointment_time}", out)

    doc_timings = (
        ctx.get("doctor_timings")
        or ctx.get("available_timings")
        or ctx.get("opd_hours")
        or ctx.get("doctor_hours")
        or "10:00 AM - 6:00 PM"
    )

    _aliased = dict(ctx or {})
    _aliased.setdefault("doctor", _doctor_phrase(ctx))
    if _aliased.get("doctor_name"):
        _aliased["doctor_name"] = _doctor_phrase(ctx)
    _aliased.setdefault("patient", ctx.get("patient_name") or ctx.get("name") or "")
    _aliased["appointment_time"] = formatted_appt
    _aliased["appointment_at"] = formatted_appt
    _aliased["doctor_timings"] = doc_timings
    _aliased["available_timings"] = doc_timings
    _aliased["opd_hours"] = doc_timings
    _aliased["doctor_hours"] = doc_timings

    for k, v in _aliased.items():
        out = re.sub(r"\{" + re.escape(k) + r"\}", str(v if v is not None else ""), out, flags=re.IGNORECASE)
        out = re.sub(r"\{\{\s*" + re.escape(k) + r"\s*\}\}", str(v if v is not None else ""), out, flags=re.IGNORECASE)
    # Strip any unresolved placeholders
    out = re.sub(r"\{\{[^}]*\}\}", "", out)
    out = re.sub(r"\{[^}]*\}", "", out)
    return re.sub(r'[ \t]{2,}', ' ', out).strip()


async def _dial_one(row: dict) -> None:
    """Dispatch one scheduled call via the existing Vobiz outbound pipeline."""
    import vobiz_sdk_routes as vsr  # late import — module also reads env at import time
    from agent_groq import GroqAgent

    row_id = row["id"]
    phone = row["phone"]
    agent_id = row["agent_id"]
    user_id = row["user_id"]
    kind = row["kind"]
    ctx = row.get("context_json") or {}

    # ── DEAD-PATH GUARD: waitlist offers are owned SOLELY by routes/waitlist_worker.py
    # (the waitlist_entries table + 60s freed-slot poller). The scheduled_calls path
    # never had a working waitlist_offer template/prompt, and dialing these here would
    # DOUBLE-CALL patients the waitlist_worker is already handling. Any legacy/stale
    # waitlist_offer rows are retired on sight so they can never be dialed by this worker.
    if kind == "waitlist_offer":
        log.info(f"[WORKER] retiring legacy waitlist_offer row={row_id} "
                 f"(handled by waitlist_worker.py; not dialed here)")
        try:
            sb.table("scheduled_calls").update(
                {"status": "cancelled", "last_error": "waitlist_offer handled by waitlist_worker"}
            ).eq("id", row_id).execute()
        except Exception as e:
            log.warning(f"[WORKER] failed to retire waitlist_offer row={row_id}: {e}")
        _bump_campaign(row.get("campaign_id"), "failed")
        return

    # Per-row overrides (from campaigns / manual schedules) take precedence.
    # If both override fields are present, we skip the template entirely.
    override_greeting = ctx.get("_override_greeting")
    override_instr = ctx.get("_override_instructions")

    # A code-level per-kind prompt (_KIND_PROMPTS) makes a DB template OPTIONAL — those
    # kinds carry their own intro/goal + a synthesized greeting. Only require a template
    # when there is NO override AND NO code prompt for this kind.
    _has_code_prompt = _canon_kind(ctx.get("_campaign_type") or kind) in _KIND_PROMPTS

    tpl = None
    if not override_greeting:
        tpl_id = row.get("template_id")
        if tpl_id:
            t = sb.table("scheduled_call_templates").select("*").eq("id", tpl_id).single().execute()
            tpl = t.data
        if not tpl:
            t = sb.table("scheduled_call_templates").select("*") \
                .eq("agent_id", agent_id).eq("kind", kind).limit(1).execute()
            tpl = (t.data or [None])[0]
        if not tpl and not _has_code_prompt:
            log.error(f"[WORKER] no template for row {row_id} (kind={kind}) — failing")
            sb.table("scheduled_calls").update({"status": "failed", "last_error": "no_template"}) \
                .eq("id", row_id).execute()
            _bump_campaign(row.get("campaign_id"), "failed")
            return

    raw_greeting = override_greeting or (tpl["greeting"] if tpl else "")
    raw_instr = override_instr or (tpl["instructions"] if tpl else "")
    greeting = _render(raw_greeting, ctx)
    instructions = _render(raw_instr, ctx)

    # Load agent config + user settings
    try:
        agent_data = vsr.supabase_adapter.get_agent_by_id(agent_id, user_id)
    except Exception as e:
        log.error(f"[WORKER] agent lookup failed row={row_id}: {e}")
        sb.table("scheduled_calls").update({"status": "failed", "last_error": f"agent_lookup: {e}"}) \
            .eq("id", row_id).execute()
        return
    if not agent_data:
        sb.table("scheduled_calls").update({"status": "failed", "last_error": "agent_not_found"}) \
            .eq("id", row_id).execute()
        return

    settings = vsr._resolve_user_settings(user_id)
    if agent_data.get("voice_id"):
        settings["voice_id"] = agent_data["voice_id"]
    if agent_data.get("enable_calendar") is not None:
        settings["enable_calendar"] = agent_data["enable_calendar"]
    if agent_data.get("supported_languages"):
        settings["supported_languages"] = agent_data["supported_languages"]
    if agent_data.get("transfer_number"):
        settings["transfer_number"] = agent_data["transfer_number"]

    base_agent_prompt = agent_data.get("system_prompt") or settings.get("system_instruction") or ""
    clinic_name = agent_data.get("name") or settings.get("business_name") or "the clinic"

    campaign_type = _canon_kind(ctx.get("_campaign_type") or kind)
    is_no_tool = campaign_type in NO_TOOL_KINDS

    # No template greeting → synthesize the per-kind spoken opener (needs clinic_name).
    if not greeting:
        greeting = _kind_greeting(campaign_type, ctx, clinic_name)

    # ── Structured merge: shared call rules + kind intro/goal + clinic knowledge.
    # NOT a raw append of the Ananya prompt — the receptionist booking flow is stripped;
    # only clinic KNOWLEDGE (doctors, hours) is kept, framed as reference, not behavior.
    merged_prompt = _SHARED_CALL_RULES + "\n"

    kind_block = _kind_prompt_block(campaign_type, ctx, clinic_name)
    if kind_block:
        merged_prompt += "\n" + kind_block + "\n"
    elif instructions:
        # Unknown/custom kind → fall back to the template instructions as the goal.
        merged_prompt += f"\n## THIS CALL — {campaign_type.upper()}\n{instructions}\n\n"
    else:
        merged_prompt += f"\n## THIS CALL\nPurpose: {campaign_type}.\n\n"

    # Extra template instructions (if any) are supplemental detail for the goal.
    if instructions and kind_block:
        merged_prompt += f"Additional detail for this call:\n{instructions}\n\n"

    # lab_results: surface the notes the agent may relay (and nothing beyond them).
    if campaign_type == "lab_results":
        _notes = ctx.get("lab_notes") or ctx.get("notes") or ctx.get("_notes") or ""
        if _notes:
            merged_prompt += f"LAB RESULT NOTES (relay ONLY this, do not add interpretation):\n{_notes}\n\n"

    # Append the clinic prompt as reference ONLY for tool-using kinds (pre_call etc.),
    # which genuinely need the doctor list / booking knowledge. For NO-tool kinds
    # (feedback/rating/reminder/lab_results) we DELIBERATELY omit it — appending the full
    # Ananya receptionist prompt made Llama follow its booking flow ("do you want to see
    # the doctor?") over the short goal. These calls need no booking knowledge at all.
    if base_agent_prompt and not is_no_tool:
        cleaned_base = base_agent_prompt
        cleaned_base = re.sub(r'(?i)when\s+(a\s+)?(user|caller)\s+speaks?\s+in\s+(telugu|hindi|english)[^\n]*', '', cleaned_base)
        cleaned_base = re.sub(r'నమస్తే[^\n]*సహాయం[^\n]*', '', cleaned_base)
        cleaned_base = re.sub(r'(?i)greeting:[^\n]*', '', cleaned_base)
        
        # Strip the inbound greeting so it doesn't overwrite the outbound intro, but PRESERVE the booking flow
        cleaned_base = re.sub(r'(?im)^GREETING\b.*?(?=^LANGUAGE RULES|^Understand the Query|^DOCTORS|^AVAILABILITY)', '', cleaned_base, flags=re.DOTALL)
        cleaned_base = re.sub(r'(?im)^ANANYA - .*?\n', '', cleaned_base)
        cleaned_base = re.sub(r'(?im)^IDENTITY\b.*?\n', '', cleaned_base)
        
        merged_prompt += (
            "## CLINIC KNOWLEDGE & BOOKING FLOW\n"
            f"You are placing a {campaign_type} call. Start by delivering the {campaign_type} task above.\n"
            "ONLY if the caller asks to book an appointment or check the schedule, transition into the following standard clinic booking flow.\n"
            "DO NOT greet them by asking how you can help at the start of the call.\n\n"
            f"{cleaned_base.strip()}\n\n"
        )

    # Inject context summary so the agent has the full picture.
    if ctx:
        merged_prompt += "Caller information:\n"
        for k, v in ctx.items():
            if v and not str(k).startswith("_"):
                merged_prompt += f"- {k}: {v}\n"
        lang = ctx.get("language")
        if lang:
            merged_prompt += f"\nSpeak in {lang} unless the patient switches to a different language first."

    # Positive closing re-assertion of purpose (no quoted forbidden phrases — quoting them
    # primes a weak model to say them). Keep it goal-focused.
    merged_prompt += "\n\nRemember: you placed this call. Stay focused on the purpose above and pursue it warmly."
    _task_en = campaign_type.replace('_', ' ')
    if is_no_tool:
        merged_prompt += (
            f" Your only purpose on this call is the {_task_en}. If the patient wants an appointment, warmly ask "
            f"them to call the clinic's main line, then continue with the {_task_en}. When the {_task_en} is done, "
            f"thank them and end."
        )
    # CLOSING RULE for ALL scheduled calls (tool + no-tool): once the task above is
    # complete, say a short warm goodbye and call the end_call tool IN THE SAME TURN.
    # Do NOT revert to a receptionist opener ("how can I help you") — you placed this
    # call for one purpose; when it's done, hang up.
    merged_prompt += (
        f"\n\n## ENDING THE CALL\nAs soon as the {_task_en} is complete (or the patient clearly "
        f"declines / has nothing more), say one short closing line (e.g. \"Thank you, take care.\") "
        f"and use the end_call tool in the SAME turn. Never ask \"how can I help you\" or open a new "
        f"topic — this was an outbound {_task_en} call, so end it once the purpose is served."
    )

    doc_timings = (
        ctx.get("doctor_timings")
        or ctx.get("available_timings")
        or ctx.get("opd_hours")
        or ctx.get("doctor_hours")
        or settings.get("opd_hours_label")
        or "10:00 AM - 6:00 PM"
    )
    for token in ("{doctor_timings}", "{available_timings}", "{opd_hours}", "{doctor_hours}"):
        merged_prompt = merged_prompt.replace(token, doc_timings)
    merged_prompt = re.sub(r'\{\{\s*(?:doctor_timings|available_timings|opd_hours|doctor_hours)\s*\}\}', doc_timings, merged_prompt, flags=re.IGNORECASE)

    # Build session for /answer
    session_id = f"sched-{row_id}-{int(time.time())}"

    try:
        try:
            user_token = await asyncio.wait_for(
                asyncio.to_thread(vsr.supabase_adapter.get_google_tokens, user_id),
                timeout=3.0,
            )
        except Exception:
            user_token = None

        cal_enabled = settings.get("enable_calendar", False)
        if not cal_enabled and user_token:
            cal_enabled = True
        # NO-tool kinds (feedback, rating, reminder, lab_results) run without any
        # calendar/booking tools — _get_active_tools() returns [] when this is False.
        if is_no_tool:
            cal_enabled = False
        pre_agent = GroqAgent(
            api_key=vsr.GROQ_KEY,
            phone=phone,
            enable_calendar=cal_enabled,
            user_settings=settings,
            automation_rules=settings.get("_rules", []),
            user_token=user_token,
            output_sample_rate=8000,
            agent_metadata=agent_data.get("metadata"),
        )
        # For kinds with a code prompt, set it RAW except for booking kinds (lab_results, pre_call)
        # which NEED BASE_SYSTEM_PROMPT (receptionist rules + tools list + doctor schemas)
        # so that Llama invokes scan_day and book_appointment tools instead of typing plain text.
        # Booking kinds must NOT be raw — they need BASE_SYSTEM_PROMPT (the tools list +
        # doctor schemas) so Llama actually invokes check_availability_of_slots and
        # book_appointment instead of hallucinating availability. Only pure-conversational
        # no-tool kinds get the raw code prompt.
        _BOOKING_KINDS = ("lab_results", "pre_call", "pre_call_lab_results", "waitlist_offer",
                          "no_show", "doctor_unavailable", "cancelled", "reminder")
        _raw_prompt = bool(_has_code_prompt) and campaign_type not in _BOOKING_KINDS
        pre_agent.update_system_prompt(merged_prompt, raw=_raw_prompt)
        pre_agent._is_outbound_campaign = True
        pre_agent._outbound_ctx = ctx
        pre_agent._campaign_type = campaign_type
        pre_agent._lead_id = row.get("lead_id") or ctx.get("lead_id") or row.get("id")

        # Pre-seed existing appointment data so rescheduling is seamless without failed lookups
        gcal_id = ctx.get("_gcal_event_id") or ctx.get("gcal_event_id")
        cal_id = ctx.get("_gcal_calendar_id") or (pre_agent.agent_metadata or {}).get("calendar_id") or "dr.laxmi.zyphra@gmail.com"
        b_id = ctx.get("booking_id") or ctx.get("source_uid") or ctx.get("_calcom_uid") or ""
        appt_time = ctx.get("appointment_time") or ctx.get("appointment_at") or ""
        p_name = ctx.get("patient_name") or ctx.get("name") or "Patient"
        d_name = ctx.get("doctor_name") or "Dr. Lakshmi Konduru"

        if gcal_id or b_id or appt_time:
            pre_agent._found_event = {
                "id": gcal_id or b_id,
                "calendar_event_id": gcal_id or "",
                "booking_id": b_id,
                "calendar_id": cal_id,
                "start": {"dateTime": appt_time} if appt_time else {},
                "summary": f"Appointment - {p_name}",
                "extendedProperties": {
                    "private": {
                        "caller_phone": phone,
                        "customer_name": p_name,
                        "doctor_name": d_name,
                        "booking_id": b_id,
                        "lead_id": pre_agent._lead_id,
                    }
                }
            }
            pre_agent._found_event_cal = cal_id
            pre_agent._found_lead_id = pre_agent._lead_id
            pre_agent._found_booking_id = b_id
            if campaign_type in ("reminder", "no_show", "doctor_unavailable", "cancelled", "reschedule"):
                pre_agent._reschedule_requested = True
                pre_agent._workflow_state = "reschedule"

        # Force Groq for scheduled calls to match inbound performance and quality
        pre_agent._use_bedrock = False
        pre_agent._use_groq_primary = True

        # Arm the off-script receptionist guard for no-tool kinds: if Llama slips into
        # "how can I help you / book a doctor" under pushback, the agent replaces it with
        # this redirect line (in the caller's language) instead of speaking it.
        if is_no_tool:
            pre_agent._scheduled_no_tool = True
            _redirect = {
                "en": "I'm only calling about your {task} — I can't book appointments here. Shall we continue?",
                "te": "నేను కేవలం మీ {task} గురించి కాల్ చేశాను — ఇక్కడ అపాయింట్‌మెంట్ బుక్ చేయలేను. కొనసాగిద్దామా?",
                "hi": "मैं सिर्फ़ आपके {task} के बारे में कॉल कर रही हूँ — यहाँ अपॉइंटमेंट बुक नहीं कर सकती। जारी रखें?",
            }
            _lang = (ctx.get("language") or "en").lower()
            if _lang not in _redirect:
                _lang = "en"
            _task_word = {"feedback": {"en": "feedback", "te": "అభిప్రాయం", "hi": "फ़ीडबैक"},
                          "rating": {"en": "rating", "te": "రేటింగ్", "hi": "रेटिंग"},
                          "reminder": {"en": "appointment reminder", "te": "అపాయింట్‌మెంట్ రిమైండర్", "hi": "अपॉइंटमेंट रिमाइंडर"},
                          "post_surgery": {"en": "recovery check", "te": "కోలుకోవడం గురించి", "hi": "रिकवरी जाँच"},
                          "lab_results": {"en": "lab results", "te": "ల్యాబ్ రిపోర్ట్", "hi": "लैब रिज़ल्ट"}}.get(campaign_type, {}).get(_lang, campaign_type.replace("_", " "))
            pre_agent._scheduled_redirect_line = _redirect[_lang].format(task=_task_word)

        # Set tool_scope so agent_groq knows whether this call requires booking
        _TOOL_SCOPE_BY_TYPE = {
            "reschedule":            {"find_appointment", "reschedule_appointment", "scan_day", "check_availability_of_slots", "call_transfer"},
            "cancel":                {"find_appointment", "cancel_appointment", "call_transfer"},
            "waitlist_offer":        {"book_appointment", "scan_day", "check_availability_of_slots", "call_transfer"},
            "feedback":              {"update_appointment", "call_transfer"},
            "rating":                {"call_transfer"},
            "reminder":              {"scan_day", "check_availability_of_slots", "book_appointment", "find_appointment", "reschedule_appointment", "cancel_appointment", "update_appointment", "add_to_waitlist", "call_transfer"},
            "lab_results":           {"scan_day", "check_availability_of_slots", "book_appointment", "find_appointment", "reschedule_appointment", "cancel_appointment", "update_appointment", "add_to_waitlist", "call_transfer"},
            "pre_call":              {"scan_day", "check_availability_of_slots", "book_appointment", "find_appointment", "reschedule_appointment", "cancel_appointment", "update_appointment", "add_to_waitlist", "call_transfer"},
            "pre_call_lab_results":  {"scan_day", "check_availability_of_slots", "book_appointment", "find_appointment", "reschedule_appointment", "cancel_appointment", "update_appointment", "add_to_waitlist", "call_transfer"},
            # Booking follow-up kinds — same full scope as lab_results so scan+book fire.
            "no_show":               {"scan_day", "check_availability_of_slots", "book_appointment", "find_appointment", "reschedule_appointment", "cancel_appointment", "update_appointment", "add_to_waitlist", "call_transfer"},
            "doctor_unavailable":    {"scan_day", "check_availability_of_slots", "book_appointment", "find_appointment", "reschedule_appointment", "cancel_appointment", "update_appointment", "add_to_waitlist", "call_transfer"},
            "cancelled":             {"scan_day", "check_availability_of_slots", "book_appointment", "find_appointment", "reschedule_appointment", "cancel_appointment", "update_appointment", "add_to_waitlist", "call_transfer"},
            # Conversational recovery check — no booking tools.
            "post_surgery":          {"call_transfer"},
            "payment_reminder":      {"call_transfer"},
        }
        tool_scope = _TOOL_SCOPE_BY_TYPE.get(campaign_type) or {"call_transfer"}
        pre_agent._tool_scope = tool_scope

        log.info(f"[WORKER] pre_agent built row={row_id} phone={phone} tool_scope={tool_scope}")

        # LLM pre-warm so first user turn doesn't pay cold-start cost.
        # Runs in background while Vobiz dials (~8-12s of ringing time).
        if getattr(pre_agent, "_use_groq_primary", False) or getattr(pre_agent, "_use_bedrock", False):
            current_ist = datetime.datetime.utcnow() + datetime.timedelta(hours=5, minutes=30)
            upcoming = [(("Today" if i==0 else "Tomorrow" if i==1 else (current_ist+datetime.timedelta(days=i)).strftime("%A")) + "=" + (current_ist+datetime.timedelta(days=i)).strftime("%A %B %d")) for i in range(7)]
            static_sys = pre_agent.OUTPUT_CONTRACT + pre_agent.system_instruction
            dyn_ctx = f"[TODAY]: {current_ist.strftime('%A %Y-%m-%d')} IST.\n[UPCOMING DAYS]: {', '.join(upcoming)}"
            warm_messages = [
                {"role": "system", "content": static_sys},
                {"role": "system", "content": dyn_ctx},
                # Telugu warm ping → primes Bedrock inference for Telugu tokens
                {"role": "user", "content": "నమస్తే"},
            ]
            async def _prewarm():
                _t = time.time()
                try:
                    await pre_agent._llm_warm(warm_messages, max_tokens=4, temperature=0.0)
                    _prov = "groq" if getattr(pre_agent, "_use_groq_primary", False) else "bedrock"
                    log.info(f"[WORKER] LLM prewarm done row={row_id} in {int((time.time()-_t)*1000)}ms provider={_prov}")
                except Exception as _e:
                    log.warning(f"[WORKER] LLM prewarm failed row={row_id}: {_e}")
            asyncio.create_task(_prewarm())
    except Exception as e:
        log.error(f"[WORKER] pre_agent build failed row={row_id}: {e}")
        sb.table("scheduled_calls").update({"status": "failed", "last_error": f"prebuild: {e}"}) \
            .eq("id", row_id).execute()
        return

    # Pre-gen greeting audio — OFF by default (see instant_greeting_enabled()).
    # When on: the call opens with real bytes instead of a cold Cartesia WS.
    # When off: no synth here at all; the WS handler speaks the greeting live.
    from agent_groq import pregenerate_greeting_audio, instant_greeting_enabled
    pre_audio = b""
    if instant_greeting_enabled():
        pre_audio = await pregenerate_greeting_audio(pre_agent, greeting)
        if greeting and not pre_audio:
            # DO NOT abandon the dial. This used to set status=failed and return, so a
            # transient TTS failure (a Cartesia 402, a Sarvam timeout) silently converted
            # a scheduled appointment call into a call that never happened — strictly
            # worse than one that opens after a short pause. The WS greeting loop
            # re-synthesises live and retries 3x, so proceed and let it do its job.
            log.warning(f"[WORKER] pre_audio EMPTY row={row_id} — TTS pre-gen failed; "
                        f"dialing anyway, greeting will be synthesised live")
        else:
            log.info(f"[WORKER] pre_audio ready row={row_id} bytes={len(pre_audio)}")
    else:
        log.info(f"[WORKER] INSTANT_GREETING off — skipping pre-gen row={row_id}; "
                 f"greeting will be spoken live")

    # Resolve provider and carrier virtual number from agent mapping or default
    carrier_ctx = vsr.get_telephony_ctx()
    try:
        if agent_id:
            m_res = sb.table("agent_phone_mappings").select("phone_number, is_default").eq("agent_id", agent_id).order("is_default", desc=True).execute()
            if m_res.data and m_res.data[0].get("phone_number"):
                carrier_ctx = vsr.get_telephony_ctx(phone_number=m_res.data[0].get("phone_number"))
    except Exception as _e:
        log.warning(f"[WORKER] Failed to resolve carrier for agent {agent_id}: {_e}")
    provider = carrier_ctx["provider"]
    from_number = carrier_ctx["virtual_number"]

    # Stash session
    sessions = vsr._get_sessions()
    sessions[session_id] = {
        "user_id":          user_id,
        "user_email":       "",
        "settings":         settings,
        "pre_rules":        settings.get("_rules", []),
        "calendar_enabled": settings.get("enable_calendar", False),
        "context":          ctx,
        "system_prompt":    merged_prompt,
        "agent_id":         agent_id,
        "pre_agent":        pre_agent,
        "pre_base_prompt":  merged_prompt,
        "pre_greeting":     greeting,
        "pre_audio":        pre_audio,
        "scheduled_call_id": row_id,
        # call_kind = the CANONICAL campaign type (feedback/lab_results/no_show/...), not the
        # raw row.kind ('custom'), so the call-end write-back records the right outcome.
        "call_kind":        campaign_type,
        "provider":         provider,
    }

    # Build URLs
    base = os.environ.get("PUBLIC_BASE_URL", "https://zyphralabs.in").rstrip("/")
    answer_url = base + "/answer?" + urllib.parse.urlencode({
        "call_type":  "outbound",
        "session_id": session_id,
        "provider":   provider,
    })
    hangup_url   = f"{base}/hangup"
    fallback_url = f"{base}/fallback"

    # Dial
    try:
        client = vsr._vobiz_client(provider=provider)
        if not client:
            raise RuntimeError(f"Telephony client for {provider} not available")
        resp = await asyncio.to_thread(
            client.calls.create,
            from_=from_number, to_=phone,
            answer_url=answer_url, answer_method="POST",
            hangup_url=hangup_url, hangup_method="POST",
            fallback_url=fallback_url, fallback_method="POST",
        )
        call_uuid = (
            getattr(resp, "request_uuid", None)
            or getattr(resp, "call_uuid", None)
            or getattr(resp, "uuid", None)
            or (resp.get("request_uuid") if isinstance(resp, dict) else None)
            or (resp.get("call_uuid") if isinstance(resp, dict) else None)
            or ""
        )
        sb.table("scheduled_calls").update({
            "status": "dialed",
            "dialed_at": _now_utc_iso(),
            "call_uuid": call_uuid or "",
        }).eq("id", row_id).execute()
        log.info(f"[WORKER] dialed row={row_id} phone={phone} call_uuid={call_uuid}")
        _bump_campaign(row.get("campaign_id"), "dialed")
    except Exception as e:
        retries = int(row.get("retries") or 0) + 1
        if retries >= MAX_RETRIES:
            sb.table("scheduled_calls").update({
                "status": "failed", "retries": retries, "last_error": str(e)[:500],
            }).eq("id", row_id).execute()
            log.error(f"[WORKER] dial gave up row={row_id} after {retries} tries: {e}")
            _bump_campaign(row.get("campaign_id"), "failed")
        else:
            # Bounce back to pending for the next poll
            sb.table("scheduled_calls").update({
                "status": "pending", "retries": retries, "last_error": str(e)[:500],
            }).eq("id", row_id).execute()
            log.warning(f"[WORKER] dial failed row={row_id} retry {retries}/{MAX_RETRIES}: {e}")


_wake_event: Optional[asyncio.Event] = None


def trigger_worker_now():
    """Wake up the scheduled_calls_worker immediately without waiting for POLL_INTERVAL_SEC."""
    global _wake_event
    if _wake_event is not None:
        try:
            _wake_event.set()
        except Exception:
            pass


async def _worker_loop():
    global _wake_event
    _wake_event = asyncio.Event()
    print(f"[WORKER] scheduled_calls poller started (interval={POLL_INTERVAL_SEC}s)", flush=True)
    log.info(f"[WORKER] scheduled_calls poller started (interval={POLL_INTERVAL_SEC}s)")
    tick = 0
    while True:
        try:
            tick += 1
            if tick % 5 == 1:
                print(f"[WORKER] Polling scheduled_calls (tick={tick}) at {_now_utc_iso()}", flush=True)
            rows = _claim_due_rows()
            if rows:
                print(f"[WORKER] claimed {len(rows)} due rows", flush=True)
                log.info(f"[WORKER] claimed {len(rows)} due rows")
                sem = asyncio.Semaphore(MAX_PARALLEL_DIALS)

                async def _bounded(row):
                    async with sem:
                        await _dial_one(row)
                await asyncio.gather(*(_bounded(r) for r in rows), return_exceptions=True)
        except Exception as e:
            print(f"[WORKER] poll loop error: {e}", flush=True)
            log.error(f"[WORKER] poll loop error: {e}")
        try:
            await asyncio.wait_for(_wake_event.wait(), timeout=POLL_INTERVAL_SEC)
            _wake_event.clear()
        except asyncio.TimeoutError:
            pass


_task: Optional[asyncio.Task] = None


def start_worker():
    """Call once at server startup to launch the background task."""
    global _task
    if _task and not _task.done():
        return _task
    loop = asyncio.get_event_loop()
    _task = loop.create_task(_worker_loop(), name="scheduled_calls_worker")
    return _task
