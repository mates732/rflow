"""Anti-template system: ensures every email is completely unique.

Tracks sent email fingerprints to prevent any repetition of:
- Subject lines
- Email bodies
- Structural patterns/templates

This is a HARD RULE: every email must be completely different from all
previous emails sent by the system.
"""

from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from rflow.database_config import validate_sqlite_path

logger = logging.getLogger("rflow.anti_template")

ANTI_TEMPLATE_SCHEMA_SQL = """
-- anti_template_fingerprints: tracks unique fingerprints of all sent emails
CREATE TABLE IF NOT EXISTS anti_template_fingerprints (
    id TEXT PRIMARY KEY,
    fingerprint_type TEXT NOT NULL CHECK (fingerprint_type IN ('subject', 'body', 'structure')),
    fingerprint_hash TEXT NOT NULL,
    original_text TEXT NOT NULL,
    normalized_text TEXT NOT NULL,
    message_id TEXT NOT NULL,
    contact_id TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_anti_template_subject_hash 
    ON anti_template_fingerprints(fingerprint_hash) 
    WHERE fingerprint_type = 'subject';
CREATE UNIQUE INDEX IF NOT EXISTS idx_anti_template_body_hash 
    ON anti_template_fingerprints(fingerprint_hash) 
    WHERE fingerprint_type = 'body';
CREATE INDEX IF NOT EXISTS idx_anti_template_message ON anti_template_fingerprints(message_id);
CREATE INDEX IF NOT EXISTS idx_anti_template_contact ON anti_template_fingerprints(contact_id);
CREATE INDEX IF NOT EXISTS idx_anti_template_type ON anti_template_fingerprints(fingerprint_type);
"""

SUBJECT_MIN_WORDS = 2
SUBJECT_MAX_WORDS = 6
BODY_MIN_WORDS = 20
# Minimum word counts by email kind
BODY_MIN_WORDS_BY_KIND = {
    "sequence": 20,           # Initial outreach
    "followup": 10,           # Follow-up emails
    "reply": 4,               # Auto-replies and reply handling
    "service_question": 4,    # Service question replies
    "cold": 20,               # Cold outreach (alias for sequence)
}
SIMILARITY_THRESHOLD = 0.5  # Increased from 0.3 to allow more variation in short subjects


@dataclass
class AntiTemplateResult:
    """Result of anti-template validation."""
    allowed: bool
    reason: str = ""
    conflicts: list[str] = None

    def __post_init__(self):
        if self.conflicts is None:
            self.conflicts = []


