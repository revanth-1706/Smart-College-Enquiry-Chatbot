import io
import re
import sqlite3
import time
from functools import lru_cache
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Iterable
from urllib.parse import urlparse, urljoin

import requests
from bs4 import BeautifulSoup
from flask import Flask, jsonify, render_template, request, session
from pypdf import PdfReader
from werkzeug.security import check_password_hash, generate_password_hash


APP_NAME = "Smart College Enquiry Chatbot"
BASE_URL = "https://www.griet.ac.in/"
STAFF_PDF_URL = f"{BASE_URL}images/Staff%20List%20for%20Website.pdf"
AIML_BASE_URL = "http://www.aiml.griet.ac.in/"

# Pages that the chatbot is allowed to search
SEARCH_URLS: List[str] = [
    f"{BASE_URL}index.php",
    f"{BASE_URL}about.php",
    f"{BASE_URL}administration.php",
    f"{BASE_URL}admissions.php",
    f"{BASE_URL}programmes.php",
    f"{BASE_URL}admission_procedure.php",
    f"{BASE_URL}fee_structure.php",
    f"{BASE_URL}scholarships.php",
    "http://gcap.griet.in/gcapregdisplay.php?regcode=GR22",
    "http://gcap.griet.in/gcapregdisplay.php?regcode=GR24",
    "http://www.exambranch.griet.ac.in/",
    "http://www.aiml.griet.ac.in/",
    f"{BASE_URL}hods.php",
    f"{BASE_URL}rankings_recognitions.php",
    f"{BASE_URL}placements_2025_Updated_09%20jan%2025.php",
]


DB_PATH = "smart_college.sqlite3"

VALID_ROLES = {"student", "faculty"}


def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with _db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL CHECK (role IN ('student', 'faculty')),
                created_at INTEGER NOT NULL
            )
            """
        )
        conn.commit()


def migrate_db_roles_if_needed() -> None:
    """
    Older versions used role CHECK (student,parent). SQLite can't ALTER CHECK constraints,
    so we migrate by creating a new table and copying data.
    """
    with _db() as conn:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='users'"
        ).fetchone()
        if not row or not row["sql"]:
            return
        sql = row["sql"].lower()
        if "faculty" in sql:
            return

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL CHECK (role IN ('student', 'faculty')),
                created_at INTEGER NOT NULL
            )
            """
        )
        # Map any legacy roles to student by default
        conn.execute(
            """
            INSERT OR IGNORE INTO users_new (id, username, password_hash, role, created_at)
            SELECT id, username, password_hash,
                   CASE
                     WHEN role = 'faculty' THEN 'faculty'
                     ELSE 'student'
                   END AS role,
                   created_at
            FROM users
            """
        )
        conn.execute("DROP TABLE users")
        conn.execute("ALTER TABLE users_new RENAME TO users")
        conn.commit()


# --- Intent detection ---
INTENT_KEYWORDS: Dict[str, List[str]] = {
    "admissions": ["admission", "apply", "join", "eligibility", "eapcet", "ecet", "procedure", "last rank"],
    "fee": ["fee", "fees", "tuition", "scholarship", "refund"],
    "syllabus": ["syllabus", "regulation", "regulations", "semester", "year", "b.tech", "m.tech", "gr25", "gr24", "gr22", "gr20"],
    "courses": ["course", "program", "programme", "branches", "departments", "regulations"],
    "placements": ["placement", "placements", "package", "recruiter", "companies", "career"],
    "exams": ["exam", "examination", "notifications", "timetable", "hall ticket"],
    "results": ["result", "results", "grades", "cgpa", "sgpa"],
    "calendar": ["calendar", "academic calendar", "schedule"],
    "contact": ["contact", "email", "phone", "address", "hod", "head of department", "department"],
    "general": ["griet", "college", "about"],
}


ROLE_ALLOWED_INTENTS: Dict[str, List[str]] = {
    "student": ["exams", "results", "calendar", "courses", "syllabus", "placements", "contact", "general", "admissions", "fee"],
    # Faculty should not access fee, admissions, placements, etc.
    "faculty": ["exams", "results", "calendar", "courses", "syllabus", "contact", "general"],
}


def _contains_keyword(text: str, keyword: str) -> bool:
    """Use word-boundary matching for short tokens to reduce false positives."""
    kw = (keyword or "").strip().lower()
    if not kw:
        return False
    txt = text.lower()
    if " " in kw or len(kw) > 4:
        return kw in txt
    return re.search(rf"\b{re.escape(kw)}\b", txt) is not None


def detect_intent(message: str) -> str:
    msg = message.lower()
    # Strong overrides
    if "syllabus" in msg or re.search(r"\bgr\s*\d+\b", msg) or re.search(r"\bgr\d+\b", msg):
        return "syllabus"
    if "scholarship" in msg or "fee reimbursement" in msg:
        return "fee"
    if re.search(r"\b(hod|head of department)\b", msg):
        return "contact"

    scores: Dict[str, int] = {k: 0 for k in INTENT_KEYWORDS.keys()}

    for intent, kws in INTENT_KEYWORDS.items():
        for kw in kws:
            if _contains_keyword(msg, kw):
                # Higher weight for exact multi-word phrases
                scores[intent] += 3 if " " in kw else 1

    best_intent = max(scores.items(), key=lambda kv: kv[1])[0]
    if scores[best_intent] == 0:
        return "general"
    return best_intent


# --- Scraping helpers ---
@dataclass
class ScrapeResult:
    summary: str
    sources: List[str]


_SCRAPE_CACHE: Dict[str, Tuple[float, str]] = {}
CACHE_TTL_SECONDS = 300
AIML_TOPIC_CACHE: Dict[str, Tuple[float, str, List[str]]] = {}
AIML_TOPIC_CACHE_TTL_SECONDS = 600
BRANCH_TOPIC_CACHE: Dict[str, Tuple[float, str, List[str]]] = {}
BRANCH_TOPIC_CACHE_TTL_SECONDS = 600

BRANCH_TOPIC_HINTS: Dict[str, List[str]] = {
    "faculty": ["faculty", "staff", "teaching", "professor", "hod"],
    "students": ["students", "intake", "strength", "enrollment", "admitted"],
    "subjects": ["subjects", "course", "courses", "curriculum", "semester", "academic"],
    "syllabus": ["syllabus", "regulation", "curriculum", "r22", "r23", "gr22", "gr24"],
    "year_plan": ["academic calendar", "calendar", "year plan", "planner", "schedule", "semester plan"],
    "general": ["department", "programme", "curriculum", "academic"],
}

DEPARTMENT_DISPLAY: Dict[str, str] = {
    "aiml": "AIML",
    "cse": "CSE",
    "ece": "ECE",
    "eee": "EEE",
    "it": "IT",
    "ds": "Data Science",
    "me": "Mechanical Engineering",
    "ce": "Civil Engineering",
    "h and s": "H and S",
}

DEPARTMENT_ALIASES: Dict[str, List[str]] = {
    "aiml": ["aiml", "ai ml", "artificial intelligence", "machine learning", "artificial intelligence and machine learning", "cse(aiml)"],
    "cse": ["cse", "computer science", "computer science engineering"],
    "ece": ["ece", "electronics and communication", "electronics", "communication engineering"],
    "eee": ["eee", "electrical and electronics", "electrical engineering"],
    "it": ["it", "information technology", "csit"],
    "ds": ["data science", "cse(ds)", "ds", "csbs"],
    "me": ["mechanical", "mechanical engineering", "me"],
    "ce": ["civil", "civil engineering", "ce"],
    "h and s": ["h and s", "h&s", "humanities", "science"],
}


