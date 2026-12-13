"""Decision-Maker Selector — Identifies and verifies decision-makers for prospects.

Infers role from title/LinkedIn/website; assigns verification tiers
(verified/inferred/unverified/rejected) with evidence citations required for 'verified'.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Optional

from rflow.config import rFlowConfig
from rflow.models.prospect import Prospect
from rflow.state import StateManager

logger = logging.getLogger("rflow.decision_maker_selector")


def _get_attr(obj: Any, key: str, default: Any = None) -> Any:
    """Get attribute from dict or model object."""
    if hasattr(obj, key):
        return getattr(obj, key, default)
    if isinstance(obj, dict):
        return obj.get(key, default)
    return default


@dataclass(frozen=True)
class VerificationEvidence:
    """Evidence supporting a decision-maker verification."""
    source_type: str  # website, linkedin, ares, serp, operator, email_signature, referral, other
    source_url: str
    excerpt: str
    confidence: float  # 0.0-1.0


@dataclass(frozen=True)
class DecisionMakerResult:
    """Result of decision-maker selection for a company."""
    company_id: str
    contacts_processed: int
    primary_dm_id: Optional[str]
    primary_dm_role: Optional[str]
    primary_dm_verification_state: Optional[str]
    primary_dm_confidence: float
    all_contacts: list[dict]  # Summary of all contacts with DM flags
    environment: str


class DecisionMakerSelector:
    """Selects and verifies decision-makers from company contacts."""

    # Role keywords mapped to standardized roles
    ROLE_KEYWORDS = {
        "owner": ["owner", "owner-founder", "co-owner", "spolumajitel", "majetek"],
        "founder": ["founder", "co-founder", "zakladatel", "spoluzakladatel"],
        "director": ["director", "managing director", "executive director", "reditel", "statutarni reditel"],
        "manager": ["manager", "general manager", "operations manager", "office manager", "practice manager", "clinic manager", "vedouci", "spravce"],
        "staff": ["staff", "employee", "associate", "zamestnanec", "asistent"],
        "legal_representative": ["legal representative", "statutory representative", "prokurist", "zastupce", "statutarni organ"],
        "generic_mailbox": ["info@", "office@", "contact@", "hello@", "support@", "reception@", "frontdesk@"],
    }

    # Title patterns for role inference (Czech and English)
    TITLE_ROLE_PATTERNS = [
        (r"\b(?:owner|founder|co-?founder|zakladatel|spoluzakladatel|majetek|spolumajitel)\b", "founder"),
        (r"\b(?:managing\s+director|general\s+director|executive\s+director|statutarni\s+reditel|ceo|managing\s+partner)\b", "director"),
        (r"\b(?:director|reditel|predseda\s+predstavenstva)\b", "director"),
        (r"\b(?:general\s+manager|operations\s+manager|office\s+manager|practice\s+manager|clinic\s+manager|vedouci|spravce|manager)\b", "manager"),
        (r"\b(?:legal\s+representative|statutory\s+representative|prokurist|zastupce|statutarni\s+organ)\b", "legal_representative"),
        (r"\b(?:partner|partnerka)\b", "director"),
    ]

    # Verification method hierarchy (higher = more trusted)
    VERIFICATION_METHOD_PRIORITY = {
        "ares": 10,
        "website": 8,
        "linkedin": 7,
        "email_signature": 6,
        "serp": 5,
        "operator": 4,
        "referral": 3,
        "other": 1,
    }

    def __init__(self, state: StateManager, config: rFlowConfig):
        self.state = state
        self.config = config
        self.icp_config = config.icp

    async def select_for_company(self, company_id: str) -> DecisionMakerResult:
        """Select and verify decision-makers for a company."""
        company = await self.state.get_company(company_id)
        if not company:
            raise ValueError(f"Company {company_id} not found")

        contacts = await self.state.get_contacts_for_company(company_id=company_id)
        
        if not contacts:
            return DecisionMakerResult(
                company_id=company_id,
                contacts_processed=0,
                primary_dm_id=None,
                primary_dm_role=None,
                primary_dm_verification_state=None,
                primary_dm_confidence=0.0,
                all_contacts=[],
                environment=self.state.environment,
            )

        # Process each contact
        processed_contacts = []
        primary_dm = None
        primary_dm_score = -1

        for contact in contacts:
            result = await self._process_contact(contact, company)
            processed_contacts.append(result)
            
            # Track best decision-maker
            if result["is_decision_maker"]:
                score = self._calculate_dm_priority_score(result)
                if score > primary_dm_score:
                    primary_dm_score = score
                    primary_dm = result

        return DecisionMakerResult(
            company_id=company_id,
            contacts_processed=len(contacts),
            primary_dm_id=primary_dm["id"] if primary_dm else None,
            primary_dm_role=primary_dm.get("decision_maker_role") if primary_dm else None,
            primary_dm_verification_state=primary_dm.get("verification_state") if primary_dm else None,
            primary_dm_confidence=primary_dm.get("confidence", 0.0) if primary_dm else 0.0,
            all_contacts=processed_contacts,
            environment=self.state.environment,
        )

    async def _process_contact(self, contact: Any, company: dict) -> dict:
        """Process a single contact for decision-maker qualification."""
        contact_id = self._get_attr(contact, "id")
        full_name = self._get_attr(contact, "full_name", "")
        title = self._get_attr(contact, "title", "")
        email = self._get_attr(contact, "email", "")
        linkedin_url = self._get_attr(contact, "linkedin_url", "")
        verification_state = self._get_attr(contact, "verification_state", "unverified")
        confidence = self._get_attr(contact, "confidence", 0.0)
        evidence_json = self._get_attr(contact, "evidence_json", "[]")
        source_url = self._get_attr(contact, "source_url", "")

        # Check if email suggests generic mailbox FIRST
        is_generic = self._is_generic_mailbox(email)
        
        # Infer role from title (only if not generic mailbox)
        if is_generic:
            inferred_role = "generic_mailbox"
        else:
            inferred_role = self._infer_role_from_title(title)
        
        # Determine if decision-maker
        is_decision_maker = inferred_role in {"owner", "founder", "director", "manager", "legal_representative"} and not is_generic
        is_influencer = inferred_role in {"manager", "staff"} and not is_generic
        is_primary = inferred_role in {"owner", "founder", "director"} and not is_generic

        # Build evidence list
        evidence = self._build_evidence(contact, company, inferred_role, is_generic)
        
        # Calculate confidence based on evidence quality
        new_confidence = self._calculate_confidence(evidence, inferred_role, verification_state)
        
        # Determine verification state
        new_verification_state = self._determine_verification_state(evidence, verification_state, new_confidence)
        
        # For generic mailboxes, force rejected state
        if is_generic:
            new_verification_state = "rejected"
            new_confidence = 0.0

        # Prepare update data
        update_data = {
            "decision_maker_role": inferred_role,
            "is_decision_maker": 1 if is_decision_maker else 0,
            "is_influencer": 1 if is_influencer else 0,
            "is_primary": 1 if is_primary else 0,
            "confidence": new_confidence,
            "verification_state": new_verification_state,
            "evidence_json": json.dumps([e.__dict__ for e in evidence], ensure_ascii=False),
            "retrieved_at": datetime.now(UTC).isoformat(),
        }

        # Add verified_at if state is verified
        if new_verification_state == "verified":
            update_data["verified_at"] = datetime.now(UTC).isoformat()
            update_data["verified_by"] = "decision_maker_selector"

        # Persist updates
        await self._update_contact(contact_id, update_data)

        # Log verification state change if changed
        if verification_state != new_verification_state:
            await self._log_verification_change(
                contact_id, verification_state, new_verification_state,
                evidence, "decision_maker_selector"
            )

        return {
            "id": contact_id,
            "full_name": full_name,
            "title": title,
            "email": email,
            "linkedin_url": linkedin_url,
            "decision_maker_role": inferred_role,
            "is_decision_maker": is_decision_maker,
            "is_influencer": is_influencer,
            "is_primary": is_primary,
            "verification_state": new_verification_state,
            "confidence": new_confidence,
            "evidence": [e.__dict__ for e in evidence],
        }

    def _infer_role_from_title(self, title: str) -> str:
        """Infer standardized role from job title."""
        title_lower = (title or "").lower()
        
        # Check patterns in order of specificity
        for pattern, role in self.TITLE_ROLE_PATTERNS:
            if re.search(pattern, title_lower):
                return role
        
        # Check role keywords
        for role, keywords in self.ROLE_KEYWORDS.items():
            if any(kw in title_lower for kw in keywords):
                return role
        
        return "unknown"

    def _is_generic_mailbox(self, email: str) -> bool:
        """Check if email is a generic/shared mailbox."""
        email_lower = (email or "").lower()
        for pattern in self.ROLE_KEYWORDS["generic_mailbox"]:
            if email_lower.startswith(pattern):
                return True
        return False

    def _build_evidence(self, contact: Any, company: dict, inferred_role: str, is_generic: bool) -> list[VerificationEvidence]:
        """Build evidence list for the contact."""
        evidence = []
        
        # Title-based evidence
        title = self._get_attr(contact, "title", "")
        if title and inferred_role != "unknown":
            evidence.append(VerificationEvidence(
                source_type="website" if self._get_attr(contact, "source_url", "") else "other",
                source_url=self._get_attr(contact, "source_url", ""),
                excerpt=f"Title: {title}",
                confidence=0.7,
            ))
        
        # LinkedIn evidence
        linkedin_url = self._get_attr(contact, "linkedin_url", "")
        if linkedin_url:
            evidence.append(VerificationEvidence(
                source_type="linkedin",
                source_url=linkedin_url,
                excerpt=f"LinkedIn profile found",
                confidence=0.8,
            ))
        
        # Email evidence
        email = self._get_attr(contact, "email", "")
        if email and not is_generic:
            evidence.append(VerificationEvidence(
                source_type="website",
                source_url="",
                excerpt=f"Direct email: {email}",
                confidence=0.6,
            ))
        
        # Existing evidence from contact
        existing_evidence = self._get_attr(contact, "evidence_json", "[]")
        try:
            if isinstance(existing_evidence, str):
                existing = json.loads(existing_evidence)
            else:
                existing = existing_evidence
            for e in existing:
                if isinstance(e, dict) and e.get("source_type"):
                    evidence.append(VerificationEvidence(
                        source_type=e.get("source_type", "other"),
                        source_url=e.get("source_url", ""),
                        excerpt=e.get("excerpt", "")[:200],
                        confidence=e.get("confidence", 0.5),
                    ))
        except (json.JSONDecodeError, TypeError):
            pass
        
        return evidence

    def _calculate_confidence(self, evidence: list[VerificationEvidence], inferred_role: str, current_state: str) -> float:
        """Calculate confidence score based on evidence quality."""
        if not evidence:
            return 0.1 if inferred_role != "unknown" else 0.0
        
        # Weight by verification method priority
        total_weight = 0
        weighted_sum = 0
        
        for e in evidence:
            priority = self.VERIFICATION_METHOD_PRIORITY.get(e.source_type, 1)
            total_weight += priority
            weighted_sum += priority * e.confidence
        
        if total_weight == 0:
            return 0.1
        
        base_confidence = weighted_sum / total_weight
        
        # Boost for certain roles
        role_boost = {
            "owner": 0.1,
            "founder": 0.1,
            "director": 0.05,
            "legal_representative": 0.15,
        }.get(inferred_role, 0)
        
        # Boost if already verified
        if current_state == "verified":
            base_confidence = max(base_confidence, 0.8)
        
        return min(1.0, base_confidence + role_boost)

    def _determine_verification_state(self, evidence: list[VerificationEvidence], current_state: str, confidence: float) -> str:
        """Determine verification state based on evidence and confidence."""
        # If already verified by operator, keep it
        if current_state == "verified":
            return "verified"
        
        # Count high-priority evidence sources
        high_priority_count = sum(1 for e in evidence if self.VERIFICATION_METHOD_PRIORITY.get(e.source_type, 0) >= 7)
        medium_priority_count = sum(1 for e in evidence if 4 <= self.VERIFICATION_METHOD_PRIORITY.get(e.source_type, 0) < 7)
        
        # Verified: high confidence + multiple high-priority sources
        if confidence >= 0.8 and high_priority_count >= 2:
            return "verified"
        
        # Inferred: some evidence or medium confidence
        if confidence >= 0.5 and (high_priority_count >= 1 or medium_priority_count >= 2):
            return "inferred"
        
        # Rejected: generic mailbox or explicitly rejected
        if confidence < 0.2:
            return "rejected"
        
        return "unverified"

    def _calculate_dm_priority_score(self, contact: dict) -> float:
        """Calculate priority score for selecting primary decision-maker."""
        role_scores = {
            "owner": 100,
            "founder": 95,
            "director": 85,
            "legal_representative": 80,
            "manager": 60,
            "staff": 20,
            "unknown": 0,
        }
        
        base_score = role_scores.get(contact.get("decision_maker_role", "unknown"), 0)
        confidence = contact.get("confidence", 0.0)
        verification_bonus = {
            "verified": 20,
            "inferred": 10,
            "unverified": 0,
            "rejected": -50,
        }.get(contact.get("verification_state", "unverified"), 0)
        
        is_primary_bonus = 15 if contact.get("is_primary") else 0
        
        return base_score + (confidence * 30) + verification_bonus + is_primary_bonus

    async def _update_contact(self, contact_id: str, data: dict) -> None:
        """Update contact with decision-maker fields using raw SQL."""
        db_path = self.state.db_path
        now = datetime.now(UTC).isoformat()
        
        # Build SET clause dynamically
        set_clauses = []
        values = []
        
        allowed_fields = {
            "decision_maker_role", "is_decision_maker", "is_influencer", "is_primary",
            "confidence", "verification_state", "evidence_json", "retrieved_at",
            "verified_at", "verified_by", "last_verified_at"
        }
        
        for key, value in data.items():
            if key in allowed_fields:
                set_clauses.append(f"{key} = ?")
                values.append(value)
        
        if not set_clauses:
            return
        
        set_clauses.append("updated_at = ?")
        values.append(now)
        values.append(contact_id)
        
        sql = f"UPDATE contacts SET {', '.join(set_clauses)} WHERE id = ?"
        
        if db_path.startswith("pg:"):
            from rflow.postgres_backend import PostgresBackend
            backend = PostgresBackend()
            conn = backend.connect_sync(db_path[3:], timeout=30.0)
            is_pg = True
        else:
            import sqlite3
            from rflow.database_config import validate_sqlite_path
            conn = sqlite3.connect(validate_sqlite_path(db_path), timeout=30.0)
            is_pg = False
        
        try:
            if is_pg:
                cur = conn.cursor()
                cur.execute(sql.replace("?", "%s"), values)
                conn.commit()
                cur.close()
            else:
                conn.execute(sql, values)
                conn.commit()
        finally:
            conn.close()

    async def _log_verification_change(
        self,
        contact_id: str,
        previous_state: str,
        new_state: str,
        evidence: list[VerificationEvidence],
        operator_id: str,
    ) -> None:
        """Log verification state change to decision_maker_verification_log."""
        db_path = self.state.db_path
        log_id = f"dmvlog_{datetime.now(UTC).strftime('%Y%m%d%H%M%S')}_{contact_id[:8]}"
        now = datetime.now(UTC).isoformat()
        
        # Combine evidence excerpts
        source_excerpt = "; ".join(e.excerpt for e in evidence[:3])
        source_url = evidence[0].source_url if evidence else ""
        verification_method = evidence[0].source_type if evidence else "other"
        avg_confidence = sum(e.confidence for e in evidence) / len(evidence) if evidence else 0.5
        
        if db_path.startswith("pg:"):
            from rflow.postgres_backend import PostgresBackend
            backend = PostgresBackend()
            conn = backend.connect_sync(db_path[3:], timeout=30.0)
            is_pg = True
        else:
            import sqlite3
            from rflow.database_config import validate_sqlite_path
            conn = sqlite3.connect(validate_sqlite_path(db_path), timeout=30.0)
            is_pg = False
        
        try:
            if is_pg:
                cur = conn.cursor()
                cur.execute("""
                    INSERT INTO rflow.decision_maker_verification_log
                        (id, contact_id, verification_method, source_url, source_excerpt,
                         previous_state, new_state, confidence, operator_id, created_at, environment)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """, (log_id, contact_id, verification_method, source_url, source_excerpt,
                      previous_state, new_state, avg_confidence, operator_id, now, self.state.environment))
                conn.commit()
                cur.close()
            else:
                conn.execute("""
                    INSERT INTO decision_maker_verification_log
                        (id, contact_id, verification_method, source_url, source_excerpt,
                         previous_state, new_state, confidence, operator_id, created_at, environment)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (log_id, contact_id, verification_method, source_url, source_excerpt,
                      previous_state, new_state, avg_confidence, operator_id, now, self.state.environment))
                conn.commit()
        finally:
            conn.close()

    def _get_attr(self, obj: Any, key: str, default: Any = None) -> Any:
        """Get attribute from dict or model object."""
        if hasattr(obj, key):
            return getattr(obj, key, default)
        if isinstance(obj, dict):
            return obj.get(key, default)
        return default

    # ── ARES Cross-Reference Integration ──

    async def enrich_from_ares(self, company_id: str) -> int:
        """Enrich contacts from ARES statutory representatives."""
        # Get ARES enrichment for company
        ares_enrichments = await self.state.get_ares_enrichments(company_id)
        if not ares_enrichments:
            return 0
        
        ares = ares_enrichments[0]  # Latest
        reps = ares.get("statutory_representatives_json", "[]")
        try:
            representatives = json.loads(reps) if isinstance(reps, str) else reps
        except (json.JSONDecodeError, TypeError):
            representatives = []
        
        if not representatives:
            return 0
        
        enriched_count = 0
        existing_contacts = await self.state.get_contacts_for_company(company_id=company_id)
        existing_names = {self._get_attr(c, "full_name", "").lower() for c in existing_contacts}
        
        for rep in representatives:
            name = rep.get("name", "").strip()
            if not name or name.lower() in existing_names:
                continue
            
            # Split name
            parts = name.split()
            if len(parts) < 2:
                continue
            
            first_name = parts[0]
            last_name = " ".join(parts[1:])
            
            # Determine role from ARES function
            function = rep.get("function", "").lower()
            # Normalize Czech diacritics for matching
            function_norm = function.replace("á", "a").replace("é", "e").replace("í", "i").replace("ó", "o").replace("ú", "u").replace("ř", "r").replace("š", "s").replace("č", "c").replace("ž", "z").replace("ď", "d").replace("ť", "t").replace("ň", "n")
            if "statutarni" in function_norm or "predseda" in function_norm:
                role = "legal_representative"
            elif "reditel" in function_norm:
                role = "director"
            else:
                role = "director"  # Default for statutory reps
            
            # Create contact using Prospect model
            from rflow.models.prospect import Prospect
            contact = Prospect(
                company_id=company_id,
                full_name=name,
                first_name=first_name,
                last_name=last_name,
                title=function,
                source_url=ares.get("source_url", ""),
                source="ares",
            )
            
            try:
                prospect_id = await self.state.add_prospect(contact)
                
                # Get the contact_id from the created prospect
                new_prospect = await self.state.get_prospect(prospect_id)
                contact_id = self._get_attr(new_prospect, "contact_id")
                
                if contact_id:
                    # Update contact with decision-maker fields
                    await self._update_contact(contact_id, {
                        "decision_maker_role": role,
                        "is_decision_maker": 1,
                        "is_influencer": 0,
                        "is_primary": 1 if role in {"legal_representative", "director"} else 0,
                        "verification_state": "verified",
                        "confidence": 0.9,
                        "verification_method": "ares",
                        "source_url": ares.get("source_url", ""),
                        "evidence_json": json.dumps([{
                            "source_type": "ares",
                            "source_url": ares.get("source_url", ""),
                            "excerpt": f"ARES statutory representative: {name} ({function})",
                            "confidence": 0.9,
                        }], ensure_ascii=False),
                        "retrieved_at": datetime.now(UTC).isoformat(),
                        "verified_at": datetime.now(UTC).isoformat(),
                        "verified_by": "ares_enrichment",
                    })
                
                enriched_count += 1
            except Exception as e:
                logger.warning(f"Failed to add ARES contact {name}: {e}")
        
        return enriched_count

    async def select_batch(self, company_ids: list[str]) -> list[DecisionMakerResult]:
        """Select decision-makers for multiple companies."""
        results = []
        for cid in company_ids:
            try:
                # First enrich from ARES if Czech company
                company = await self.state.get_company(cid)
                location = self._get_attr(company, "location", "")
                if company and location.lower().find("czech") >= 0:
                    await self.enrich_from_ares(cid)
                
                result = await self.select_for_company(cid)
                results.append(result)
            except Exception as e:
                logger.error(f"Failed to select DM for company {cid}: {e}")
        return results