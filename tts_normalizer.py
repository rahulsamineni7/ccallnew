"""Text normalization utilities for Speech Synthesis (TTS).
Handles honorific expansions (Dr., డాక్టర్, శ్రీ), phonetic hints, and natural spoken
time expansions in Telugu, Hindi, and English.
"""

import re

def normalize_for_tts(text: str) -> str:
    if not text:
        return ""
    # 1. Expand English Doctor abbreviation
    text = re.sub(r'\bDr\.(?=\s|[A-Z]|$)', 'Doctor ', text)
    text = re.sub(r'\bDr\b', 'Doctor', text)
    
    # 1b. Expand Hindi / Devanagari Doctor abbreviation
    text = re.sub(r'डॉ\.(?=\s|[\u0900-\u097F]|$)', 'डॉक्टर ', text)
    text = re.sub(r'डॉ(?=\s+[\u0900-\u097F])', 'डॉक्टर ', text)
    text = re.sub(r'डा\.(?=\s|[\u0900-\u097F]|$)', 'डॉक्टर ', text)
    text = re.sub(r'डा(?=\s+[\u0900-\u097F])', 'डॉक्टर ', text)

    # 1c. Expand Telugu Doctor abbreviation
    text = re.sub(r'డా\.(?=\s|[\u0C00-\u0C7F]|$)', 'డాక్టర్ ', text)
    text = re.sub(r'డా(?=\s+[\u0C00-\u0C7F])', 'డాక్టర్ ', text)

    # 1d. Other common titles
    text = re.sub(r'\bMr\.(?=\s|[A-Z]|$)', 'Mister ', text)
    text = re.sub(r'\bMrs\.(?=\s|[A-Z]|$)', 'Missus ', text)
    text = re.sub(r'\bMs\.(?=\s|[A-Z]|$)', 'Miss ', text)
    text = re.sub(r'\bProf\.(?=\s|[A-Z]|$)', 'Professor ', text)
    text = re.sub(r'प्रो\.(?=\s|[\u0900-\u097F]|$)', 'प्रोफेसर ', text)
    text = re.sub(r'ప్రొ\.(?=\s|[\u0C00-\u0C7F]|$)', 'ప్రొఫెసర్ ', text)
    text = re.sub(r'శ్రీ\.(?=\s|[\u0C00-\u0C7F]|$)', 'శ్రీ ', text)
    text = re.sub(r'श्री\.(?=\s|[\u0900-\u097F]|$)', 'श्री ', text)

    # 2. Expand initials with dots so TTS doesn't pause or spell them slowly:
    # "A.N." or "A. N." or "A.N" -> "A N"
    # "M." or "M. " -> "M "
    text = re.sub(r'\b([A-Za-z])\s*\.\s*([A-Za-z])\s*\.', r'\1 \2', text)
    text = re.sub(r'\b([A-Za-z])\s*\.\s*([A-Za-z])\b', r'\1 \2', text)
    text = re.sub(r'\b([A-Za-z])\.(?=\s|[A-Z]|\b)', r'\1', text)
    
    # 3. Clean up parentheticals (e.g. "(Gynecology)" -> "Gynecology")
    text = text.replace("(", "").replace(")", "")
    
    # 4. Phonetic pronunciations for proper nouns
    text = re.sub(r'\bKokapet\b', 'Koka-pet', text, flags=re.IGNORECASE)
    text = re.sub(r'\bTiffinette\b', 'Tiffin-ette', text, flags=re.IGNORECASE)
    
    # 4b. Deduplicate repeated AM/PM tokens (e.g. "4:00 PM PM" -> "4:00 PM", "PM PM" -> "PM")
    text = re.sub(r'\b(pm|am|పీఎం|ఏఎం|పిఎం|पीएम|एएम)\s+\1\b', r'\1', text, flags=re.IGNORECASE)
    text = re.sub(r'(\b\d{1,2}(?::\d{2})?\s*(?:am|pm))\s+(?:am|pm)\b', r'\1', text, flags=re.IGNORECASE)
    text = re.sub(r'(\b\d{1,2}(?::\d{2})?\s*(?:am|pm))\s*[,.-]?\s*(?:am|pm)\b', r'\1', text, flags=re.IGNORECASE)
    text = re.sub(r'\b(pm\s*pm|am\s*am)\b', lambda m: m.group(0)[:2], text, flags=re.IGNORECASE)

    # 4c. Natural spoken time conversion for Telugu, Hindi, and English (prevents '15: zero' or raw colons)
    is_te = bool(re.search(r'[\u0C00-\u0C7F]', text))
    is_hi = bool(re.search(r'[\u0900-\u097F]', text))

    def _period_te(h):
        if h < 12: return 'ఉదయం'
        if h < 16: return 'మధ్యాహ్నం'
        if h < 20: return 'సాయంత్రం'
        return 'రాత్రి'

    def _period_hi(h):
        if h < 12: return 'सुबह'
        if h < 16: return 'दोपहर'
        if h < 20: return 'शाम'
        return 'रात'

    # Range normalizations: e.g. '10:00 AM - 6:00 PM' or '10:00 - 18:00'
    range_rx = re.compile(r'(\b\d{1,2})(?::(\d{2}))?\s*(AM|PM|am|pm)?\s*(?:-|–|—|to|నుండి|से)\s*(\b\d{1,2})(?::(\d{2}))?\s*(AM|PM|am|pm)?\s*(వరకు|తర్వాత|तक)?', re.IGNORECASE)
    def _repl_range(m):
        h1, m1, ap1, h2, m2, ap2, tail = m.groups()
        h1, h2 = int(h1), int(h2)
        m1 = int(m1) if m1 else 0
        m2 = int(m2) if m2 else 0
        if ap1:
            if ap1.upper() == 'PM' and h1 < 12: h1 += 12
            elif ap1.upper() == 'AM' and h1 == 12: h1 = 0
        if ap2:
            if ap2.upper() == 'PM' and h2 < 12: h2 += 12
            elif ap2.upper() == 'AM' and h2 == 12: h2 = 0
        elif h2 < h1 and h2 <= 12:
            h2 += 12
        hd1 = h1 if h1 <= 12 else h1 - 12
        if hd1 == 0: hd1 = 12
        hd2 = h2 if h2 <= 12 else h2 - 12
        if hd2 == 0: hd2 = 12

        preceding = text[max(0, m.start() - 25):m.start()].strip()
        has_te_morn = 'ఉదయం' in preceding
        has_hi_morn = 'सुबह' in preceding

        if is_te:
            p1 = "" if has_te_morn else f"{_period_te(h1)} "
            p2 = _period_te(h2)
            t1 = f'{p1}{hd1} గంటల' if m1 == 0 else f'{p1}{hd1} గంటల {m1} నిమిషాల'
            t2 = f'{p2} {hd2} గంటల వరకు' if m2 == 0 else f'{p2} {hd2} గంటల {m2} నిమిషాల వరకు'
            return f'{t1} నుండి {t2} '
        elif is_hi:
            p1 = "" if has_hi_morn else f"{_period_hi(h1)} "
            p2 = _period_hi(h2)
            t1 = f'{p1}{hd1} बजे' if m1 == 0 else f'{p1}{hd1} बजकर {m1} मिनट'
            t2 = f'{p2} {hd2} बजे तक' if m2 == 0 else f'{p2} {hd2} बजकर {m2} मिनट तक'
            return f'{t1} से {t2} '
        else:
            ap1_s = 'AM' if h1 < 12 else 'PM'
            ap2_s = 'AM' if h2 < 12 else 'PM'
            t1 = f'{hd1} {ap1_s}' if m1 == 0 else f'{hd1}:{m1:02d} {ap1_s}'
            t2 = f'{hd2} {ap2_s}' if m2 == 0 else f'{hd2}:{m2:02d} {ap2_s}'
            return f'{t1} to {t2} '

    text = range_rx.sub(_repl_range, text)

    # Single timestamp normalizations: e.g. 15:00, 15:30, 3:00 PM, 10:00
    single_time_rx = re.compile(r'(\b\d{1,2}):(\d{2})(?::\d{2})?\s*(AM|PM|am|pm)?(?:\s*(?:IST|గంటలకు|గంటల|కి|కు|వరకు|బజే|बजे|तक|సే))?', re.IGNORECASE)
    def _repl_single(m):
        h_str, m_str, ap = m.group(1), m.group(2), m.group(3)
        h, mn = int(h_str), int(m_str)

        preceding = text[max(0, m.start() - 25):m.start()].strip()
        has_te_evening = any(w in preceding for w in ('సాయంత్రం', 'మధ్యాహ్నం', 'రాత్రి'))
        has_te_morning = 'ఉదయం' in preceding
        has_hi_evening = any(w in preceding for w in ('दोपहर', 'शाम', 'रात'))
        has_hi_morning = 'सुबह' in preceding

        if ap:
            if ap.upper() == 'PM' and h < 12: h += 12
            elif ap.upper() == 'AM' and h == 12: h = 0
        else:
            if (has_te_evening or has_hi_evening) and h < 12:
                h += 12
            elif (has_te_morning or has_hi_morning) and h == 12:
                h = 0

        hd = h if h <= 12 else h - 12
        if hd == 0: hd = 12

        if is_te:
            p = "" if (has_te_evening or has_te_morning) else f"{_period_te(h)} "
            if mn == 0:
                res = f'{p}{hd} గంటలకు'
            elif mn == 30:
                res = f'{p}{hd}న్నర గంటలకు'
            elif mn == 15:
                res = f'{p}{hd} గంటల 15 నిమిషాలకు'
            elif mn == 45:
                res = f'{p}{hd} గంటల 45 నిమిషాలకు'
            else:
                res = f'{p}{hd} గంటల {mn} నిమిషాలకు'
            return res + ' '
        elif is_hi:
            p = "" if (has_hi_evening or has_hi_morning) else f"{_period_hi(h)} "
            if mn == 0:
                res = f'{p}{hd} बजे'
            elif mn == 30:
                prefix = 'डेढ़' if hd == 1 else 'ढाई' if hd == 2 else f'साढ़े {hd}'
                res = f'{p}{prefix} बजे'
            elif mn == 15:
                res = f'{p}सवा {hd} बजे'
            elif mn == 45:
                next_h = 1 if hd == 12 else hd + 1
                res = f'{p}पौने {next_h} बजे'
            else:
                res = f'{p}{hd} बजकर {mn} मिनट'
            return res + ' '
        else:
            ap_s = 'AM' if h < 12 else 'PM'
            if mn == 0:
                return f'{hd} {ap_s} '
            else:
                return f'{hd}:{mn:02d} {ap_s} '

    text = single_time_rx.sub(_repl_single, text)

    # Clean redundant post-position duplicates like 'గంటలకు గంటలకు' or 'బజే బజే'
    text = re.sub(r'గంటలకు\s*(?:గంటలకు|గంటల|కి|కు)', 'గంటలకు', text)
    text = re.sub(r'బజే\s*(?:బజే|बजे|కి|కు)', 'బజే', text)
    text = re.sub(r'बजे\s*(?:बजे|तक|से)?', lambda m: m.group(0) if not m.group(0).count('बजे') > 1 else 'बजे', text)
    text = re.sub(r'\b(AM|PM)\s+\1\b', r'\1', text, flags=re.IGNORECASE)

    # 5. Clean extra spaces
    return re.sub(r'\s+', ' ', text).strip()