def _normalize_for_match(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def _is_aiml_query(user_message: str) -> bool:
    msg = _normalize_for_match(user_message)
    aliases = [
        "aiml",
        "ai ml",
        "artificial intelligence",
        "machine learning",
        "artificial intelligence and machine learning",
        "aritificial intrlligence",
        "aritificial intelligence",
        "intrlligence and machine learning",
    ]
    return any(alias in msg for alias in aliases)


def _classify_branch_topic(user_message: str) -> str:
    msg = user_message.lower()
    if re.search(r"\b(faculty|staff|teacher|professor|lecturer|hod|head of department)\b", msg):
        return "faculty"
    if re.search(r"\b(student|students|intake|strength|enrollment|admission count|no of students|number of students)\b", msg):
        return "students"
    if re.search(r"\b(subject|subjects|course|courses|curriculum|semester subjects)\b", msg):
        return "subjects"
    if re.search(r"\b(syllabus|regulation|r22|r23|gr22|gr24)\b", msg):
        return "syllabus"
    if re.search(r"\b(year plan|academic calendar|calendar|planner|schedule)\b", msg):
        return "year_plan"
    return "general"


def _classify_aiml_topic(user_message: str) -> str:
    return _classify_branch_topic(user_message)


def _looks_like_aiml_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    host = (parsed.netloc or "").lower()
    return "aiml.griet.ac.in" in host


def _collect_aiml_links(topic: str) -> List[str]:
    links: List[str] = [AIML_BASE_URL]
    try:
        html = fetch_html(AIML_BASE_URL)
    except Exception:
        return links

    soup = BeautifulSoup(html, "html.parser")
    hints = BRANCH_TOPIC_HINTS.get(topic, [])
    scored: List[Tuple[int, str]] = []

    for a in soup.find_all("a"):
        raw_href = (a.get("href", "") or "").strip()
        if not raw_href or raw_href.startswith("#"):
            continue
        if raw_href.startswith(("mailto:", "tel:", "javascript:")):
            continue
        href = raw_href if raw_href.startswith(("http://", "https://")) else urljoin(AIML_BASE_URL, raw_href)
        if not href or not _looks_like_aiml_url(href):
            continue
        text = (a.get_text(" ", strip=True) or "").lower()
        low_href = href.lower()
        score = 0
        for kw in hints:
            if kw in text:
                score += 3 if " " in kw else 2
            if kw in low_href:
                score += 2
        if score > 0:
            scored.append((score, href))

    scored.sort(key=lambda t: t[0], reverse=True)
    seen = {AIML_BASE_URL}
    for _, url in scored:
        if url in seen:
            continue
        links.append(url)
        seen.add(url)
        if len(links) >= 6:
            break
    return links


def _build_aiml_topic_corpus(topic: str) -> Tuple[str, List[str]]:
    now = time.time()
    cached = AIML_TOPIC_CACHE.get(topic)
    if cached and (now - cached[0] < AIML_TOPIC_CACHE_TTL_SECONDS):
        return cached[1], cached[2]

    links = _collect_aiml_links(topic)
    chunks: List[str] = []
    used_links: List[str] = []

    for url in links:
        try:
            html = fetch_html(url)
        except Exception:
            continue
        used_links.append(url)
        soup = BeautifulSoup(html, "html.parser")
        text = soup.get_text("\n", strip=True)
        text = re.sub(r"\s+", " ", text).strip()
        if text:
            chunks.append(text)

    corpus = "\n".join(chunks)
    AIML_TOPIC_CACHE[topic] = (now, corpus, used_links)
    return corpus, used_links


def _extract_named_people(text: str, max_names: int = 10) -> List[str]:
    pattern = re.compile(
        r"\b(?:Dr|Prof|Professor|Mr|Ms|Mrs)\.?\s+[A-Z][a-z]+(?:\s+[A-Z][a-z]+){0,3}\b"
    )
    names: List[str] = []
    seen = set()
    for m in pattern.finditer(text):
        name = re.sub(r"\s+", " ", m.group(0)).strip()
        key = name.lower()
        if key in seen:
            continue
        seen.add(key)
        names.append(name)
        if len(names) >= max_names:
            break
    return names


def _normalize_person_name(name: str) -> str:
    name = re.sub(r"\s+", " ", (name or "")).strip(" ,.;:-")
    # Handle compact forms like Dr.G Karuna or DrG Karuna.
    name = re.sub(r"\b(Dr|Mr|Ms|Mrs|Prof)\.(?=[A-Z])", r"\1. ", name)
    name = re.sub(r"\b(Dr|Mr|Ms|Mrs|Prof)(?=[A-Z])", r"\1. ", name)
    # Normalize title punctuation and spacing.
    name = re.sub(r"\b(Dr|Mr|Ms|Mrs|Prof)\s+", r"\1. ", name)
    return name.strip()


def _looks_like_person_name(text: str) -> bool:
    t = _normalize_person_name(text)
    if not t or len(t) < 4 or len(t) > 80:
        return False
    if any(ch.isdigit() for ch in t):
        return False
    low = t.lower()
    blocked = {
        "faculty",
        "department",
        "designation",
        "qualification",
        "experience",
        "contact",
        "profile",
        "publications",
        "research",
        "assistant professor",
        "associate professor",
        "professor",
        "head of department",
    }
    if any(b in low for b in blocked):
        return False
    if "@" in t or "http" in low or "www" in low:
        return False

    tokens = [tok.strip(". ") for tok in t.split() if tok.strip(". ")]
    if len(tokens) < 2 or len(tokens) > 6:
        return False

    if not re.search(r"\b(?:Dr\.|Mr\.|Ms\.|Mrs\.|Prof\.)\b", t):
        # Require mostly title-case tokens for non-titled names.
        title_like = sum(1 for tok in tokens if re.match(r"^[A-Z][a-zA-Z'-]{1,}$", tok))
        if title_like < 2:
            return False

    return True


def _extract_names_from_text_block(text: str) -> List[str]:
    out: List[str] = []
    seen = set()

    # Work line-by-line so regex cannot accidentally consume nav/menu text.
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in (text or "").splitlines() if ln.strip()]
    strict_name = re.compile(
        r"^(?:Dr|Prof|Professor|Mr|Ms|Mrs)\.?\s+[A-Z][A-Za-z.'-]+(?:\s+[A-Z][A-Za-z.'-]+){0,4}$"
    )

    for ln in lines:
        cand = _normalize_person_name(ln)
        if not strict_name.match(cand):
            continue
        key = cand.lower()
        if key in seen:
            continue
        if not _looks_like_person_name(cand):
            continue
        seen.add(key)
        out.append(cand)

    return out


def _is_strict_name_candidate(text: str) -> bool:
    cand = _normalize_person_name(text)
    titled = re.compile(r"^(?:Dr|Prof|Professor|Mr|Ms|Mrs)\.?\s+[A-Z][A-Za-z.'-]+(?:\s+[A-Z][A-Za-z.'-]+){0,4}$")
    plain = re.compile(r"^[A-Z][A-Za-z.'-]+(?:\s+[A-Z][A-Za-z.'-]+){1,3}$")
    if titled.match(cand):
        return True
    # Accept short plain names only in tabular faculty contexts.
    if plain.match(cand) and len(cand.split()) <= 4:
        return True
    return False


def _extract_names_from_aiml_table_rows(soup: BeautifulSoup) -> List[str]:
    out: List[str] = []
    seen = set()
    desig_words = [
        "assistant professor",
        "associate professor",
        "professor",
        "hod",
        "lecturer",
    ]

    for tr in soup.find_all("tr"):
        cells = [re.sub(r"\s+", " ", td.get_text(" ", strip=True)).strip() for td in tr.find_all(["td", "th"])]
        if len(cells) < 2 or len(cells) > 10:
            continue
        row_low = " | ".join(cells).lower()
        if not any(dw in row_low for dw in desig_words):
            continue

        for cell in cells:
            # Split possible multi-name cells by common separators.
            parts = re.split(r"\s*[|,/;]\s*", cell)
            for part in parts:
                cand = _normalize_person_name(part)
                key = cand.lower()
                if key in seen:
                    continue
                if not _is_strict_name_candidate(cand):
                    continue
                if not _looks_like_person_name(cand):
                    continue
                seen.add(key)
                out.append(cand)

    return out


def _extract_aiml_faculty_names() -> List[str]:
    links = _collect_aiml_links("faculty")
    # Include base as a fallback in case no specific faculty links are discovered.
    if AIML_BASE_URL not in links:
        links.insert(0, AIML_BASE_URL)

    out: List[str] = []
    seen = set()

    for url in links:
        try:
            html = fetch_html(url)
        except Exception:
            continue

        soup = BeautifulSoup(html, "html.parser")

        # High-confidence extraction from tabular faculty listings.
        for name in _extract_names_from_aiml_table_rows(soup):
            key = name.lower()
            if key in seen:
                continue
            seen.add(key)
            out.append(name)

        # Fallback extraction from line-based text only.
        text = soup.get_text("\n", strip=True)
        for name in _extract_names_from_text_block(text):
            key = name.lower()
            if key in seen:
                continue
            seen.add(key)
            out.append(name)

    return out


def _extract_student_count(text: str) -> Optional[int]:
    patterns = [
        re.compile(r"\b(\d{2,5})\s+(?:students?|student strength|enrolled)\b", re.IGNORECASE),
        re.compile(r"\b(?:students?|student strength|enrolled)\s*[:\-]?\s*(\d{2,5})\b", re.IGNORECASE),
        re.compile(r"\bintake\s*[:\-]?\s*(\d{2,4})\b", re.IGNORECASE),
    ]
    values: List[int] = []
    for pat in patterns:
        for m in pat.finditer(text):
            try:
                values.append(int(m.group(1)))
            except Exception:
                continue
    if not values:
        return None
    # Prefer realistic current department totals over tiny values.
    values.sort(reverse=True)
    return values[0]


