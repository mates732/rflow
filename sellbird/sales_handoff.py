"""Deterministic routing and context summaries for sales handoffs."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from sellbird.logsafety import redact

SALES_NEGOTIATION_RULES = """\
BUSINESS CONVERSATION RULES (mandatory):
- Represent only the organization and services present in the configured persona and approved facts.
- Be professional, calm, concise, confident, and helpful. Never pressure, argue, invent urgency,
  or repeat an offer the customer declined.
- For one ordinary objection, acknowledge the specific concern, ask at most one useful question,
  and explain only a directly supported benefit. For repeated or complex objections, stop
  persuading and leave the conversation for a person.
- There is no universal price. Never quote, estimate, promise a discount, invent a package,
  approve specific commercial terms, or promise an unverified feature or integration.
- You may explain approved general collaboration models, but never invent their conditions,
  payment frequency, credit amount, rate, validity, refund, top-up, or billing rules.
- Requests for a quote, discount, demo, human contact, SIM setup or supply, custom features,
  special terms, or unverified technical compatibility require a human decision.
- Do not claim a colleague has contacted the customer. A handoff is a request for human follow-up,
  not proof that follow-up has happened.
- Use the full available conversation history. Do not repeat answered questions or forget
  requirements, objections, or explicit refusals already stated.