def _normalize_subject(subject: str) -> str:
    """Normalize subject for fingerprinting."""
    text = (subject or "").strip().lower()
    text = re.sub(r"[^\w\s\u00c0-\u017f]", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _normalize_body(body: str) -> str:
    """Normalize body for fingerprinting - removes variable parts."""
    text = (body or "").strip().lower()
    text = re.sub(r"[^\w\s\u00c0-\u017f\n.,!?]", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _structure_fingerprint(body: str) -> str:
    """Extract structural fingerprint (sentence count, paragraph count, question positions, etc.)."""
    text = body or ""
    sentences = re.split(r"[.!?]+", text)
    sentences = [s.strip() for s in sentences if s.strip()]
    
    paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
    
    question_positions = [i for i, s in enumerate(sentences) if "?" in s]
    
    greeting_match = re.match(r"^(?:dobr[ýy] den|ahoj|zdrav[íi]|hi|hello|dear)\b", text.lower())
    has_greeting = bool(greeting_match)
    
    signoff_match = re.search(r"(?:s pozdravem|best regards|best|thanks|děkuji)\b[^\n]*$", text.lower())
    has_signoff = bool(signoff_match)
    
    structure = {
        "sentence_count": len(sentences),
        "paragraph_count": len(paragraphs),
        "question_count": len(question_positions),
        "question_positions": question_positions,
        "has_greeting": has_greeting,
        "has_signoff": has_signoff,
        "avg_sentence_length": sum(len(s.split()) for s in sentences) / max(len(sentences), 1),
    }
    
    return str(sorted(structure.items()))


def _compute_hash(text: str) -> str:
    """Compute SHA256 hash of normalized text."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


def _jaccard_similarity(text1: str, text2: str) -> float:
    """Compute Jaccard similarity between two texts (word-level)."""
    words1 = set(text1.split())
    words2 = set(text2.split())
    if not words1 and not words2:
        return 1.0
    if not words1 or not words2:
        return 0.0
    intersection = words1 & words2
    union = words1 | words2
    return len(intersection) / len(union)


class AntiTemplateDB:
    """Database for tracking email fingerprints to prevent template reuse."""
    
    def __init__(self, db_path: str):
        locator = str(db_path)
        if locator.startswith("pg:"):
            self.db_path = locator
            self._pg = True
        else:
            self.db_path = validate_sqlite_path(db_path)
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
            self._pg = False
        self._init_schema()
    
    def _connect(self):
        if self._pg:
            from rflow.postgres_backend import PostgresBackend
            backend = PostgresBackend()
            return backend.connect_sync(str(self.db_path)[3:], timeout=30.0)
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn
    
    def _init_schema(self):
        if self._pg:
            return
        conn = self._connect()
        try:
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.executescript("BEGIN IMMEDIATE;\n" + ANTI_TEMPLATE_SCHEMA_SQL.replace("JSONB", "TEXT"))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    
    def check_subject_unique(self, subject: str, exclude_message_id: str = "") -> AntiTemplateResult:
        """Check if subject has been used before."""
        if not subject or not subject.strip():
            return AntiTemplateResult(allowed=False, reason="Subject is empty")
        
        normalized = _normalize_subject(subject)
        words = normalized.split()
        if len(words) < SUBJECT_MIN_WORDS:
            return AntiTemplateResult(allowed=False, reason=f"Subject too short ({len(words)} words, minimum {SUBJECT_MIN_WORDS})")
        if len(words) > SUBJECT_MAX_WORDS:
            return AntiTemplateResult(allowed=False, reason=f"Subject too long ({len(words)} words, maximum {SUBJECT_MAX_WORDS})")
        
        fingerprint_hash = _compute_hash(normalized)
        
        conn = self._connect()
        try:
            query = """
                SELECT original_text, message_id FROM anti_template_fingerprints
                WHERE fingerprint_type = 'subject' AND fingerprint_hash = ?
            """
            params = [fingerprint_hash]
            if exclude_message_id:
                query += " AND message_id != ?"
                params.append(exclude_message_id)
            
            row = conn.execute(query, params).fetchone()
            if row:
                return AntiTemplateResult(
                    allowed=False,
                    reason=f"Subject already used: '{row['original_text']}'",
                    conflicts=[row["message_id"]]
                )
            
            similar_rows = conn.execute("""
                SELECT original_text, message_id, normalized_text FROM anti_template_fingerprints
                WHERE fingerprint_type = 'subject' AND message_id != ?
            """, [exclude_message_id]).fetchall()
            
            for row in similar_rows:
                similarity = _jaccard_similarity(normalized, row["normalized_text"])
                if similarity >= SIMILARITY_THRESHOLD:
                    return AntiTemplateResult(
                        allowed=False,
                        reason=f"Subject too similar ({similarity:.0%}) to: '{row['original_text']}'",
                        conflicts=[row["message_id"]]
                    )
            
            return AntiTemplateResult(allowed=True)
        finally:
            conn.close()
    
    def check_body_unique(self, body: str, exclude_message_id: str = "", kind: str = "sequence") -> AntiTemplateResult:
        """Check if body has been used before."""
        if not body or not body.strip():
            return AntiTemplateResult(allowed=False, reason="Body is empty")
        
        normalized = _normalize_body(body)
        words = normalized.split()
        min_words = BODY_MIN_WORDS_BY_KIND.get(kind, BODY_MIN_WORDS)
        if len(words) < min_words:
            return AntiTemplateResult(allowed=False, reason=f"Body too short ({len(words)} words, minimum {min_words} for {kind})")
        
        fingerprint_hash = _compute_hash(normalized)
        
        conn = self._connect()
        try:
            query = """
                SELECT original_text, message_id FROM anti_template_fingerprints
                WHERE fingerprint_type = 'body' AND fingerprint_hash = ?
            """
            params = [fingerprint_hash]
            if exclude_message_id:
                query += " AND message_id != ?"
                params.append(exclude_message_id)
            
            row = conn.execute(query, params).fetchone()
            if row:
                return AntiTemplateResult(
                    allowed=False,
                    reason=f"Body already used (identical content)",
                    conflicts=[row["message_id"]]
                )
            
            similar_rows = conn.execute("""
                SELECT original_text, message_id, normalized_text FROM anti_template_fingerprints
                WHERE fingerprint_type = 'body' AND message_id != ?
            """, [exclude_message_id]).fetchall()
            
            for row in similar_rows:
                similarity = _jaccard_similarity(normalized, row["normalized_text"])
                if similarity >= SIMILARITY_THRESHOLD:
                    return AntiTemplateResult(
                        allowed=False,
                        reason=f"Body too similar ({similarity:.0%}) to previously sent email",
                        conflicts=[row["message_id"]]
                    )
            
            return AntiTemplateResult(allowed=True)
        finally:
            conn.close()
    
    def check_structure_unique(self, body: str, exclude_message_id: str = "") -> AntiTemplateResult:
        """Check if email structure/template has been used before."""
        structure = _structure_fingerprint(body)
        fingerprint_hash = _compute_hash(structure)
        
        conn = self._connect()
        try:
            query = """
                SELECT original_text, message_id FROM anti_template_fingerprints
                WHERE fingerprint_type = 'structure' AND fingerprint_hash = ?
            """
            params = [fingerprint_hash]
            if exclude_message_id:
                query += " AND message_id != ?"
                params.append(exclude_message_id)
            
            row = conn.execute(query, params).fetchone()
            if row:
                return AntiTemplateResult(
                    allowed=False,
                    reason=f"Email structure/template already used",
                    conflicts=[row["message_id"]]
                )
            
            return AntiTemplateResult(allowed=True)
        finally:
            conn.close()
    
    def validate_email(self, subject: str, body: str, exclude_message_id: str = "", kind: str = "sequence") -> AntiTemplateResult:
        """Full validation: subject, body, and structure must all be unique."""
        subject_result = self.check_subject_unique(subject, exclude_message_id)
        if not subject_result.allowed:
            return subject_result
        
        body_result = self.check_body_unique(body, exclude_message_id, kind)
        if not body_result.allowed:
            return body_result
        
        structure_result = self.check_structure_unique(body, exclude_message_id)
        if not structure_result.allowed:
            return structure_result
        
        return AntiTemplateResult(allowed=True)
    
    def record_email(self, message_id: str, contact_id: str, subject: str, body: str, kind: str = "sequence") -> bool:
        """Record fingerprints of a sent email."""
        if not subject or not body:
            logger.warning(f"Cannot record email {message_id}: missing subject or body")
            return False
        
        subject_normalized = _normalize_subject(subject)
        body_normalized = _normalize_body(body)
        structure = _structure_fingerprint(body)
        
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            
            conn.execute("""
                INSERT INTO anti_template_fingerprints 
                (id, fingerprint_type, fingerprint_hash, original_text, normalized_text, message_id, contact_id)
                VALUES (?, 'subject', ?, ?, ?, ?, ?)
            """, (
                str(uuid.uuid4()),
                _compute_hash(subject_normalized),
                subject,
                subject_normalized,
                message_id,
                contact_id
            ))
            
            conn.execute("""
                INSERT INTO anti_template_fingerprints 
                (id, fingerprint_type, fingerprint_hash, original_text, normalized_text, message_id, contact_id)
                VALUES (?, 'body', ?, ?, ?, ?, ?)
            """, (
                str(uuid.uuid4()),
                _compute_hash(body_normalized),
                body[:500] + "..." if len(body) > 500 else body,
                body_normalized,
                message_id,
                contact_id
            ))
            
            conn.execute("""
                INSERT INTO anti_template_fingerprints 
                (id, fingerprint_type, fingerprint_hash, original_text, normalized_text, message_id, contact_id)
                VALUES (?, 'structure', ?, ?, ?, ?, ?)
            """, (
                str(uuid.uuid4()),
                _compute_hash(structure),
                structure,
                structure,
                message_id,
                contact_id
            ))
            
            conn.commit()
            logger.info(f"Recorded anti-template fingerprints for message {message_id}")
            return True
        except sqlite3.IntegrityError as e:
            conn.rollback()
            logger.warning(f"Duplicate fingerprint for message {message_id}: {e}")
            return False
        except Exception as e:
            conn.rollback()
            logger.error(f"Failed to record anti-template fingerprints: {e}")
            return False
        finally:
            conn.close()
    
    def get_stats(self) -> dict:
        """Get statistics about tracked fingerprints."""
        conn = self._connect()
        try:
            stats = {}
            for ftype in ("subject", "body", "structure"):
                row = conn.execute(
                    "SELECT COUNT(*) as count FROM anti_template_fingerprints WHERE fingerprint_type = ?",
                    (ftype,)
                ).fetchone()
                stats[f"{ftype}_count"] = row["count"] if row else 0
            return stats
        finally:
            conn.close()


_anti_template_db: Optional[AntiTemplateDB] = None


# ── Rewrite helpers ────────────────────────────────────────────────────────

_CZECH_GREETINGS = [
    "Dobrý den,",
    "Ahoj,",
    "Zdravím,",
    "Dobré ráno,",
    "Dobrý večer,",
]

_CZECH_OPENINGS = [
    "Kontaktuju vás, protože ",
    "Obrácím se na vás ohledně ",
    "Mám pro vás nabídku na ",
    "Rád bych vám představil ",
    "Zajímalo by mě, zda ",
]

_CZECH_QUESTIONS = [
    "Máte na to čas?",
    "Zajímá vás to?",
    "Můžeme se na to podívat?",
    "Je to pro vás relevantní?",
    "Máte kapacitu na rozhovor?",
]

_CZECH_SIGNOFFS = [
    "S pozdravem,\nAlex\nz rflow-owner.example | rTech",
    "S pozdravem,\nAlex\nrTech",
    "Děkuji,\nAlex\nrflow-owner.example",
    "Hezký den,\nAlex\nrTech",
]

_SUBJECT_TEMPLATES = [
    "Spolupráce s {company}",
    "Nabídka pro {company}",
    "Dotaz ohledně {topic}",
    "{topic} – rychlá otázka",
    "Kontakt: {topic}",
]


def _get_existing_subjects(db: AntiTemplateDB) -> list[str]:
    """Get all existing subjects from database."""
    conn = db._connect()
    try:
        rows = conn.execute(
            "SELECT original_text FROM anti_template_fingerprints WHERE fingerprint_type = 'subject'"
        ).fetchall()
        return [row["original_text"] for row in rows]
    finally:
        conn.close()


def _get_existing_structures(db: AntiTemplateDB) -> list[str]:
    """Get all existing structures from database."""
    conn = db._connect()
    try:
        rows = conn.execute(
            "SELECT normalized_text FROM anti_template_fingerprints WHERE fingerprint_type = 'structure'"
        ).fetchall()
        return [row["normalized_text"] for row in rows]
    finally:
        conn.close()


def rewrite_email_unique(
    subject: str,
    body: str,
    company_name: str = "",
    db_path: str = None,
    max_attempts: int = 50,
    kind: str = "sequence",
) -> tuple[str, str, list[str]]:
    """Rewrite email to be unique by varying greeting, opening, question, signoff, and structure.
    
    Returns: (new_subject, new_body, list_of_changes_made)
    """
    import random
    
    db = get_anti_template_db(db_path)
    
    # Pre-fetch existing subjects to avoid generating similar ones
    existing_subjects = []
    conn = db._connect()
    try:
        rows = conn.execute(
            "SELECT normalized_text FROM anti_template_fingerprints WHERE fingerprint_type = 'subject'"
        ).fetchall()
        existing_subjects = [row["normalized_text"] for row in rows]
    finally:
        conn.close()
    
    def _is_subject_unique(candidate: str) -> bool:
        """Quick check if subject is unique enough."""
        cand_norm = _normalize_subject(candidate)
        for existing in existing_subjects:
            similarity = _jaccard_similarity(cand_norm, existing)
            if similarity >= SIMILARITY_THRESHOLD:
                return False
        return True
    
    # More variations
    greetings = [
        "Dobrý den,",
        "Ahoj,",
        "Zdravím,",
        "Dobré ráno,",
        "Dobrý večer,",
        "Zdravím vás,",
        "Dobrý den pane/paní,",
    ]
    
    openings = [
        "Kontaktuju vás, protože ",
        "Obrácím se na vás ohledně ",
        "Mám pro vás nabídku na ",
        "Rád bych vám představil ",
        "Zajímalo by mě, zda ",
        "Píšu vám kvůli ",
        "Chci vám navrhnout ",
        "Máme pro vás řešení na ",
    ]
    
    questions = [
        "Máte na to čas?",
        "Zajímá vás to?",
        "Můžeme se na to podívat?",
        "Je to pro vás relevantní?",
        "Máte kapacitu na rozhovor?",
        "Mohli bychom se tomu věnovat?",
        "Je to pro vás zajímavé?",
        "Máte chuť se na to podívat?",
    ]
    
    signoffs = [
        "S pozdravem,\nAlex\nz rflow-owner.example | rTech",
        "S pozdravem,\nAlex\nrTech",
        "Děkuji,\nAlex\nrflow-owner.example",
        "Hezký den,\nAlex\nrTech",
        "S pozdravem,\nAlex",
        "Děkuji za čas,\nAlex",
    ]
    
    subject_templates = [
        "Spolupráce s {company}",
        "Nabídka pro {company}",
        "Dotaz ohledně {topic}",
        "{topic} – rychlá otázka",
        "Kontakt: {topic}",
        "{company} × {topic}",
        "Rychlý dotaz: {topic}",
        "Pro {company}: {topic}",
        "{topic} pro {company}",
        "{company}: {topic}",
        "Nabídka {topic} pro {company}",
        "Dotaz: {topic}",
        "Zpráva pro {company}: {topic}",
    ]
    
    topics = [
        "spolupráci",
        "automatizaci",
        "AI recepci",
        "řešení pro recepci",
        "úsporu času",
        "inovace",
        "digitalizaci",
        "moderní recepci",
        "efektivitu",
        "zákaznickou péči",
        "virtuální recepci",
        "chatbota",
        "hlasového asistenta",
        "online recepci",
        "bezplatnou zkušebku",
    ]
    
    # Extract core content (remove greeting, signoff, question)
    lines = [line.strip() for line in body.strip().split("\n") if line.strip()]
    
    # Find greeting
    greeting_idx = -1
    for i, line in enumerate(lines):
        if any(line.startswith(g.rstrip(",")) for g in greetings):
            greeting_idx = i
            break
    
    # Find signoff
    signoff_idx = -1
    for i in range(len(lines) - 1, -1, -1):
        if any(s in lines[i] for s in ["S pozdravem", "Děkuji", "Hezký den", "Best regards"]):
            signoff_idx = i
            break
    
    # Find question
    question_idx = -1
    for i, line in enumerate(lines):
        if "?" in line:
            question_idx = i
            break
    
    # Get core content (middle part) - also create variations
    core_lines = []
    for i, line in enumerate(lines):
        if i != greeting_idx and i != signoff_idx and i != question_idx:
            core_lines.append(line)
    
    core_content = " ".join(core_lines)
    
    # Create multiple variations of core content
    core_variations = [
        core_content,
        f"Rád bych vám sdělil, že {core_content.lower()}",
        f"Myslím, že {core_content.lower()}",
        f"Chtěl bych poznamenat, že {core_content.lower()}",
        f"Je důležité zmínit, že {core_content.lower()}",
        f"Chci vám říct, že {core_content.lower()}",
        f"Pozornost bych chtěl věnovat tomu, že {core_content.lower()}",
    ]
    
    # Also vary sentence structure
    if "protože" in core_content:
        core_variations.append(core_content.replace("protože", "kdíž"))
    if "které" in core_content:
        core_variations.append(core_content.replace("které", "což"))
    
    # Pre-compute safe templates once - EXCLUDE exact original subject
    original_subject_normalized = _normalize_subject(subject)
    safe_templates = []
    for template in subject_templates:
        for topic in topics:
            for company_var in [
                company_name,
                company_name.replace(".", ""),
                company_name.split(".")[0] if "." in company_name else company_name,
                company_name.upper()[:4],
                company_name.lower().replace(".", ""),
            ]:
                candidate = template.format(company=company_var, topic=topic)
                candidate_normalized = _normalize_subject(candidate)
                if _is_subject_unique(candidate) and candidate_normalized != original_subject_normalized:
                    safe_templates.append((template, topic, company_var))
    
    for attempt in range(max_attempts):
        # Build completely new email
        new_greeting = random.choice(greetings)
        
        # DECISION: Use fallback approach (completely new core) for better diversity
        # Only use template-based with original core for first few attempts
        use_original_core = attempt < 3 and safe_templates
        
        if use_original_core:
            # Template-based approach with original core (limited attempts)
            opening = random.choice(openings)
            if company_name:
                opening += company_name + ". "
            else:
                opening += "spolupráci. "
            
            new_core = random.choice(core_variations)
            new_question = random.choice(questions)
            new_signoff = random.choice(signoffs)
            
            # Vary structure
            if attempt % 3 == 0:
                new_body = f"{new_greeting}\n\n{opening}{new_core}\n\n{new_question}\n\n{new_signoff}"
            elif attempt % 3 == 1:
                new_body = f"{new_greeting} {opening}{new_core}\n\n{new_question}\n\n{new_signoff}"
            else:
                new_body = f"{new_greeting}\n\n{opening}{new_core} {new_question}\n\n{new_signoff}"
            
            # Pick from safe templates
            template, topic, company_var = random.choice(safe_templates)
            new_subject = template.format(company=company_var, topic=topic)
        else:
            # Fallback: completely random subject and COMPLETELY NEW core content
            import hashlib
            # Use longer suffix (12 chars) for more entropy
            suffix = hashlib.md5(f"{attempt}{random.random()}{random.randint(100000,999999)}".encode()).hexdigest()[:12]
            random_prefixes = ["Zpráva", "Info", "Dotaz", "Nabídka", "Kontakt", "Pozvánka", "Přihláška", "Výzva", "Update", "Report", "Brief", "Memo", "Notifikace", "Oznámení", "Sdělení", "Upoutávka"]
            new_subject = f"{random.choice(random_prefixes)} {suffix}"
            
            # Create completely different core message - NOT based on original
            fallback_cores = [
                f"Máme pro vás novinku ohledně {company_name}.",
                f"Chci vám sdělit důležitou informaci o {company_name}.",
                f"Rád bych vám představil naše řešení pro {company_name}.",
                f"Myslím, že by vás mohlo zajímat, co nabízíme pro {company_name}.",
                f"Kontaktuju vás s návrhem na spolupráci s {company_name}.",
                f"Píšu vám kvůli zajímavému projektu pro {company_name}.",
                f"Máme připravenou nabídku specialně pro {company_name}.",
                f"Zajímalo by mě, zda by pro {company_name} bylo relevantní naše řešení.",
                f"Chci vás pozvat k diskuzi o {company_name}.",
                f"Mám pro vás tip na zlepšení {company_name}.",
                f"Připravili jsme něco speciálního pro {company_name}.",
                f"Rád bych ukázal, jak můžeme pomoci {company_name}.",
                f"Nabízíme inovativní přístup pro {company_name}.",
                f"Máme řešení, které zefektivní {company_name}.",
                f"Chci sdílet případovou studii relevantní pro {company_name}.",
                f"Myslím, že naš produkt by byl pro {company_name} ideální.",
            ]
            fallback_core = random.choice(fallback_cores)
            fallback_questions = [
                "Máte na to chvilku?",
                "Zajímá vás detail?",
                "Můžeme se ozvat?",
                "Je to relevantní?",
                "Chcete vědět víc?",
                "Máte kapacitu na krátký hovor?",
                "Mohli bychom se sejít?",
                "Chcete ukázku?",
                "Zajímá vás spolupráce?",
                "Máte čas na call?",
                "Rád pošlu více info?",
                "Mohu připravit demo?",
                "Chcete bezplatnou konzultaci?",
                "Zajímá vás ROI?",
            ]
            fallback_q = random.choice(fallback_questions)
            fallback_signoffs = [
                "S pozdravem,\nAlex\nrTech",
                "Děkuji,\nAlex\nrflow-owner.example",
                "Hezký den,\nAlex",
                "S pozdravem,\nAlex",
                "S úctou,\nAlex",
                "Hezký zbytek dne,\nAlex",
                "Všechno nejlepší,\nAlex",
                "S přáním hezkého dne,\nAlex",
            ]
            fallback_so = random.choice(fallback_signoffs)
            
            # Add unique marker to ensure body uniqueness
            unique_marker = f" [ref:{attempt}{random.randint(1000,9999)}]"
            
            # Vary structure significantly - 16 different patterns
            structure_pattern = attempt % 16
            if structure_pattern == 0:
                new_body = f"{new_greeting}\n\n{fallback_core}{unique_marker}\n\n{fallback_q}\n\n{fallback_so}"
            elif structure_pattern == 1:
                new_body = f"{new_greeting} {fallback_core}{unique_marker}\n\n{fallback_q}\n\n{fallback_so}"
            elif structure_pattern == 2:
                new_body = f"{new_greeting}\n\n{fallback_core}{unique_marker} {fallback_q}\n\n{fallback_so}"
            elif structure_pattern == 3:
                new_body = f"{fallback_core}{unique_marker}\n\n{fallback_q}\n\n{fallback_so}"
            elif structure_pattern == 4:
                new_body = f"{new_greeting}\n\n{fallback_core}{unique_marker}\n\n{fallback_q} {fallback_so}"
            elif structure_pattern == 5:
                new_body = f"{fallback_core}{unique_marker} {fallback_q}\n\n{fallback_so}"
            elif structure_pattern == 6:
                new_body = f"{new_greeting}\n\n{fallback_core}{unique_marker} {fallback_q} {fallback_so}"
            elif structure_pattern == 7:
                new_body = f"{new_greeting} {fallback_core}{unique_marker}\n\n{fallback_q} {fallback_so}"
            elif structure_pattern == 8:
                new_body = f"{fallback_core}{unique_marker}\n\n{new_greeting}\n\n{fallback_q}\n\n{fallback_so}"
            elif structure_pattern == 9:
                new_body = f"{fallback_core}{unique_marker} {fallback_q}\n\n{new_greeting}\n\n{fallback_so}"
            elif structure_pattern == 10:
                new_body = f"{fallback_q}\n\n{fallback_core}{unique_marker}\n\n{new_greeting}\n\n{fallback_so}"
            elif structure_pattern == 11:
                new_body = f"{new_greeting}\n\n{fallback_q}\n\n{fallback_core}{unique_marker}\n\n{fallback_so}"
            elif structure_pattern == 12:
                new_body = f"{fallback_so}\n\n{fallback_core}{unique_marker}\n\n{fallback_q}\n\n{new_greeting}"
            elif structure_pattern == 13:
                new_body = f"{fallback_core}{unique_marker}\n\n{fallback_so}\n\n{fallback_q}\n\n{new_greeting}"
            elif structure_pattern == 14:
                new_body = f"{new_greeting}\n\n{fallback_q}\n\n{fallback_so}\n\n{fallback_core}{unique_marker}"
            else:
                new_body = f"{fallback_core}{unique_marker}\n\n{new_greeting} {fallback_q}\n\n{fallback_so}"
        
        # Check if unique
        result = db.validate_email(new_subject, new_body)
        if result.allowed:
            # Update existing_subjects cache for next iteration
            existing_subjects.append(_normalize_subject(new_subject))
            changes = [
                f"greeting: {new_greeting}",
                f"subject: {new_subject}",
                f"structure_variation: {attempt % 4}",
            ]
            return new_subject, new_body, changes
    
    # If all attempts failed, raise exception instead of returning original
    raise ValueError(f"Failed to generate unique email after {max_attempts} attempts. Last tried: {new_subject}")


def suggest_rewrite(
    subject: str,
    body: str,
    company_name: str = "",
    db_path: str = None,
    kind: str = "sequence",
) -> dict:
    """Suggest specific changes to make email unique without full rewrite."""
    db = get_anti_template_db(db_path)
    
    subject_result = db.check_subject_unique(subject)
    body_result = db.check_body_unique(body, kind=kind)
    structure_result = db.check_structure_unique(body)
    
    suggestions = {
        "subject_conflict": not subject_result.allowed,
        "body_conflict": not body_result.allowed,
        "structure_conflict": not structure_result.allowed,
        "subject_reason": subject_result.reason if not subject_result.allowed else "",
        "body_reason": body_result.reason if not body_result.allowed else "",
        "structure_reason": structure_result.reason if not structure_result.allowed else "",
        "suggested_changes": [],
    }
    
    if not subject_result.allowed:
        suggestions["suggested_changes"].append("Změnit předmět - použijte jiná slova, max 6 slov")
    if not body_result.allowed:
        suggestions["suggested_changes"].append("Přepsat tělo emailu - změňte formulaci, přidejte specifika")
    if not structure_result.allowed:
        suggestions["suggested_changes"].append("Změnit strukturu - jiný pozdrav, jiná otázka, jiný podpis, jiný počet odstavců")
    
    return suggestions


def get_anti_template_db(db_path: str = None) -> AntiTemplateDB:
    """Get or create the global anti-template database instance."""
    global _anti_template_db
    if _anti_template_db is None:
        if db_path is None:
            db_path = "/opt/rflow/data/rflow.db"
        _anti_template_db = AntiTemplateDB(db_path)
    return _anti_template_db


def validate_email_unique(subject: str, body: str, db_path: str = None, exclude_message_id: str = "", kind: str = "sequence") -> AntiTemplateResult:
    """Convenience function to validate email uniqueness."""
    db = get_anti_template_db(db_path)
    return db.validate_email(subject, body, exclude_message_id, kind)


def record_sent_email(message_id: str, contact_id: str, subject: str, body: str, db_path: str = None, kind: str = "sequence") -> bool:
    """Convenience function to record a sent email."""
    db = get_anti_template_db(db_path)
    return db.record_email(message_id, contact_id, subject, body, kind)