def _best_lines_for_topic(text: str, topic: str, max_lines: int = 3) -> List[str]:
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in text.splitlines() if ln.strip()]
    hints = BRANCH_TOPIC_HINTS.get(topic, [])
    scored: List[Tuple[int, str]] = []
    for ln in lines:
        low = ln.lower()
        score = 0
        for kw in hints:
            if _contains_keyword(low, kw):
                score += 3 if " " in kw else 1
        if score > 0 and len(ln) >= 35:
            scored.append((score, ln))

    scored.sort(key=lambda t: t[0], reverse=True)
    out: List[str] = []
    seen = set()
    for _, ln in scored:
        key = ln.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(ln)
        if len(out) >= max_lines:
            break
    return out


def answer_aiml_query(user_message: str) -> Optional[str]:
    if not _is_aiml_query(user_message):
        return None

    asks_hod = bool(re.search(r"\b(hod|head of department)\b", user_message.lower()))
    if asks_hod:
        official_hod = lookup_hod_from_official_page(user_message)
        if official_hod:
            hod_name, hod_dept = official_hod
            return f"For the AIML branch, the official HOD is {hod_name} ({hod_dept})."

    topic = _classify_aiml_topic(user_message)
    corpus, links = _build_aiml_topic_corpus(topic)
    if not corpus:
        return (
            "I could not reach the official AIML department pages right now, so I cannot provide a verified AIML answer at the moment. "
            "Please try again shortly."
        )

    if topic == "faculty":
        names = _extract_aiml_faculty_names()
        if not names:
            # Fallback to regex extraction from collected corpus.
            names = _extract_named_people(corpus, max_names=200)
        if names:
            lines = [f"{idx}. {name}" for idx, name in enumerate(names, start=1)]
            return (
                "For the AIML branch, the faculty names found on official pages are:\n"
                + "\n".join(lines)
                + f"\nTotal faculty listed: {len(names)}."
            )

    if topic == "students":
        count = _extract_student_count(corpus)
        if count is not None:
            return f"For the AIML branch, the official page text currently indicates about {count} students."

    lines = _best_lines_for_topic(corpus, topic, max_lines=3)
    if lines:
        body = " ".join(lines)
        body = re.sub(r"\s+", " ", body).strip()
        if len(body) > 900:
            body = body[:897].rstrip() + "..."
        reply = f"For the AIML branch, here is verified information from the department pages: {body}"
        if links:
            reply += f" (Source: {links[0]})"
        if reply[-1] not in ".!?":
            reply += "."
        return reply

    if links:
        return (
            "I found the official AIML pages but could not extract an exact line for that question automatically. "
            f"Please check this official page: {links[0]}"
        )

    return "I could not find enough verified AIML department data to answer that precisely right now."


def _collect_branch_links(dept_key: str, topic: str) -> List[str]:
    seed_urls = [
        f"{BASE_URL}programmes.php",
        f"{BASE_URL}hods.php",
        f"{BASE_URL}index.php",
        *SEARCH_URLS,
    ]
    aliases = DEPARTMENT_ALIASES.get(dept_key, [dept_key])
    hints = BRANCH_TOPIC_HINTS.get(topic, [])
    scored: List[Tuple[int, str]] = []

    for src in seed_urls:
        try:
            html = fetch_html(src)
        except Exception:
            continue
        soup = BeautifulSoup(html, "html.parser")
        for a in soup.find_all("a"):
            href = normalize_url(a.get("href", ""))
            if not href:
                continue
            text = (a.get_text(" ", strip=True) or "").lower()
            low_href = href.lower()
            score = 0
            for alias in aliases:
                alias_low = alias.lower()
                if alias_low and alias_low in text:
                    score += 4
                if alias_low and alias_low in low_href:
                    score += 4
            for kw in hints:
                if kw in text:
                    score += 2
                if kw in low_href:
                    score += 1
            if score > 0:
                scored.append((score, href))

    # Add direct search URLs that already include branch names.
    for url in SEARCH_URLS:
        low = url.lower()
        if any(alias.lower().replace(" ", "") in low.replace("-", "") for alias in aliases):
            scored.append((6, url))

    scored.sort(key=lambda t: t[0], reverse=True)
    out: List[str] = []
    seen = set()
    for _, url in scored:
        if url in seen:
            continue
        seen.add(url)
        out.append(url)
        if len(out) >= 8:
            break

    # Always keep the programme and HOD pages as broad official fallbacks.
    for fallback in [f"{BASE_URL}programmes.php", f"{BASE_URL}hods.php"]:
        if fallback not in seen:
            out.append(fallback)
    return out[:10]


def _build_branch_topic_corpus(dept_key: str, topic: str) -> Tuple[str, List[str]]:
    cache_key = f"{dept_key}|{topic}"
    now = time.time()
    cached = BRANCH_TOPIC_CACHE.get(cache_key)
    if cached and (now - cached[0] < BRANCH_TOPIC_CACHE_TTL_SECONDS):
        return cached[1], cached[2]

    aliases = [a.lower() for a in DEPARTMENT_ALIASES.get(dept_key, [dept_key])]
    hints = [h.lower() for h in BRANCH_TOPIC_HINTS.get(topic, [])]
    links = _collect_branch_links(dept_key, topic)
    chunks: List[str] = []
    used_links: List[str] = []

    for url in links:
        try:
            html = fetch_html(url)
        except Exception:
            continue
        soup = BeautifulSoup(html, "html.parser")
        raw = soup.get_text("\n", strip=True)
        lines = [re.sub(r"\s+", " ", ln).strip() for ln in raw.splitlines() if ln.strip()]

        kept: List[str] = []
        for ln in lines:
            low = ln.lower()
            alias_hit = any(_contains_keyword(low, a) for a in aliases)
            hint_hit = any(_contains_keyword(low, h) for h in hints)
            if alias_hit and (hint_hit or topic == "general"):
                kept.append(ln)

        # Fallback: keep lines with aliases even without topic words so answering still works.
        if not kept:
            for ln in lines:
                low = ln.lower()
                if any(_contains_keyword(low, a) for a in aliases):
                    kept.append(ln)
                if len(kept) >= 120:
                    break

        if kept:
            used_links.append(url)
            chunks.append("\n".join(kept[:220]))

    corpus = "\n".join(chunks)
    BRANCH_TOPIC_CACHE[cache_key] = (now, corpus, used_links)
    return corpus, used_links


def answer_branch_query(user_message: str) -> Optional[str]:
    dept_key = _detect_department_key(user_message)
    if not dept_key or dept_key == "aiml":
        return None

    asks_hod = bool(re.search(r"\b(hod|head of department)\b", user_message.lower()))
    if asks_hod:
        official_hod = lookup_hod_from_official_page(user_message)
        if official_hod:
            hod_name, hod_dept = official_hod
            dept_name = DEPARTMENT_DISPLAY.get(dept_key, dept_key.upper())
            return f"For the {dept_name} branch, the official HOD is {hod_name} ({hod_dept})."

    topic = _classify_branch_topic(user_message)
    dept_name = DEPARTMENT_DISPLAY.get(dept_key, dept_key.upper())
    corpus, links = _build_branch_topic_corpus(dept_key, topic)

    if not corpus:
        return (
            f"I could not find verified {dept_name} department text right now for that question. "
            "Please try again with specific keywords like faculty, students, syllabus, subjects, or year plan."
        )

    if topic == "faculty":
        names = _extract_named_people(corpus, max_names=12)
        if names:
            return f"For the {dept_name} branch, faculty names found on official pages include: " + ", ".join(names) + "."

    if topic == "students":
        count = _extract_student_count(corpus)
        if count is not None:
            return f"For the {dept_name} branch, the official page text currently indicates about {count} students."

    lines = _best_lines_for_topic(corpus, topic, max_lines=3)
    if not lines:
        # For sparse pages, return the first few branch-relevant lines.
        lines = [re.sub(r"\s+", " ", ln).strip() for ln in corpus.splitlines() if ln.strip()][:3]

    if lines:
        body = " ".join(lines)
        body = re.sub(r"\s+", " ", body).strip()
        if len(body) > 900:
            body = body[:897].rstrip() + "..."
        reply = f"For the {dept_name} branch, here is verified information from official pages: {body}"
        if links:
            reply += f" (Source: {links[0]})"
        if reply[-1] not in ".!?":
            reply += "."
        return reply

    if links:
        return (
            f"I found official {dept_name} pages but could not extract an exact line for that question automatically. "
            f"Please check this official page: {links[0]}"
        )

    return f"I could not find enough verified {dept_name} department data to answer that precisely right now."


def fetch_html(url: str) -> str:
    now = time.time()
    cached = _SCRAPE_CACHE.get(url)
    if cached and (now - cached[0] < CACHE_TTL_SECONDS):
        return cached[1]

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123 Safari/537.36"
    }
    r = requests.get(url, headers=headers, timeout=15)
    r.raise_for_status()
    html = r.text
    _SCRAPE_CACHE[url] = (now, html)
    return html