"""

_PATTERNS = {
    "complaint": re.compile(
        r"\b(?:complain\w*|complaint\w*|plainte\w*|stiznost\w*|reklamac\w*|"
        r"unacceptable|unhappy with (?:your|the) (?:service|response|handling)|"
        r"not satisfied with (?:your|the) (?:service|response|handling))\b"
    ),
    "attachment_reference": re.compile(
        r"\b(?:attach\w*|enclos\w*|priloh\w*|prilozen\w*|"
        r"piece jointe|fichier joint)\b"
    ),
    "price": re.compile(
        r"\b(?:how much|what(?:'s| is) (?:the )?price|price quote|quote|quotation|pricing|"
        r"cost(?:s)?|rate|prix|tarif|devis|combien|cout|price list|packages?|balicek|balicky|"
        r"(?:what|which|your|available)\s+plans?|individual offer|individual proposal|"
        r"cen\w*|kolik\b.{0,50}\b(?:stoji|stalo|stat|vyjde|vyslo|vyjit)|"
        r"co\b.{0,50}\b(?:stoji|stalo|stat|vyjde|vyslo|vyjit)|"
        r"kolik\b.{0,40}\bmesic\w*|nabid\w*|individualni nabid\w*|"
        r"nacen\w*|kalkulac\w*|naklad\w*|rozpocet\w*|price match|"
        r"hodinov\w*\s+sazb\w*|sazb\w*.{0,20}hodin\w*|"
        r"kolik\b.{0,50}\b(?:kredit\w*|predplacen\w* kredit\w*)|"
        r"minim\w*.{0,30}kredit\w*|kredit\w*.{0,30}minim\w*|"
        r"vyse.{0,20}kredit\w*|castk\w*.{0,25}kredit\w*|"
        r"kolik\b.{0,35}minim\w*)\b"
    ),
    "discount": re.compile(
        r"\b(?:discount|cheaper|lower price|price reduction|slev\w*|"
        r"levnejs\w*|zlevn\w*|drah\w*|cenove podminky|commercial terms|"
        r"lepsi podmink\w*|konkurenc\w*.{0,40}\blevnejs\w*|"
        r"s cenou.{0,30}udelat|domluvit.{0,30}podmink\w*)\b"
    ),
    "demo": re.compile(
        r"\b(?:demo|demonstrac\w*|ukaz\w*|predvest|vyzkous\w*|trial|testovaci cislo|"
        r"demonstration|presentation|product presentation|try (?:it|the service))\b"
    ),
    "meeting": re.compile(
        r"\b(?:(?:schedule|book|arrange|set up|organize|organise|propose|"
        r"domluv\w*|sjedn\w*|naplan\w*|dohodn\w*|setkat|meet|planifier|"
        r"organiser|proposer|agendar|concertar).{0,45}\b"
        r"(?:meeting|call|appointment|chat|schuzk\w*|reunion|rendez[- ]vous)\b|"
        r"(?:could we|can we|would you like to|i'd like to|we'd like to|"
        r"let's|lets).{0,45}\b(?:meet|talk|have a call)\b|"
        r"meet with you|let's meet|lets meet)\b"
    ),
    "positive_interest": re.compile(
        r"\b(?:i(?:'m| am)|we(?:'re| are))\s+interested\b|"
        r"\binterested in learning more\b|"
        r"\b(?:want|would like|would love) to (?:learn|know|hear) more\b|"
        r"\b(?:sounds? good|looks interesting|tell me more|"
        r"send (?:me )?(?:more )?(?:information|details))\b|"
        r"\b(?:mam|mame)\s+zajem\b|"
        r"\bzajima me\b|"
        r"\b(?:je suis interesse|ca m'interesse|j'aimerais en savoir plus)\b"
    ),
    "human": re.compile(
        r"\b(?:human|real person|speak (?:to|with) (?:a )?(?:person|human|colleague|"
        r"representative|someone|somebody)|talk (?:to|with) (?:a )?(?:person|human|"
        r"colleague|representative|someone|somebody)|representative|"
        r"colleague|agent|call me|contact me|zavolejte mi|clovek|cloveka|clovekem|"
        r"koleg\w*|operator|mluvit s|spojit s|"
        r"mluvit.{0,35}(?:tym|vaseho)|ozvat.{0,30}koleg\w*|"
        r"domluvit.{0,30}osobne|potrebuji.{0,25}osobne|"
        r"nekoho.{0,25}(?:tym|vaseho))\b"
    ),
    "special_terms": re.compile(
        r"\b(?:priority|priorit(?:y|ni)|special terms|special conditions|"
        r"individual deal|individual terms|individual solution|custom terms|"
        r"custom solution|exception|na miru|nestandardni podminky|"
        r"individualni dohoda|reseni na miru|"
        r"prizpusob\w*.{0,25}na miru|upravit.{0,25}na miru|"
        r"mesicn\w*.{0,25}(?:platb\w*|placen\w*|faktur\w*|uctovan\w*)|"
        r"(?:platit|platba|fakturovat|uctovat).{0,35}(?:kazdy\s+)?mesic|"
        r"(?:pay|payment|bill|billing).{0,20}(?:monthly|every month)|"
        r"(?:monthly|every month).{0,20}(?:pay|payment|bill)|"
        r"(?:unused|unspent|remaining|leftover).{0,30}credit|"
        r"(?:don't use|dont use|do not use|not use).{0,30}credit|"
        r"(?:credit|kredit\w*).{0,35}(?:refund\w*|vrat\w*|platn\w*|nevycerp\w*|"
        r"nevyuzij\w*|nevycerpan\w*|expir\w*|platnost|propad\w*|"
        r"dobit\w*|dobij\w*|navys\w*|zvys\w*)|"
        r"(?:refund\w*|vrat\w*|platn\w*|nevycerp\w*|nevyuzij\w*|expir\w*|"
        r"platnost|propad\w*|dobit\w*|dobij\w*|navys\w*|zvys\w*)"
        r".{0,35}(?:credit|kredit\w*))\b"
    ),
    "ongoing_collaboration": re.compile(
        r"\b(?:ongoing collaboration|recurring collaboration|"
        r"prubezn\w*\s+spoluprac\w*|prubezn\w*\s+model)\b"
    ),
    "prepaid_credit": re.compile(
        r"\b(?:prepaid credit|credit model|predplacen\w*\s+kredit\w*|"
        r"predplatit\w*\s+kredit\w*|kredit\w*\s+predem)\b"
    ),
    "planned_feature_question": re.compile(
        r"\b(?:jak\w*|co|kter\w*).{0,45}\b"
        r"(?:planuj\w*|planovan\w*|roadmap\w*|budouc\w*)\b|"
        r"\broadmap\w*.{0,35}\b(?:funkc\w*|integrac\w*)"
    ),
    "credit_conditions": re.compile(
        r"\b(?:"
        r"(?:credit|kredit\w*).{0,45}(?:minimum|amount|sazb\w*|hourly|"
        r"hodin\w*|validity|platn\w*|refund\w*|vrat\w*|nevycerp\w*|"
        r"nevyuzij\w*|expir\w*|propad\w*|top.?up|dobit\w*|dobij\w*|"
        r"navys\w*|zvys\w*|billing|faktur\w*|payment|platb\w*|mesic\w*)"
        r"|"
        r"(?:minimum|amount|sazb\w*|hourly|hodin\w*|validity|platn\w*|"
        r"refund\w*|vrat\w*|nevycerp\w*|nevyuzij\w*|expir\w*|propad\w*|"
        r"top.?up|dobit\w*|dobij\w*|navys\w*|zvys\w*|billing|faktur\w*|"
        r"payment|platb\w*|mesic\w*).{0,45}(?:credit|kredit\w*)"
        r")\b"
    ),
    "credit_reference_terms": re.compile(
        r"\b(?:nevycerp\w*|nevyuzij\w*|zbyl\w*|platn\w*|expir\w*|"
        r"propad\w*|plat\w*|vrat\w*|refund\w*|dobit\w*|dobij\w*|navys\w*|"
        r"zvys\w*|unused|unspent|remaining|leftover|validity|expire\w*|"
        r"top.?up|refund\w*)\b"
    ),
    "credit_amount_reference": re.compile(
        r"\b(?:minimum|amount|kolik|castk\w*|vyse|sazb\w*|hourly|hodin\w*)\b"
    ),
    "sim": re.compile(
        r"\b(?:sim|sim card|sim kartu|sim karty|simku|simka|"
        r"(?:soucasn\w*|stavajic\w*).{0,35}(?:telefon\w*|cislo)|"
        r"(?:telefon\w*|cislo).{0,35}(?:soucasn\w*|stavajic\w*)|"
        r"presmerov\w*|premerov\w*)\b"
    ),
    "sim_connection": re.compile(
        r"\b(?:connect|connection|setup|integrat|link(?:ed|ing)?|propojen|propojit|"
        r"napojit|pripojit|spojit|"
        r"(?:soucasn\w*|stavajic\w*).{0,35}(?:telefon\w*|cislo)|"
        r"(?:telefon\w*|cislo).{0,35}(?:soucasn\w*|stavajic\w*)|"
        r"presmerov\w*|premerov\w*)\b"
    ),
    "sim_purchase": re.compile(
        r"\b(?:buy|purchase|order|supply|provide|give|deliver|ship|dokoupit|koupit|"
        r"kupovat|dodat|objednat|dostanu|poridit)\b"
    ),
    "feature": re.compile(
        r"\b(?:(?:additional|extra|custom|new|add) (?:a )?(?:feature|function|functionality)|"
        r"dalsi funkc\w*|pridat.{0,25}dalsi funkc\w*|funkc\w*.{0,20}navic|"
        r"vlastni funkce|doplnkova funkce|"
        r"customization|rozsireni na miru)\b"
    ),
    "technical": re.compile(
        r"\b(?:compatib\w*|kompatibil\w*|integrat\w*|integrace|api|technical confirmation|"
        r"technicke potvrzeni|technicky overit|works with|work with|"
        r"propojen(?:i|im)|napojeni)\b"
    ),
    "refusal": re.compile(
        r"\b(?:not interested|no thanks|we are all set|we don't need|do not need|"
        r"don't want|not for us|no longer interested|nemam zajem|nemame zajem|"
        r"nechci|nechceme|nepotrebuji|nepotrebujeme|dekuji nechci|dekuji, nechci|"
        r"uz nemam zajem|uz nemame zajem)\b"
    ),
    "objection": re.compile(
        r"\b(?:useless|not useful|not worth|doesn't seem good|does not seem good|"
        r"doesn't make sense|does not make sense|why should i pay|why pay|competitor|competition|"
        r"too complicated|don't trust|do not trust|won't work|will not work|"
        r"don't need|do not need|not interested|k nicemu|nedava smysl|neprijde dobre|"
        r"proc\b.{0,35}\b(?:platit|platil|platila|platili)|"
        r"konkurenc|zbytecne slozit|neverim|nepotrebuji|nepotrebujeme)\b"
    ),
    "urgent": re.compile(
        r"\b(?:urgent|urgently|asap|today|deadline|co nejdrive|ihned|dnes|"
        r"nejpozdeji do)\b"
    ),
    "virtual_reception": re.compile(
        r"\b(?:virtual reception|virtual receptionist|phone receptionist|"
        r"virtualni(?:\s+\w+){0,2}\s+recepc\w*|telefonick\w*\s+recepc\w*|"
        r"telefonni recepc\w*)\b"
    ),
    "current_number": re.compile(
        r"\b(?:soucasn\w*|stavajic\w*).{0,35}(?:telefon\w*|cislo)|"
        r"(?:telefon\w*|cislo).{0,35}(?:soucasn\w*|stavajic\w*)\b"
    ),
}

_REASONS = {
    "customer_complaint": (
        "Stížnost nebo nespokojenost vyžadující lidské posouzení",
        "Prověřit stížnost a rozhodnout o odpovědi; neobhajovat se ani neodpovídat automaticky.",
        "human",
        "unknown",
    ),
    "attachment_review": (
        "Příloha nebo odkaz na přílohu vyžaduje kontrolu člověkem",
        "Zkontrolovat přijatou přílohu, případně požádat o její opětovné zaslání.",
        "human",
        "unknown",
    ),
    "individual_pricing": (
        "Individuální cena nebo cenová nabídka",
        "Projít požadovaný rozsah a připravit nabídku; cenu ani balíček neslibovat.",
        "price",
        "pricing",
    ),
    "discount_or_terms": (
        "Sleva nebo změna obchodních podmínek",
        "Předat požadavek člověku ke schválení; žádnou slevu ani podmínky nepotvrzovat.",
        "pricing",
        "pricing",
    ),
    "demo_requested": (
        "Požadavek na demo nebo praktickou ukázku",
        "Domluvit s klientem vhodnou formu ukázky; nepotvrzovat termín ani dostupnost.",
        "demo",
        "general_information",
    ),
    "meeting_requested": (
        "Požadavek na schůzku nebo hovor",
        "Domluvit s klientem další kontakt; nepotvrzovat termín ani dostupnost.",
        "human",
        "general_information",
    ),
    "positive_interest": (
        "Pozitivní zájem o další informace",
        "Navázat na projevený zájem a domluvit další postup bez nepodložených slibů.",
        "human",
        "general_information",
    ),
    "human_requested": (
        "Klient výslovně žádá člověka",
        "Převzít konverzaci a domluvit další kontakt; netvrdit, že už ke kontaktu došlo.",
        "human",
        "general_information",
    ),
    "special_terms": (
        "Prioritní, nestandardní nebo individuální podmínky",
        "Posoudit obchodní požadavek a schválit případné podmínky.",
        "special",
        "pricing",
    ),
    "sim_requirement": (
        "Propojení nebo dodání SIM karty",
        "Ověřit technické možnosti a případné dodání SIM; nic nepotvrzovat před ověřením.",
        "technical",
        "technical_issue",
    ),
    "custom_feature": (
        "Dodatečná nebo vlastní funkce",
        "Ověřit, zda lze požadovanou funkci dodat a za jakých podmínek.",
        "technical",
        "technical_issue",
    ),
    "unverified_technical": (
        "Neověřená kompatibilita nebo technická integrace",
        "Ověřit konkrétní technické zadání před jakýmkoli příslibem.",
        "technical",
        "technical_issue",
    ),
    "repeated_refusals": (
        "Opakované odmítnutí nabídky",
        "Převzít další postup; neopakovat nabídku ani zákazníka nepřesvědčovat.",
        "repeated_refusal",
        "unknown",
    ),
    "repeated_objections": (
        "Opakované nebo složité námitky",
        "Přezkoumat dosavadní námitky a rozhodnout, zda pokračovat nebo konverzaci uzavřít.",
        "repeated_objection",
        "unknown",
    ),
}

_ACKNOWLEDGEMENTS = {
    "cs": {
        "price": (
            "Děkuji za upřesnění. Cena se stanovuje individuálně podle potřeb a rozsahu "
            "řešení, proto vám nechci poslat neověřený odhad. Předám požadavek kolegovi "
            "k posouzení, aby s vámi mohl projít zadání a připravit individuální nabídku."
        ),
        "demo": (
            "Rozumím, děkuji. Předám kolegovi, že máte zájem o praktickou ukázku, aby s vámi "
            "mohl domluvit další postup. Termín ani formu zatím nepotvrzuji."
        ),
        "human": (
            "Rozumím. Předám konverzaci kolegovi, aby s vámi mohl probrat další postup. "
            "Zatím netvrdím, že vás už někdo kontaktoval."
        ),
        "technical": (
            "Děkuji za podrobnosti. Propojení, dodání SIM karty a technické možnosti je "
            "potřeba ověřit podle konkrétního zadání. Předám požadavek kolegovi k posouzení; "
            "zatím nic nepotvrzuji jako dostupné."
        ),
        "special": (
            "Děkuji za upřesnění. Individuální podmínky musí posoudit člověk. Předám mu "
            "požadavek k projednání; žádnou výjimku ani podmínky zatím nepotvrzuji."
        ),
        "repeated_objection": (
            "Rozumím. Nechci na vás tlačit ani opakovat nabídku. Předám konverzaci kolegovi "
            "k posouzení, zda má smysl hledat jiné řešení."
        ),
    },
    "en": {
        "price": (
            "Thanks for clarifying. Pricing is tailored to the requirements and scope, so I "
            "don't want to give you an unverified estimate. I'll pass this to a colleague to "
            "review the requirements and consider an individual proposal."
        ),
        "demo": (
            "Thanks for your interest in a demonstration. I'll pass your request to a colleague "
            "so they can discuss the next step with you. No time or format is confirmed yet."
        ),
        "human": (
            "Understood. I'll pass the conversation to a colleague so they can discuss the next "
            "step with you. I won't suggest that anyone has contacted you already."
        ),
        "technical": (
            "Thanks for the details. SIM setup or supply and technical compatibility need to be "
            "checked against your requirements. I'll pass this to a colleague to verify; nothing "
            "is confirmed as available yet."
        ),
        "special": (
            "Thanks for clarifying. Individual terms need a human decision. I'll pass your "
            "request to a colleague for review; no exception or terms are confirmed yet."
        ),
        "repeated_objection": (
            "I understand, and I don't want to pressure you or repeat the offer. I'll pass the "
            "conversation to a colleague to decide whether it makes sense to explore another option."
        ),
    },
    "fr": {
        "price": (
            "Merci pour ces précisions. Le tarif dépend des besoins et du périmètre retenu ; "
            "je préfère ne pas vous donner d'estimation non vérifiée. Je transmets votre demande "
            "à un collègue pour étudier une proposition adaptée."
        ),
        "demo": (
            "Merci pour votre intérêt pour une démonstration. Je transmets votre demande à un "
            "collègue afin qu'il puisse convenir avec vous de la suite. Aucun créneau n'est confirmé."
        ),
        "human": (
            "Je comprends. Je transmets la conversation à un collègue afin qu'il puisse échanger "
            "avec vous. Je ne prétends pas qu'il vous a déjà contacté."
        ),
        "technical": (
            "Merci pour ces précisions. Le raccordement SIM et la compatibilité technique doivent "
            "être vérifiés selon votre configuration. Je transmets votre demande à un collègue ; "
            "rien n'est confirmé pour le moment."
        ),
        "special": (
            "Merci pour ces précisions. Les conditions individuelles nécessitent une décision "
            "humaine. Je transmets votre demande à un collègue ; aucune condition n'est confirmée."
        ),
        "repeated_objection": (
            "Je comprends et ne souhaite pas insister ni répéter la proposition. Je transmets la "
            "conversation à un collègue pour décider s'il est utile d'étudier une autre solution."
        ),
    },
}


@dataclass(frozen=True)
class SalesHandoffDecision:
    reason_code: str
    reason: str
    required_action: str
    acknowledgement_kind: str
    category: str
    send_acknowledgement: bool = True


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    return "".join(char for char in text if not unicodedata.combining(char)).lower()


def _is_custom_feature_request(text: str) -> bool:
    normalized = _normalize(text)
    return bool(
        _PATTERNS["feature"].search(normalized)
        and not _PATTERNS["planned_feature_question"].search(normalized)
    )


def _message_parts(item) -> tuple[str, str]:
    if isinstance(item, dict):
        return str(item.get("sender") or ""), str(item.get("content") or "")
    return str(getattr(item, "sender", "")), str(getattr(item, "content", ""))


def _customer_messages(history) -> list[str]:
    messages = []
    for item in history or ():
        sender, content = _message_parts(item)
        if sender.lower() in {"prospect", "customer", "client", "user"} and content.strip():
            messages.append(content.strip())
    return messages


def _decision(reason_code: str, *, send_acknowledgement: bool = True):
    reason, action, acknowledgement, category = _REASONS[reason_code]
    return SalesHandoffDecision(
        reason_code=reason_code,
        reason=reason,
        required_action=action,
        acknowledgement_kind=acknowledgement,
        category=category,
        send_acknowledgement=send_acknowledgement,
    )


def decision_from_reason(reason_code: str) -> SalesHandoffDecision | None:
    """Rebuild a stored handoff decision without trusting arbitrary stored fields."""
    if reason_code not in _REASONS:
        return None
    return _decision(reason_code)


def classify_sales_handoff(
    text: str, history=(), *, history_includes_current: bool = False,
) -> SalesHandoffDecision | None:
    """Return a mandatory human route for commercial or uncertain requests."""
    current = _normalize(text)
    if not current.strip():
        return None

    prior_context = [
        _normalize(content) for sender, content in (
            _message_parts(item) for item in history or ()
        )
        if sender.lower() not in {"system", "handoff"} and content.strip()
    ]
    if (history_includes_current and prior_context
            and prior_context[-1] == current):
        prior_context = prior_context[:-1]
    has_credit_context = any(
        re.search(r"\b(?:credit|kredit\w*)\b", item)
        or _PATTERNS["prepaid_credit"].search(item)
        for item in prior_context
    )

    ordered = (
        ("customer_complaint", "complaint"),
        ("attachment_review", "attachment_reference"),
        ("discount_or_terms", "discount"),
        ("individual_pricing", "price"),
        ("demo_requested", "demo"),
        ("meeting_requested", "meeting"),
        ("human_requested", "human"),
        ("special_terms", "special_terms"),
        ("sim_requirement", "sim"),
        ("custom_feature", "feature"),
        ("unverified_technical", "technical"),
    )
    for reason_code, key in ordered:
        if key == "feature" and not _is_custom_feature_request(current):
            continue
        if (has_credit_context and key == "special_terms"
                and _PATTERNS["credit_reference_terms"].search(current)):
            return _decision("special_terms")
        if (has_credit_context and key == "price"
                and _PATTERNS["credit_amount_reference"].search(current)):
            return _decision("individual_pricing")
        if _PATTERNS[key].search(current):
            return _decision(
                reason_code,
                send_acknowledgement=reason_code not in {
                    "customer_complaint", "attachment_review",
                },
            )
    if _PATTERNS["current_number"].search(current):
        return _decision("sim_requirement")
    if (_PATTERNS["positive_interest"].search(current)
            and not _PATTERNS["refusal"].search(current)):
        return _decision("positive_interest")

    customer_messages = _customer_messages(history)
    if (history_includes_current and customer_messages
            and _normalize(customer_messages[-1]) == current):
        customer_messages = customer_messages[:-1]
    normalized_history = [_normalize(item) for item in customer_messages]
    normalized_history.append(current)

    refusals = sum(bool(_PATTERNS["refusal"].search(item)) for item in normalized_history)
    if refusals >= 2:
        return _decision("repeated_refusals", send_acknowledgement=False)

    objections = [
        item for item in normalized_history if _PATTERNS["objection"].search(item)
    ]
    if len(objections) >= 2:
        return _decision("repeated_objections")
    return None


def handoff_acknowledgement(
    decision: SalesHandoffDecision, text: str, language: str = "auto",
) -> str:
    if not decision.send_acknowledgement:
        return ""
    language = (language or "auto").lower()
    if language == "auto":
        normalized = _normalize(text)
        if re.search(
            r"\b(?:kolik|cen(?:a|u|y|ik)|nacen|nabidk|chci|potrebuji|dekuji|"
            r"prosim|koleg|propojit|propojen|pripojit|kartu|ukazk|vyzkous|"
            r"zavolejte|clovek|sleva|koupit|dodat|soucasn|stavajic|"
            r"telefon|cislo|presmerov|kredit|vycerp|vrat|platnost|"
            r"schuzk|zajem|"
            r"dobit|dobij|navys|mesic|hodin)\b",
            normalized,
        ):
            language = "cs"
        elif re.search(
            r"\b(?:bonjour|prix|tarif|devis|combien|cout|merci|je voudrais|parler|"
            r"rendez[- ]vous|interesse)\b",
            normalized,
        ):
            language = "fr"
        elif re.search(
            r"\b(?:how much|price|pricing|quote|cost|please|thanks|demo|colleague|"
            r"sim card|integration|compatib|feature|person|human|meeting|schedule|"
            r"interested|sounds good)\b",
            normalized,
        ):
            language = "en"
        else:
            return ""
    templates = _ACKNOWLEDGEMENTS.get(language)
    return templates.get(decision.acknowledgement_kind, "") if templates else ""


def build_handoff_summary(
    decision: SalesHandoffDecision,
    *,
    message: dict,
    history=(),
    current_text: str = "",
    attachment_present: bool | None = None,
) -> dict:
    """Build a bounded operator brief; the original thread remains untouched."""
    current_text = current_text or str(message.get("body") or "")
    current_text = redact(current_text).strip()
    customer_messages = [
        redact(item).strip() for item in _customer_messages(history)
    ]
    if not customer_messages or _normalize(customer_messages[-1]) != _normalize(current_text):
        customer_messages.append(current_text)

    explanations = []
    objections = []
    for item in history or ():
        sender, content = _message_parts(item)
        content = redact(content).strip()
        if not content:
            continue
        if sender.lower() in {"prospect", "customer", "client", "user"}:
            if _PATTERNS["objection"].search(_normalize(content)):
                objections.append(content[:300])
        elif sender.lower() not in {"system", "handoff"}:
            explanations.append(content[:400])
    if current_text and _PATTERNS["objection"].search(_normalize(current_text)) and (not objections or _normalize(objections[-1]) != _normalize(current_text)):
            objections.append(current_text[:300])

    all_customer_text = " ".join(customer_messages)
    normalized = _normalize(all_customer_text)
    interests = []
    if _PATTERNS["virtual_reception"].search(normalized):
        interests.append("virtual_reception")
    if _PATTERNS["meeting"].search(normalized):
        interests.append("meeting")
    if _PATTERNS["sim"].search(normalized):
        interests.append("sim_connection_or_supply")
    has_credit_context = any(
        re.search(r"\b(?:credit|kredit\w*)\b", _normalize(item))
        or _PATTERNS["prepaid_credit"].search(_normalize(item))
        for item in customer_messages
    )
    feature_messages = [
        item for item in customer_messages if _is_custom_feature_request(item)
    ]
    sim_messages = [
        _normalize(item) for item in customer_messages
        if (_PATTERNS["sim"].search(_normalize(item))
            or _PATTERNS["current_number"].search(_normalize(item)))
    ]
    sim_connection = any(
        _PATTERNS["sim_connection"].search(item)
        or _PATTERNS["current_number"].search(item)
        for item in sim_messages
    )
    sim_purchase = any(_PATTERNS["sim_purchase"].search(item) for item in sim_messages)
    if feature_messages:
        interests.append("additional_or_custom_feature")
    collaboration_models = []
    model_evidence = []
    for customer_message in customer_messages:
        normalized_message = _normalize(customer_message)
        if _PATTERNS["ongoing_collaboration"].search(normalized_message):
            collaboration_models.append("průběžná spolupráce")
            model_evidence.append(customer_message[:300])
        if _PATTERNS["prepaid_credit"].search(normalized_message):
            collaboration_models.append("předplacený kredit")
            model_evidence.append(customer_message[:300])
    collaboration_models = list(dict.fromkeys(collaboration_models))
    credit_condition_messages = [
        item[:300] for item in customer_messages
        if (
            _PATTERNS["credit_conditions"].search(_normalize(item))
            or (
                has_credit_context
                and (
                    _PATTERNS["credit_reference_terms"].search(_normalize(item))
                    or _PATTERNS["credit_amount_reference"].search(
                        _normalize(item)
                    )
                )
            )
        )
    ][:5]

    name = " ".join(
        part.strip() for part in (
            str(message.get("first_name") or ""),
            str(message.get("last_name") or ""),
        ) if part.strip()
    )
    company = str(message.get("company") or "").strip()
    email = str(message.get("prospect_email") or message.get("from_email") or "").strip()
    urgent = any(
        _PATTERNS["urgent"].search(_normalize(item))
        for item in customer_messages
    )
    has_history = any(
        _normalize(content) != _normalize(current_text)
        or sender.lower() not in {"prospect", "customer", "client", "user"}
        for sender, content in (_message_parts(item) for item in history or ())
    )
    business_type = None
    for customer_message in customer_messages:
        normalized_message = _normalize(customer_message)
        match = re.search(
            r"\b(?:salon(?:u|em|y)?|kosmetick\w*\s+salon\w*|"
            r"beauty\s+salon)\b",
            normalized_message,
        )
        if match:
            business_type = {
                "value": "salon",
                "status": "customer_stated",
                "evidence": [customer_message[:300]],
            }
            break

    customer_stated = {
        "business_type": business_type,
        "virtual_reception_interest": {
            "value": bool(_PATTERNS["virtual_reception"].search(normalized)),
            "evidence": [
                item[:300] for item in customer_messages
                if _PATTERNS["virtual_reception"].search(_normalize(item))
            ][:3],
        },
        "current_phone_number_interest": {
            "value": any(_PATTERNS["current_number"].search(
                _normalize(item)) for item in customer_messages),
            "evidence": [
                item[:300] for item in customer_messages
                if _PATTERNS["current_number"].search(_normalize(item))
            ][:3],
        },
        "sim_connection_interest": {
            "value": sim_connection,
            "evidence": [
                item[:300] for item in customer_messages
                if (_PATTERNS["sim_connection"].search(_normalize(item))
                    or _PATTERNS["current_number"].search(_normalize(item)))
            ][:3],
        },
        "sim_purchase_interest": {
            "value": sim_purchase,
            "evidence": [
                item[:300] for item in customer_messages
                if (_PATTERNS["sim"].search(_normalize(item))
                    and _PATTERNS["sim_purchase"].search(_normalize(item)))
            ][:3],
        },
        "pricing_request": {
            "value": any(_PATTERNS["price"].search(_normalize(item))
                         for item in customer_messages),
            "evidence": [
                item[:300] for item in customer_messages
                if _PATTERNS["price"].search(_normalize(item))
            ][:3],
        },
        "discount_request": {
            "value": any(_PATTERNS["discount"].search(_normalize(item))
                         for item in customer_messages),
            "evidence": [
                item[:300] for item in customer_messages
                if _PATTERNS["discount"].search(_normalize(item))
            ][:3],
        },
        "demo_interest": {
            "value": any(_PATTERNS["demo"].search(_normalize(item))
                         for item in customer_messages),
            "evidence": [
                item[:300] for item in customer_messages
                if _PATTERNS["demo"].search(_normalize(item))
            ][:3],
        },
        "meeting_request": {
            "value": any(_PATTERNS["meeting"].search(_normalize(item))
                         for item in customer_messages),
            "evidence": [
                item[:300] for item in customer_messages
                if _PATTERNS["meeting"].search(_normalize(item))
            ][:3],
        },
        "positive_interest": {
            "value": any(
                _PATTERNS["positive_interest"].search(_normalize(item))
                and not _PATTERNS["refusal"].search(_normalize(item))
                for item in customer_messages
            ),
            "evidence": [
                item[:300] for item in customer_messages
                if (_PATTERNS["positive_interest"].search(_normalize(item))
                    and not _PATTERNS["refusal"].search(_normalize(item)))
            ][:3],
        },
        "additional_feature_interest": {
            "value": bool(feature_messages),
            "evidence": [item[:300] for item in feature_messages[:3]],
        },
        "collaboration_models_mentioned": {
            "value": ", ".join(collaboration_models),
            "evidence": list(dict.fromkeys(model_evidence))[:5],
        },
        "credit_conditions_question": {
            "value": bool(credit_condition_messages),
            "evidence": credit_condition_messages,
        },
    }

    requirement_patterns = (
        ("individual_pricing", "price"),
        ("discount_or_terms", "discount"),
        ("demo_requested", "demo"),
        ("meeting_requested", "meeting"),
        ("positive_interest", "positive_interest"),
        ("human_requested", "human"),
        ("special_terms", "special_terms"),
        ("sim_requirement", "sim"),
        ("custom_feature", "feature"),
        ("unverified_technical", "technical"),
        ("virtual_reception", "virtual_reception"),
    )
    requirements = []
    seen_requirements = set()
    for customer_message in customer_messages:
        normalized_message = _normalize(customer_message)
        for reason_code, pattern_key in requirement_patterns:
            if pattern_key == "feature":
                matches = _is_custom_feature_request(normalized_message)
            elif pattern_key == "special_terms":
                matches = bool(
                    _PATTERNS[pattern_key].search(normalized_message)
                    or (
                        has_credit_context
                        and _PATTERNS["credit_reference_terms"].search(
                            normalized_message
                        )
                    )
                )
            elif pattern_key == "price":
                matches = bool(
                    _PATTERNS[pattern_key].search(normalized_message)
                    or (
                        has_credit_context
                        and _PATTERNS["credit_amount_reference"].search(
                            normalized_message
                        )
                    )
                )
            elif pattern_key == "positive_interest":
                matches = bool(
                    _PATTERNS[pattern_key].search(normalized_message)
                    and not _PATTERNS["refusal"].search(normalized_message)
                )
            else:
                matches = bool(_PATTERNS[pattern_key].search(normalized_message))
            if matches:
                key = (reason_code, normalized_message)
                if key not in seen_requirements:
                    requirements.append({
                        "reason_code": reason_code,
                        "customer_statement": customer_message[:300],
                    })
                    seen_requirements.add(key)

    reasons = []
    prior_customer_messages = []
    for customer_message in customer_messages:
        current_decision = classify_sales_handoff(
            customer_message, prior_customer_messages,
        )
        if current_decision and not any(
            item["reason_code"] == current_decision.reason_code
            and _normalize(item["customer_statement"]) == _normalize(customer_message)
            for item in reasons
        ):
            reasons.append({
                "reason_code": current_decision.reason_code,
                "reason": current_decision.reason,
                "customer_statement": customer_message[:300],
            })
        prior_customer_messages.append({
            "sender": "prospect", "content": customer_message,
        })

    required_confirmations = []
    if sim_connection:
        required_confirmations.append(
            "Verify compatibility and how the customer's existing number would be connected."
        )
    if sim_purchase:
        required_confirmations.append(
            "Confirm whether a new SIM is required and whether it can be supplied."
        )
    if feature_messages:
        required_confirmations.append(
            "Confirm whether the requested additional feature is available."
        )
    if not business_type:
        required_confirmations.append(
            "Confirm the business type if it affects the proposed solution."
        )
    if _PATTERNS["technical"].search(normalized):
        required_confirmations.append(
            "Verify the specific technical requirement before making a commitment."
        )
    if credit_condition_messages:
        required_confirmations.append(
            "Have a person confirm the requested credit amount, rate, validity, "
            "usage, refund, top-up, or payment condition."
        )

    summary = {
        "reason_code": decision.reason_code,
        "reason": decision.reason,
        "customer_name": name,
        "company": company,
        "contact": email,
        "business_type": business_type["value"] if business_type else "",
        "customer_stated": customer_stated,
        "inferred": [],
        "needs_confirmation": required_confirmations,
        "request": current_text[:1200],
        "requirements": requirements[-12:],
        "handoff_reasons": reasons[-8:],
        "pricing_requested": customer_stated["pricing_request"]["value"],
        "discount_requested": customer_stated["discount_request"]["value"],
        "demo_requested": customer_stated["demo_interest"]["value"],
        "meeting_requested": customer_stated["meeting_request"]["value"],
        "positive_interest": customer_stated["positive_interest"]["value"],
        "custom_feature_requested": customer_stated["additional_feature_interest"]["value"],
        "solution_interest": interests,
        "collaboration_models_mentioned": collaboration_models,
        "credit_conditions_requested": credit_condition_messages,
        "sim_connection_requested": sim_connection,
        "sim_purchase_requested": sim_purchase,
        "objections": objections[-8:],
        "already_explained": explanations[-8:],
        "human_action": decision.required_action,
        "urgency": "urgent" if urgent else "normal",
        "priority": "urgent" if urgent else "normal",
        "next_step": (
            "Review the full conversation and contact the customer with verified options."
            if has_history else
            "Review the original message and confirm missing context before replying."
        ),
        "history_available": has_history,
    }
    if attachment_present is not None:
        summary["attachment_review_required"] = True
        summary["attachment_present"] = attachment_present
    return summary


def handoff_analysis(decision: SalesHandoffDecision, summary: dict, draft: str) -> dict:
    return {
        "category": decision.category,
        "confidence": 1.0,
        "summary": f"Human follow-up required: {decision.reason}.",
        "escalation_reason": decision.reason,
        "draft_reply": draft,
        "source_ids": [],
        "source_refs": {},
        "handoff_summary": summary,
        "generation_status": "policy_handoff",
        "review": {
            "decision": "REVIEW",
            "confidence": 0.0,
            "checks": {
                "factual_accuracy": "review",
                "relevance": "review",
                "language": "review",
                "completeness": "review",
                "security": "review",
                "policy_compliance": "review",
                "customer_intent": "review",
            },
            "issues": [decision.reason],
            "required_changes": ["A human must review this request and any reply."],
            "reasoning_summary": decision.reason,
            "attempts": 0,
        },
    }