def normalize_url(href: str) -> Optional[str]:
    if not href:
        return None
    href = href.strip()
    if href.startswith("mailto:") or href.startswith("tel:") or href.startswith("javascript:"):
        return None
    if href.startswith("#"):
        return None
    if href.startswith("http://") or href.startswith("https://"):
        return href
    # relative
    if href.startswith("/"):
        return BASE_URL.rstrip("/") + href
    return BASE_URL.rstrip("/") + "/" + href


def extract_best_links(html: str, intent: str, max_links: int = 4) -> List[str]:
    soup = BeautifulSoup(html, "html.parser")
    anchors = soup.find_all("a")

    kws = INTENT_KEYWORDS.get(intent, [])
    ranked: List[Tuple[int, str]] = []

    for a in anchors:
        text = (a.get_text(" ", strip=True) or "").lower()
        href = normalize_url(a.get("href", ""))
        if not href:
            continue

        score = 0
        for kw in kws:
            if _contains_keyword(text, kw):
                score += 3 if " " in kw else 1

        # small boost for obvious relevant urls
        if intent in ("fee", "admissions", "placements", "exams", "results"):
            if any(token in href.lower() for token in [intent, "admission", "fee", "placement", "exam", "result"]):
                score += 1

        if score > 0:
            ranked.append((score, href))

    ranked.sort(key=lambda t: t[0], reverse=True)

    # Deduplicate while preserving rank
    out: List[str] = []
    seen = set()
    for _, url in ranked:
        if url in seen:
            continue
        seen.add(url)
        out.append(url)
        if len(out) >= max_links:
            break

    return out


def extract_snippet(
    html: str,
    keywords: List[str],
    max_chars: int = 500,
    priority_keywords: Optional[List[str]] = None,
) -> str:
    """Pick the most relevant readable block by scoring keyword overlap."""
    soup = BeautifulSoup(html, "html.parser")
    kws = [k.lower() for k in keywords if k.strip()]
    priority = [k.lower() for k in (priority_keywords or []) if k.strip()]
    if not kws:
        return ""

    # Prefer proper paragraphs first
    candidates: List = list(soup.find_all("p", limit=250))
    # Fall back to list items / divs if needed
    candidates.extend(list(soup.find_all(["li", "div"], limit=250)))

    best_text = ""
    best_score = 0
    for node in candidates:
        # Skip nav-like blocks with lots of links
        if len(node.find_all("a")) > 6:
            continue

        text = node.get_text(" ", strip=True)
        if not text:
            continue
        if len(text) < 40:
            continue
        low = text.lower()
        score = 0
        for kw in kws:
            if _contains_keyword(low, kw):
                score += 2 if " " in kw else 1
        for kw in priority:
            if _contains_keyword(low, kw):
                score += 4 if " " in kw else 2

        if score > best_score:
            best_score = score
            best_text = re.sub(r"\s+", " ", text).strip()

    if not best_text:
        return ""
    if len(best_text) > max_chars:
        best_text = best_text[: max_chars - 3].rstrip() + "..."
    return best_text


def _keywords_from_message(message: str) -> List[str]:
    """
    Extract simple keywords from a user question.
    We keep it lightweight (no extra deps) but good enough to improve snippet matching.
    """
    msg = re.sub(r"[^a-zA-Z0-9\s]", " ", message.lower())
    keep_short = {"hod", "aiml", "cse", "ece", "eee", "it", "mba", "mca", "phd", "fees"}
    tokens = [t for t in msg.split() if len(t) >= 4 or t in keep_short]
    stop = {
        "what", "when", "where", "which", "who", "whom", "whose", "why", "how",
        "tell", "give", "need", "want", "please", "about", "regarding",
        "griet", "college", "information", "details",
    }
    out: List[str] = []
    seen = set()
    for t in tokens:
        if t in stop:
            continue
        if t in seen:
            continue
        seen.add(t)
        out.append(t)
        if len(out) >= 10:
            break
    return out


def _fallback_first_paragraph(html: str, max_chars: int = 420) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for p in soup.find_all("p", limit=80):
        if len(p.find_all("a")) > 6:
            continue
        text = p.get_text(" ", strip=True)
        text = re.sub(r"\s+", " ", text).strip()
        if len(text) < 60:
            continue
        if len(text) > max_chars:
            text = text[: max_chars - 3].rstrip() + "..."
        return text
    return ""


def _department_query_terms(user_message: str) -> List[str]:
    msg = user_message.lower()
    terms = _keywords_from_message(user_message)
    aliases: Dict[str, List[str]] = {
        "aiml": ["aiml", "artificial intelligence", "machine learning", "artificial intelligence and machine learning", "cse(aiml)", "ai ml"],
        "cse": ["cse", "computer science", "computer science engineering"],
        "ece": ["ece", "electronics", "electronics and communication"],
        "eee": ["eee", "electrical", "electrical and electronics"],
        "it": ["it", "information technology", "csit"],
        "ds": ["ds", "data science", "cse(ds)", "csbs"],
        "me": ["me", "mechanical"],
        "ce": ["ce", "civil"],
        "h and s": ["h and s", "h&s", "humanities", "science"],
    }

    expanded = set(terms)
    for key, vals in aliases.items():
        if any(v in msg for v in vals):
            expanded.update(vals)
            expanded.add(key)

    return [t for t in expanded if t and t not in {"who", "hod", "head", "department"}]


def _detect_department_key(user_message: str) -> Optional[str]:
    msg = user_message.lower()
    if any(x in msg for x in ["aiml", "artificial intelligence", "machine learning", "cse(aiml)", "ai ml"]):
        return "aiml"
    if any(x in msg for x in ["data science", " cse(ds)", "csbs", " ds "]):
        return "ds"
    if re.search(r"\bc\s*\.\s*s\s*\.\s*e\b|\bcse\b|computer science", msg):
        return "cse"
    if re.search(r"\be\s*\.\s*c\s*\.\s*e\b|\bece\b|electronics and communication", msg):
        return "ece"
    if re.search(r"\be\s*\.\s*e\s*\.\s*e\b|\beee\b|electrical and electronics", msg):
        return "eee"
    if re.search(r"\bi\s*\.\s*t\b|\bit\b|information technology|csit", msg):
        return "it"
    if re.search(r"\bm\s*\.\s*e\b|\bme\b|mechanical", msg):
        return "me"
    if re.search(r"\bc\s*\.\s*e\b|\bce\b|civil", msg):
        return "ce"
    if any(x in msg for x in ["h and s", "h&s", "humanities", "science"]):
        return "h and s"
    return None


def _department_key_from_text(text: str) -> Optional[str]:
    t = text.lower()
    if "aiml" in t or "artificial intelligence" in t:
        return "aiml"
    if "data science" in t or "cse(ds)" in t or "csbs" in t:
        return "ds"
    if re.search(r"c\.?\s*s\.?\s*e", t) and "aiml" not in t and "data science" not in t:
        return "cse"
    if re.search(r"e\.?\s*c\.?\s*e", t):
        return "ece"
    if re.search(r"e\.?\s*e\.?\s*e", t):
        return "eee"
    if re.search(r"\bi\.?\s*t\b", t) or "information technology" in t or "csit" in t:
        return "it"
    if re.search(r"\bm\.?\s*e\b", t) or "mechanical" in t:
        return "me"
    if re.search(r"\bc\.?\s*e\b", t) or "civil" in t:
        return "ce"
    if "h & s" in t or "h and s" in t or "humanities" in t:
        return "h and s"
    return None


def lookup_hod_from_official_page(user_message: str) -> Optional[Tuple[str, str]]:
    """Return (name, department_text) from official HODs table when possible."""
    q_terms = _department_query_terms(user_message)
    target_key = _detect_department_key(user_message)
    if not q_terms:
        return None

    try:
        html = fetch_html(f"{BASE_URL}hods.php")
    except Exception:
        return None

    soup = BeautifulSoup(html, "html.parser")
    rows = soup.find_all("tr")
    best: Optional[Tuple[int, str, str]] = None

    for tr in rows:
        cells = [re.sub(r"\s+", " ", td.get_text(" ", strip=True)).strip() for td in tr.find_all(["td", "th"])]
        if len(cells) < 3:
            continue

        # Typical schema: S.No | Name | Department | Photo
        name = cells[1]
        dept = cells[2]
        dept_low = dept.lower()
        if "hod" not in dept_low:
            continue

        row_key = _department_key_from_text(dept)
        if target_key and row_key and row_key != target_key:
            continue

        score = 0
        if target_key and row_key == target_key:
            score += 20
        for term in q_terms:
            if _contains_keyword(dept_low, term):
                score += 3 if " " in term else 2
        # Include weaker match against the name column only as tiebreaker.
        name_low = name.lower()
        for term in q_terms:
            if _contains_keyword(name_low, term):
                score += 1

        if score <= 0:
            continue
        if best is None or score > best[0]:
            best = (score, name, dept)

    if not best:
        return None
    return best[1], best[2]


def _extract_profile_name_from_page(html: str) -> Optional[str]:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.find_all(["h4", "h3", "h2"], limit=50):
        txt = re.sub(r"\s+", " ", tag.get_text(" ", strip=True)).strip()
        if not txt:
            continue
        if re.match(r"^(Dr|Prof|Mr|Ms|Mrs)\.?\s+", txt, flags=re.IGNORECASE):
            return txt
    return None


def _lookup_dean_from_official_page(user_message: str) -> Optional[str]:
    try:
        html = fetch_html(f"{BASE_URL}deans.php")
    except Exception:
        return None

    soup = BeautifulSoup(html, "html.parser")
    rows = soup.find_all("tr")
    dean_rows: List[Tuple[str, str]] = []
    for tr in rows:
        cells = [re.sub(r"\s+", " ", td.get_text(" ", strip=True)).strip() for td in tr.find_all(["td", "th"])]
        if len(cells) < 3:
            continue
        # Expected schema: S.No | Position | Name of the Dean | Photo
        if not re.match(r"^\d+$", cells[0]):
            continue
        position = cells[1]
        name = cells[2]
        if not position or not name:
            continue
        dean_rows.append((position, name))

    if not dean_rows:
        return None

    msg_kws = [k for k in _keywords_from_message(user_message) if k not in {"dean", "deans", "name", "names"}]
    best: Optional[Tuple[int, str, str]] = None
    for position, name in dean_rows:
        pos_low = position.lower()
        name_low = name.lower()
        score = 0
        for kw in msg_kws:
            if _contains_keyword(pos_low, kw):
                score += 4 if " " in kw else 2
            if _contains_keyword(name_low, kw):
                score += 1
        if best is None or score > best[0]:
            best = (score, position, name)

    if best and best[0] > 0:
        return f"The official Dean ({best[1]}) is {best[2]}."

    # Generic dean query: return a concise official sample list.
    top = dean_rows[:4]
    sample = "; ".join([f"{p}: {n}" for p, n in top])
    return f"Official Dean roles include {sample}."


def lookup_management_from_official_pages(user_message: str) -> Optional[str]:
    msg = user_message.lower()

    if "principal" in msg:
        try:
            html = fetch_html(f"{BASE_URL}principal.php")
        except Exception:
            return None
        name = _extract_profile_name_from_page(html)
        if name:
            return f"The official Principal is {name}."

    if "director" in msg:
        try:
            html = fetch_html(f"{BASE_URL}director.php")
        except Exception:
            return None
        name = _extract_profile_name_from_page(html)
        if name:
            return f"The official Director is {name}."

    if re.search(r"\b(dean|deans)\b", msg):
        return _lookup_dean_from_official_page(user_message)

    return None


def _is_faculty_count_query(user_message: str) -> bool:
    msg = user_message.lower()
    faculty_terms = r"(faculty|staff|teachers?|teaching staff|academic staff)"
    count_terms = r"(how many|total|number of|count|strength|strength of)"
    return bool(
        re.search(rf"\b{count_terms}\b.*\b{faculty_terms}\b", msg)
        or re.search(rf"\b{faculty_terms}\b.*\b{count_terms}\b", msg)
        or re.search(r"\b(total number of faculty|total faculty|faculty count|staff count)\b", msg)
    )


@lru_cache(maxsize=1)
def _lookup_official_faculty_count() -> Optional[int]:
    """Count faculty/staff rows from the official staff list PDF."""
    try:
        raw = requests.get(STAFF_PDF_URL, timeout=30).content
        reader = PdfReader(io.BytesIO(raw))
    except Exception:
        return None

    row_start = re.compile(r"(?<!\d)(\d{1,3})\s+(Dr\.?|Sri|Mr\.?|Ms\.?|Prof\.?|M\.)", re.IGNORECASE)
    total = 0
    for page in reader.pages:
        txt = re.sub(r"\s+", " ", page.extract_text() or "").strip()
        total += len(list(row_start.finditer(txt)))

    return total or None


def lookup_official_count_answer(user_message: str) -> Optional[str]:
    if not _is_faculty_count_query(user_message):
        return None

    count = _lookup_official_faculty_count()
    if count is None:
        return (
            "I could not verify the total faculty count from the official staff list PDF right now. "
            "Please try again later or check the staff list page on the official website."
        )

    return f"The official staff list PDF shows {count} faculty members."


def _extract_requested_years(user_message: str) -> List[str]:
    years = re.findall(r"\b20\d{2}\b", user_message or "")
    out: List[str] = []
    seen = set()
    for y in years:
        if y in seen:
            continue
        seen.add(y)
        out.append(y)
    return out


def _calendar_local_file_candidates() -> List[Path]:
    base = Path(__file__).resolve().parent
    roots = [
        base / "griet_data",
        Path.home() / "OneDrive" / "Desktop" / "griet_data",
        Path.home() / "Desktop" / "griet_data",
    ]
    out: List[Path] = []
    seen = set()
    for root in roots:
        for name in ("calendar_2025-26(1yr).txt", "calendar_2025-26(2yr).txt"):
            p = root / name
            key = str(p).lower()
            if p.exists() and key not in seen:
                seen.add(key)
                out.append(p)
    return out


def _requested_btech_years(user_message: str) -> List[int]:
    msg = (user_message or "").lower()
    if re.search(r"\byear\s*1\s*(or|/|and|&)\s*2\b", msg) or re.search(r"\b1\s*(or|/|and|&)\s*2\s*year\b", msg):
        return [1, 2]
    wants_1 = bool(
        re.search(r"\b(1st|first)\s*year\b", msg)
        or re.search(r"\byear\s*1\b", msg)
        or re.search(r"\b1\s*yr\b", msg)
        or "1yr" in msg
        or re.search(r"\bi\s*b\.?\s*tech\b", msg)
        or "i b.tech" in msg
    )
    wants_2 = bool(
        re.search(r"\b(2nd|second)\s*year\b", msg)
        or re.search(r"\byear\s*2\b", msg)
        or re.search(r"\b2\s*yr\b", msg)
        or "2yr" in msg
        or re.search(r"\bii\s*b\.?\s*tech\b", msg)
        or "ii b.tech" in msg
    )
    if wants_1 and wants_2:
        return [1, 2]
    if wants_1:
        return [1]
    if wants_2:
        return [2]
    return []


def _calendar_key_points(text: str, max_points: int = 8) -> List[str]:
    normalized = re.sub(r"\n+", "\n", text or "").strip()
    if not normalized:
        return []
    chunks = [c.strip() for c in re.split(r"(?<=[.!?])\s+|\n", normalized) if c.strip()]
    keywords = [
        "orientation",
        "induction",
        "class work",
        "instructions",
        "mid-term",
        "mid term",
        "vacation",
        "end semester",
        "theory",
        "practical",
        "commence",
        "commencement",
        "semester",
    ]
    points: List[str] = []
    seen = set()
    for c in chunks:
        low = c.lower()
        if not any(k in low for k in keywords):
            continue
        line = re.sub(r"\s+", " ", c).strip()
        if len(line) < 20:
            continue
        key = line.lower()
        if key in seen:
            continue
        seen.add(key)
        points.append(line)
        if len(points) >= max_points:
            break
    return points


def answer_academic_calendar_from_local(user_message: str) -> Optional[str]:
    msg = (user_message or "").lower()
    if "calendar" not in msg and "academic calendar" not in msg:
        return None

    requested_years = _requested_btech_years(user_message)
    year_to_filename = {
        1: "calendar_2025-26(1yr).txt",
        2: "calendar_2025-26(2yr).txt",
    }

    file_by_name: Dict[str, Path] = {}
    for p in _calendar_local_file_candidates():
        file_by_name[p.name.lower()] = p

    selected: List[Tuple[int, Path]] = []
    years_to_use = requested_years or [1, 2]
    for y in years_to_use:
        name = year_to_filename.get(y, "")
        p = file_by_name.get(name.lower())
        if p:
            selected.append((y, p))

    if not selected:
        return None

    parts: List[str] = []
    for y, p in selected:
        raw = _read_text_file(p, max_chars=300_000)
        if not raw:
            continue
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        heading = (lines[0] if lines else f"Academic Calendar 2025-26 - Year {y}").replace("\u2013", "-")
        points = _calendar_key_points(raw, max_points=7)
        if not points and len(lines) > 1:
            points = lines[1:8]
        section = [f"Year {y} ({heading})"]
        section.extend([f"- {pt}" for pt in points[:7]])
        parts.append("\n".join(section))

    if not parts:
        return None

    intro = "Here is the Academic Calendar 2025-26 in text format"
    if requested_years == [1]:
        intro += " for I B.Tech (Year 1):"
    elif requested_years == [2]:
        intro += " for II B.Tech (Year 2):"
    else:
        intro += " for Year 1 and Year 2:"
    return intro + "\n" + "\n\n".join(parts)


def answer_scholarship_eligibility_query(user_message: str) -> Optional[str]:
    msg = (user_message or "").lower()
    is_scholarship_query = "scholarship" in msg or "fee reimbursement" in msg
    asks_criteria = bool(re.search(r"\b(eligibility|eligible|criteria|criterion)\b", msg))
    if not is_scholarship_query or not asks_criteria:
        return None

    base = Path(__file__).resolve().parent
    candidates = [
        base / "griet_data" / "admissions_scolarship.txt",
        Path.home() / "OneDrive" / "Desktop" / "griet_data" / "admissions_scolarship.txt",
        Path.home() / "Desktop" / "griet_data" / "admissions_scolarship.txt",
    ]
    text = ""
    for p in candidates:
        if p.exists():
            text = _read_text_file(p, max_chars=300_000)
            if text:
                break
    if not text:
        return None

    # Keep this concise and deterministic for common "eligibility criteria" questions.
    return (
        "Scholarship/Fee Reimbursement eligibility (concise):\n"
        "- SC/ST: Family income below Rs. 2 lakhs/year, no rank limit, full tuition fee reimbursement.\n"
        "- BC: Income below Rs. 1.5 lakhs (rural) or Rs. 2 lakhs (urban). Rank below 10,000 (Govt Jr College) gets full fee; above 10,000 gets Rs. 35,000. Lateral entry: below 1,000 full fee, above 1,000 gets Rs. 35,000.\n"
        "- EBC: Same income and tuition conditions as BC category.\n"
        "- BC-E (Minority): Income below Rs. 1.5 lakhs/year, no rank limit, full tuition fee reimbursement.\n"
        "- Disabled: Income below Rs. 1.5 lakhs/year, no rank limit, Rs. 35,000 tuition reimbursement.\n"
        "- Pragathi scholarship cannot be claimed along with Fee Reimbursement."
    )


def _calendar_candidate_urls() -> List[str]:
    seeds = [
        f"{BASE_URL}index.php",
        f"{BASE_URL}academics.php",
        f"{BASE_URL}programmes.php",
        f"{BASE_URL}downloads.php",
        f"{BASE_URL}notices.php",
        *SEARCH_URLS,
    ]
    out: List[str] = []
    seen = set()

    for seed in seeds:
        if seed not in seen:
            seen.add(seed)
            out.append(seed)
        try:
            html = fetch_html(seed)
        except Exception:
            continue
        soup = BeautifulSoup(html, "html.parser")
        for a in soup.find_all("a"):
            href = normalize_url(a.get("href", ""))
            if not href:
                continue
            text = (a.get_text(" ", strip=True) or "").lower()
            low_href = href.lower()
            if "calendar" in text or "academic calendar" in text or "calendar" in low_href or "almanac" in text:
                if href not in seen:
                    seen.add(href)
                    out.append(href)

    return out[:20]


def _extract_calendar_entries_from_html(html: str, years: List[str], max_entries: int = 10) -> List[str]:
    soup = BeautifulSoup(html, "html.parser")
    entries: List[Tuple[int, str]] = []
    seen = set()

    for a in soup.find_all("a"):
        txt = re.sub(r"\s+", " ", a.get_text(" ", strip=True)).strip()
        href = normalize_url(a.get("href", "")) or ""
        if not txt:
            continue
        low = txt.lower()
        if "calendar" not in low and "almanac" not in low and "calendar" not in href.lower():
            continue

        score = 0
        if "academic calendar" in low:
            score += 8
        if "calendar" in low:
            score += 5
        if "almanac" in low:
            score += 4
        if years and any(y in txt or y in href for y in years):
            score += 8
        if re.search(r"\b(odd|even|semester|sem|btech|b tech|mtech|m tech)\b", low):
            score += 2
        if score <= 0:
            continue

        entry = txt
        if href and not href.lower().endswith((".jpg", ".jpeg", ".png")):
            entry = f"{txt} ({href})"

        key = entry.lower()
        if key in seen:
            continue
        seen.add(key)
        entries.append((score, entry))

    entries.sort(key=lambda t: t[0], reverse=True)
    return [e for _, e in entries[:max_entries]]


def _extract_calendar_lines(text: str, years: List[str], max_lines: int = 12) -> List[str]:
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in text.splitlines() if ln.strip()]
    scored: List[Tuple[int, str]] = []

    for ln in lines:
        low = ln.lower()
        score = 0
        if "calendar" in low:
            score += 5
        if "academic" in low:
            score += 2
        if years and any(y in ln for y in years):
            score += 8
        if re.search(r"\b(semester|odd|even|mid|end exams?|instruction|commencement|reopening)\b", low):
            score += 2
        if score > 0 and len(ln) >= 8:
            scored.append((score, ln))

    scored.sort(key=lambda x: x[0], reverse=True)
    out: List[str] = []
    seen = set()
    for _, ln in scored:
        key = ln.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(ln)
        if len(out) >= max_lines:
            break
    return out


def answer_academic_calendar_query(user_message: str) -> Optional[str]:
    msg = (user_message or "").lower()
    if "calendar" not in msg and "academic calendar" not in msg:
        return None

    years = _extract_requested_years(user_message)
    urls = _calendar_candidate_urls()
    if not urls:
        return None

    best_lines: List[str] = []
    best_entries: List[str] = []
    best_score = -1
    best_url = ""

    for url in urls:
        try:
            html = fetch_html(url)
        except Exception:
            continue
        entries = _extract_calendar_entries_from_html(html, years=years, max_entries=10)
        soup = BeautifulSoup(html, "html.parser")
        text = soup.get_text("\n", strip=True)
        lines = _extract_calendar_lines(text, years=years, max_lines=12)
        if not lines and not entries:
            continue

        score = 0
        joined = "\n".join(lines).lower()
        joined_entries = "\n".join(entries).lower()
        score += joined.count("calendar") * 2
        score += joined_entries.count("calendar") * 4
        if "academic calendar" in joined_entries:
            score += 6
        if years:
            score += sum(3 for y in years if y in joined)
            score += sum(4 for y in years if y in joined_entries)
        if "academic" in joined:
            score += 2
        if "calendar" not in joined and "calendar" not in joined_entries:
            continue

        if score > best_score:
            best_score = score
            best_lines = lines
            best_entries = entries
            best_url = url

    if not best_lines and not best_entries:
        if years:
            return (
                f"I could not find a verified academic calendar entry for {', '.join(years)} on currently reachable official pages. "
                "Please try again, and I will fetch the latest text update when the page is available."
            )
        return "I could not find a verified academic calendar text entry on currently reachable official pages."

    intro = "Here is the academic calendar information in text format"
    if years:
        intro += f" for {', '.join(years)}"
    intro += ":"

    formatted: List[str] = []
    source_from_entry = ""
    if best_entries:
        formatted.extend([f"- {entry}" for entry in best_entries])
        m = re.search(r"\((https?://[^)]+)\)", best_entries[0])
        if m:
            source_from_entry = m.group(1)
    if best_lines:
        existing = "\n".join(best_entries).lower()
        for ln in best_lines:
            low_ln = ln.lower()
            if "calendar" not in low_ln and not any(y in ln for y in years):
                continue
            if ln.lower() in existing:
                continue
            formatted.append(f"- {ln}")
            if len(formatted) >= 12:
                break

    body = "\n".join(formatted[:12])
    if source_from_entry:
        body += f"\nPrimary source page: {source_from_entry}"
    elif best_url:
        body += f"\nPrimary source page: {best_url}"
    return f"{intro}\n{body}"


def _extract_hod_snippet(html: str, dept_keywords: List[str], max_chars: int = 500) -> str:
    """Extract a focused HOD/head-of-department line/window from page text."""
    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text("\n", strip=True)
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in text.splitlines() if ln.strip()]
    dept_kws = [k.lower() for k in dept_keywords if k.lower() not in {"hod", "head", "department"}]

    fallback = ""
    for i, line in enumerate(lines):
        low = line.lower()
        if re.search(r"\b(hod|head of department)\b", low):
            window = " ".join(lines[max(0, i - 2): i + 3])
            window = re.sub(r"\s+", " ", window).strip()
            if not fallback:
                fallback = window
            if not dept_kws or any(kw in window.lower() for kw in dept_kws):
                if len(window) > max_chars:
                    window = window[: max_chars - 3].rstrip() + "..."
                return window

    if fallback:
        if len(fallback) > max_chars:
            fallback = fallback[: max_chars - 3].rstrip() + "..."
        return fallback
    return ""


def scrape_for_intent(intent: str, user_message: str = "") -> ScrapeResult:
    """
    Search across a curated set of important GRIET pages and return
    the best-matching snippet + source URLs for this intent.
    """
    intent_kws = INTENT_KEYWORDS.get(intent, [])
    msg_kws = _keywords_from_message(user_message) if user_message else []
    asks_hod = bool(re.search(r"\b(hod|head of department)\b", user_message.lower()))

    if msg_kws:
        filtered_intent_kws = [k for k in intent_kws if k not in {"about", "college", "griet"}]
        kws = list(dict.fromkeys([*msg_kws, *filtered_intent_kws]))
    else:
        kws = list(dict.fromkeys(intent_kws))

    best_snippet: str = ""
    best_snippet_score: int = -1
    ranked_urls: List[Tuple[int, str]] = []
    best_url: Optional[str] = None

    for url in SEARCH_URLS:
        try:
            html = fetch_html(url)
        except Exception:
            continue

        soup = BeautifulSoup(html, "html.parser")
        text = soup.get_text(" ", strip=True).lower()
        score = 0
        for kw in intent_kws:
            if _contains_keyword(text, kw):
                score += 2 if " " in kw else 1
        for kw in msg_kws:
            if _contains_keyword(text, kw):
                score += 4 if " " in kw else 2

        if asks_hod and ("hod" in text or "head of department" in text):
            score += 8

        url_low = url.lower()
        if "aiml" in user_message.lower() and "aiml" in url_low:
            score += 10
        # Strong URL boosts help choose the right official page.
        if intent == "placements" and "placements" in url_low:
            score += 10
        if intent == "fee" and "fee" in url_low:
            score += 8
        if intent == "admissions" and "admission" in url_low:
            score += 8
        if intent == "syllabus" and "syllabus" in url_low:
            score += 8

        if score == 0:
            continue

        ranked_urls.append((score, url))
        if best_url is None or score > ranked_urls[0][0]:
            best_url = url

        # Try to extract a focused snippet from this page
        snippet = extract_snippet(html, keywords=kws, priority_keywords=msg_kws)
        if asks_hod:
            hod_snippet = _extract_hod_snippet(html, msg_kws)
            if hod_snippet:
                snippet = hod_snippet
        url_low = url.lower()
        # Placements pages often have lots of links; relax extraction.
        if intent == "placements" and "placements" in url_low and not snippet:
            snippet = _fallback_first_paragraph(html, max_chars=700)

        if asks_hod and snippet and not re.search(r"\b(hod|head of department)\b", snippet.lower()):
            snippet = ""

        snippet_score = score
        if asks_hod and snippet:
            if re.search(r"\b(hod|head of department)\b", snippet.lower()):
                snippet_score += 10
            else:
                snippet_score -= 4

        if snippet and snippet_score > best_snippet_score:
            best_snippet = snippet
            best_snippet_score = snippet_score

    ranked_urls.sort(key=lambda t: t[0], reverse=True)
    sources = [url for _, url in ranked_urls[:4]]

    # If we found relevant pages but no keyword-matching snippet, fall back to a readable paragraph
    if not best_snippet and sources and not asks_hod:
        try:
            html = fetch_html(sources[0])
            best_snippet = _fallback_first_paragraph(html)
        except Exception:
            pass

    return ScrapeResult(summary=best_snippet, sources=sources)

@dataclass
class LocalHit:
    path: str
    score: int
    snippet: str


def _iter_text_files(folder: Path) -> Iterable[Path]:
    if not folder.exists() or not folder.is_dir():
        return []
    return list(folder.rglob("*.txt"))


def _read_text_file(p: Path, max_chars: int = 250_000) -> str:
    try:
        data = p.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return ""
    if len(data) > max_chars:
        data = data[:max_chars]
    return data


def search_local_griet_data(user_message: str, intent: str, max_hits: int = 3) -> List[LocalHit]:
    """
    Lightweight local search over ./griet_data/*.txt.
    Scores documents by keyword overlap and returns best snippets.
    """
    base = Path(__file__).resolve().parent
    candidates = [
        base / "griet_data",
        Path.home() / "OneDrive" / "Desktop" / "griet_data",
        Path.home() / "Desktop" / "griet_data",
    ]

    files: List[Path] = []
    for c in candidates:
        files = list(_iter_text_files(c))
        if files:
            break
    if not files:
        return []

    intent_kws = INTENT_KEYWORDS.get(intent, [])
    msg_kws = _keywords_from_message(user_message)
    kws = list(dict.fromkeys([*msg_kws, *intent_kws]))
    if not kws:
        return []

    hits: List[LocalHit] = []
    base_dir = Path(__file__).resolve().parent
    for f in files:
        text = _read_text_file(f)
        if not text:
            continue
        filename = f.name.lower()
        low = text.lower()

        # Break file into passages (blank-line separated) and score passages.
        passages = [p.strip() for p in re.split(r"\n\s*\n+", text) if p.strip()]
        if not passages:
            passages = [text]

        best_passage = ""
        best_score = 0
        for p in passages:
            plow = p.lower()
            score = 0
            for kw in intent_kws:
                if kw and _contains_keyword(plow, kw.lower()):
                    score += 3 if " " in kw else 1
            for kw in msg_kws:
                if kw and _contains_keyword(plow, kw.lower()):
                    score += 5 if " " in kw else 2
            # Light boost for "more structured" passages
            if len(p) < 80:
                score -= 1
            if score > best_score:
                best_score = score
                best_passage = p

        # File-level boosts (helps pick the right file like academics_syllabus.txt)
        file_boost = 0
        if intent == "syllabus" and "syllabus" in filename:
            file_boost += 20
        if intent == "placements" and "placement" in filename:
            file_boost += 20
        if intent == "admissions" and "admission" in filename:
            file_boost += 10
        if intent == "fee" and "fee" in filename:
            file_boost += 10
        if intent == "calendar" and "calendar" in filename:
            file_boost += 10

        total_score = best_score + file_boost
        if total_score <= 0:
            continue

        snippet = re.sub(r"\s+", " ", best_passage).strip()
        # Allow longer snippets now (user prefers correctness over brevity)
        if len(snippet) > 1400:
            snippet = snippet[:1397].rstrip() + "..."

        try:
            display_path = str(f.relative_to(base_dir))
        except ValueError:
            display_path = str(f)

        hits.append(LocalHit(path=display_path, score=total_score, snippet=snippet))

    hits.sort(key=lambda h: h.score, reverse=True)
    return hits[:max_hits]


# --- Flask app ---
app = Flask(__name__, static_folder="static", template_folder="templates")
app.secret_key = "dev-secret-change-me"  # mini-project
app.config["SESSION_COOKIE_NAME"] = "smart_college_session"
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
init_db()
migrate_db_roles_if_needed()


@app.get("/")
def index():
    return render_template("index.html")


@app.get("/api/me")
def me():
    if session.get("username"):
        return jsonify({
            "authenticated": True,
            "username": session.get("username"),
            "role": session.get("role"),
        })
    return jsonify({"authenticated": False})


@app.post("/api/login")
def login():
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""
    requested_role = (data.get("role") or "").strip().lower()

    if not username or not password:
        return jsonify({"error": "Username and password are required."}), 400
    if requested_role and requested_role not in VALID_ROLES:
        return jsonify({"error": "Role must be student or faculty."}), 400

    with _db() as conn:
        row = conn.execute(
            "SELECT username, password_hash, role FROM users WHERE username = ?",
            (username,),
        ).fetchone()

    if not row or not check_password_hash(row["password_hash"], password):
        return jsonify({"error": "Invalid username/password."}), 401
    if requested_role and row["role"] != requested_role:
        return jsonify({"error": f"That account is registered as {row['role']}. Please select the correct role."}), 403

    session["username"] = row["username"]
    session["role"] = row["role"]
    return jsonify({"ok": True, "username": row["username"], "role": row["role"]})


@app.post("/api/register")
def register():
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""
    role = (data.get("role") or "").strip().lower() or "student"
    if not username or not password:
        return jsonify({"error": "Username and password are required."}), 400
    if role not in VALID_ROLES:
        return jsonify({"error": "Role must be student or faculty."}), 400
    if len(username) < 3:
        return jsonify({"error": "Username must be at least 3 characters."}), 400
    if len(password) < 6:
        return jsonify({"error": "Password must be at least 6 characters."}), 400

    pw_hash = generate_password_hash(password)
    try:
        with _db() as conn:
            conn.execute(
                "INSERT INTO users (username, password_hash, role, created_at) VALUES (?, ?, ?, ?)",
                (username, pw_hash, role, int(time.time())),
            )
            conn.commit()
    except sqlite3.IntegrityError:
        return jsonify({"error": "Username already exists. Please login instead."}), 409

    session["username"] = username
    session["role"] = role
    return jsonify({"ok": True, "username": username, "role": role})


@app.post("/api/logout")
def logout():
    session.clear()
    return jsonify({"ok": True})


def require_auth() -> Optional[Tuple[dict, int]]:
    if not session.get("username") or not session.get("role"):
        return {"error": "Please login first."}, 401
    return None


def role_guard(role: str, intent: str) -> Optional[str]:
    allowed = ROLE_ALLOWED_INTENTS.get(role, [])
    if intent not in allowed:
        if role == "faculty":
            return "Faculty accounts can access: courses, syllabus, exams, results, academic calendar, contact, and general info. This topic is student-only."
        return "Your role does not have access to this category."
    return None


def generate_reply(role: str, intent: str, user_message: str) -> Tuple[str, List[str]]:
    # Role-based intro
    role_prefix = "Student"

    aiml_answer = answer_aiml_query(user_message)
    if aiml_answer:
        return (f"({role_prefix}) {aiml_answer}", [])

    branch_answer = answer_branch_query(user_message)
    if branch_answer:
        return (f"({role_prefix}) {branch_answer}", [])

    official_count = lookup_official_count_answer(user_message)
    if official_count:
        return (f"({role_prefix}) {official_count}", [])

    official_management = lookup_management_from_official_pages(user_message)
    if official_management:
        return (f"({role_prefix}) {official_management}", [])

    scholarship_criteria = answer_scholarship_eligibility_query(user_message)
    if scholarship_criteria:
        return (f"({role_prefix}) {scholarship_criteria}", [])

    if intent == "calendar":
        local_calendar_answer = answer_academic_calendar_from_local(user_message)
        if local_calendar_answer:
            return (f"({role_prefix}) {local_calendar_answer}", [])
        calendar_answer = answer_academic_calendar_query(user_message)
        if calendar_answer:
            return (f"({role_prefix}) {calendar_answer}", [])

    local_hits = search_local_griet_data(user_message=user_message, intent=intent)
    asks_hod = bool(re.search(r"\b(hod|head of department)\b", user_message.lower()))
    msg_kws = _keywords_from_message(user_message)
    dept_kws = [k for k in msg_kws if k not in {"hod", "head", "department"}]

    if asks_hod:
        official_hod = lookup_hod_from_official_page(user_message)
        if official_hod:
            hod_name, hod_dept = official_hod
            hod_name = hod_name.strip().rstrip(".")
            hod_dept = hod_dept.strip().rstrip(".")
            return (
                f"({role_prefix}) The official HOD details are: {hod_name} - {hod_dept}.",
                [],
            )

    if asks_hod:
        local_hits = [
            h for h in local_hits
            if re.search(r"\b(hod|head of department)\b", h.snippet.lower())
        ]
        if dept_kws:
            local_hits = [
                h for h in local_hits
                if any(dk in h.snippet.lower() for dk in dept_kws)
            ]

    # Dynamic website fallback when local is missing/weak.
    # "Weak" is heuristic: low score or very short snippet.
    scraped = ScrapeResult(summary="", sources=[])
    local_best_score = local_hits[0].score if local_hits else 0
    local_best_len = len(local_hits[0].snippet) if local_hits else 0
    should_scrape = (not local_hits) or (local_best_score < 18) or (local_best_len < 140)
    if should_scrape:
        try:
            scraped = scrape_for_intent(intent, user_message=user_message)
        except Exception:
            scraped = ScrapeResult(summary="", sources=[])

    if asks_hod and scraped.summary and dept_kws:
        if not any(dk in scraped.summary.lower() for dk in dept_kws):
            scraped = ScrapeResult(summary="", sources=scraped.sources)

    if intent == "syllabus":
        base = "Here is the syllabus information."
    elif intent == "contact":
        base = "You can use the official website for contact details."
    elif intent == "general":
        base = "I can help with admissions, fee structure, courses, placements, exams, results, and academic calendar."
    else:
        base = f"Here is information related to {intent}."

    parts: List[str] = [f"({role_prefix}) {base}"]

    def _finalize_answer(text: str, max_chars: int = 1400) -> str:
        """
        Ensure answers don't end mid-word and always end with a full stop (or !/?).
        """
        t = re.sub(r"\s+", " ", (text or "")).strip()
        if not t:
            return ""
        if len(t) > max_chars:
            cut = t[:max_chars]
            # Prefer cutting at a sentence boundary.
            last_end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
            if last_end > 80:
                cut = cut[: last_end + 1]
            else:
                # Otherwise cut at last whitespace to avoid mid-word.
                ws = cut.rfind(" ")
                if ws > 80:
                    cut = cut[:ws]
            t = cut.strip()
        # Remove trailing ellipses artifacts
        t = re.sub(r"\.{3,}$", "", t).strip()
        if t and t[-1] not in ".!?":
            t += "."
        return t

    def _syllabus_overview_from_text(text: str) -> str:
        regs = re.findall(r"\bGR\s*\d+\b", text, flags=re.IGNORECASE)
        regs = [r.upper().replace(" ", "") for r in regs]
        # de-dup keep order
        regs_out: List[str] = []
        seen = set()
        for r in regs:
            if r not in seen:
                seen.add(r)
                regs_out.append(r)

        # Branch lines: take consecutive non-empty lines after the branch intro
        branches: List[str] = []
        lines = [ln.strip() for ln in text.splitlines()]
        start_idx = None
        for i, ln in enumerate(lines):
            if ln.lower().startswith("the b.tech syllabus is available for"):
                start_idx = i + 1
                break
        if start_idx is not None:
            for ln in lines[start_idx:]:
                if not ln:
                    break
                if ln.lower().startswith("for older regulations"):
                    break
                branches.append(ln)

        out_parts: List[str] = []
        if regs_out:
            out_parts.append("The B.Tech syllabus is available under the following regulations:")
            out_parts.append(", ".join(regs_out) + ".")
        if branches:
            out_parts.append("")
            out_parts.append("The B.Tech syllabus is available for the following branches:")
            out_parts.extend(branches)
        if out_parts:
            return "\n".join(out_parts).strip()
        return ""

    def _load_academics_syllabus_text() -> str:
        base = Path(__file__).resolve().parent
        candidates = [
            base / "griet_data" / "academics_syllabus.txt",
            Path.home() / "OneDrive" / "Desktop" / "griet_data" / "academics_syllabus.txt",
            Path.home() / "Desktop" / "griet_data" / "academics_syllabus.txt",
        ]
        for p in candidates:
            if p.exists():
                return _read_text_file(p, max_chars=400_000)
        return ""

    if intent == "syllabus":
        full = _load_academics_syllabus_text()
        if full:
            parts.append(_finalize_answer(_syllabus_overview_from_text(full) or full, max_chars=2000))
        elif local_hits:
            parts.append(_finalize_answer(local_hits[0].snippet))
        else:
            if scraped.summary:
                parts.append(_finalize_answer(scraped.summary))
            else:
                parts.append("I couldn't find the local `academics_syllabus.txt` file to answer this. Please ensure it exists in your `griet_data` folder.")
    elif intent == "placements":
        # For placements, prefer official placements page content when available.
        if scraped.summary:
            parts.append(_finalize_answer(scraped.summary))
        elif local_hits:
            parts.append(_finalize_answer(local_hits[0].snippet))
        else:
            parts.append("I couldn't find placements information in local files or extract it from the official site.")
    elif local_hits:
        # If we scraped and it looks more relevant/complete, prefer it.
        if scraped.summary and (len(scraped.summary) > len(local_hits[0].snippet) + 80):
            parts.append(_finalize_answer(scraped.summary))
        else:
            parts.append(_finalize_answer(local_hits[0].snippet))
    elif scraped.summary:
        parts.append(_finalize_answer(scraped.summary))
    elif asks_hod:
        parts.append(
            "I could not find a verified HOD line for that department in the available local files or current scraped page text. "
            "Please check the department page/contact section on the official site for the latest HOD update."
        )
    else:
        parts.append(
            "I couldn’t find a clear text passage for that exact question in local files or extract it from the official site. "
            "Try adding 1-2 strong keywords (e.g., 'fee structure', 'exam notifications', 'admission procedure')."
        )

    # User requested text-only answers: do not return/display sources.
    sources: List[str] = []

    return "\n\n".join(parts), sources


@app.post("/api/chat")
def chat():
    auth_error = require_auth()
    if auth_error:
        return jsonify(auth_error[0]), auth_error[1]

    data = request.get_json(silent=True) or {}
    message = (data.get("message") or "").strip()
    if not message:
        return jsonify({"error": "Message is required."}), 400

    role = session.get("role")
    intent = detect_intent(message)

    denied = role_guard(role, intent)
    if denied:
        return jsonify({"reply": denied, "sources": []})

    reply, sources = generate_reply(role=role, intent=intent, user_message=message)
    return jsonify({
        "reply": reply,
        "intent": intent,
        "sources": sources,
    })


if __name__ == "__main__":
    import os

    port = int(os.getenv("PORT", "5001"))
    app.run(host="127.0.0.1", port=port, debug=True)
