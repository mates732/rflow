import json

import pytest
import pytest_asyncio

from sellbird.sales_handoff import (
    build_handoff_summary,
    classify_sales_handoff,
    handoff_acknowledgement,
)
from sellbird.state import StateManager


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("What does it cost?", "individual_pricing"),
        ("Please send an individual quote.", "individual_pricing"),
        ("Can you offer a package?", "individual_pricing"),
        ("What plans do you offer?", "individual_pricing"),
        ("I want to make a complaint about how this was handled.", "customer_complaint"),
        ("Chci podat stížnost.", "customer_complaint"),
        ("Please see the attached file.", "attachment_review"),
        ("Prosím, podívejte se do přílohy.", "attachment_review"),
        ("Could you connect my SIM card to the assistant?", "sim_requirement"),
        ("Can I buy a SIM card?", "sim_requirement"),
        ("Could you add an additional feature?", "custom_feature"),
        ("Can I see a demo?", "demo_requested"),
        ("Could we schedule a meeting?", "meeting_requested"),
        ("Rádi bychom si domluvili schůzku.", "meeting_requested"),
        ("I'm interested in learning more.", "positive_interest"),
        ("Mám zájem dozvědět se víc.", "positive_interest"),
        ("I want to speak to a person.", "human_requested"),
        ("Can you confirm compatibility with our phone system?", "unverified_technical"),
        ("Can you give us a discount?", "discount_or_terms"),
        ("Pouvez-vous m'envoyer un devis ?", "individual_pricing"),
        ("Combien cela coûte ?", "individual_pricing"),
        ("Kolik by to celé stálo?", "individual_pricing"),
        ("Pošlete mi konkrétní nabídku.", "individual_pricing"),
        ("Kolik by mě to stálo měsíčně?", "individual_pricing"),
        ("Jaké jsou náklady pro naši firmu?", "individual_pricing"),
        ("Můžete mi poslat kalkulaci?", "individual_pricing"),
        ("Potřeboval bych individuální nacenění.", "individual_pricing"),
        ("To je moc drahé.", "discount_or_terms"),
        ("Konkurence je levnější.", "discount_or_terms"),
        ("Můžeme se domluvit na lepších podmínkách?", "discount_or_terms"),
        ("Chtěl bych si to vyzkoušet.", "demo_requested"),
        ("Můžete mi to ukázat?", "demo_requested"),
        ("Mohu si zavolat na demo?", "demo_requested"),
        ("Mohu použít svoje současné číslo?", "sim_requirement"),
        ("Museli bychom kupovat novou SIM kartu?", "sim_requirement"),
        ("Jak funguje přesměrování?", "sim_requirement"),
        ("Chci mluvit s někým z vašeho týmu.", "human_requested"),
        ("Může se mi ozvat kolega?", "human_requested"),
        ("Potřebuji se domluvit osobně.", "human_requested"),
        ("Zavolejte mi.", "human_requested"),
        ("Potřebuji propojit SIM s asistentem.", "sim_requirement"),
        ("Můžete potvrdit kompatibilitu s naším systémem?", "unverified_technical"),
        ("Potřebovali bychom přidat další funkci.", "custom_feature"),
        ("Musím platit každý měsíc?", "special_terms"),
        ("Co když nevyčerpám celý kredit?", "special_terms"),
        ("Můžu dostat nevyčerpaný kredit zpět?", "special_terms"),
        ("Kolik stojí jedna hodina práce?", "individual_pricing"),
        ("Mohu kredit později navýšit?", "special_terms"),
        ("Jak dlouho je kredit platný?", "special_terms"),
        ("Kolik minimálně stojí kredit?", "individual_pricing"),
        ("Můžete mi systém přizpůsobit na míru?", "special_terms"),
    ],
)
def test_mandatory_business_requests_route_to_a_human(text, reason):
    decision = classify_sales_handoff(text)
    assert decision is not None
    assert decision.reason_code == reason


@pytest.mark.parametrize(
    "text",
    [
        "Jaké jsou možnosti spolupráce?",
        "Můžu si předplatit kredit?",
        "Jaké další funkce plánujete?",
        "Můžete mi říct, co plánujete v roadmapě?",
    ],
)
def test_general_collaboration_and_roadmap_questions_can_use_approved_knowledge(text):
    assert classify_sales_handoff(text) is None


def test_credit_terms_follow_the_conversation_context():
    history = [
        {"sender": "prospect", "content": "Můžu si předplatit kredit?"},
        {"sender": "assistant", "content": "Podklady popisují obecný princip kreditu."},
    ]
    assert classify_sales_handoff(
        "A co když ho nevyčerpám?", history,
    ).reason_code == "special_terms"
    assert classify_sales_handoff(
        "Kolik je minimum?", history,
    ).reason_code == "individual_pricing"


def test_credit_interest_and_terms_are_separated_in_handoff_summary():
    decision = classify_sales_handoff("Co když nevyčerpám celý kredit?")
    summary = build_handoff_summary(
        decision,
        message={"from_email": "owner@example.test"},
        history=[
            {"sender": "prospect", "content": (
                "Zajímá mě průběžná spolupráce, případně předplacený kredit."
            )},
            {"sender": "assistant", "content": (
                "V dostupných podkladech jsou popsány obě možnosti."
            )},
        ],
        current_text="Co když nevyčerpám celý kredit?",
    )

    assert summary["customer_stated"]["collaboration_models_mentioned"]["value"] == (
        "průběžná spolupráce, předplacený kredit"
    )
    assert summary["customer_stated"]["collaboration_models_mentioned"]["evidence"] == [
        "Zajímá mě průběžná spolupráce, případně předplacený kredit."
    ]
    assert summary["customer_stated"]["credit_conditions_question"]["value"] is True
    assert summary["credit_conditions_requested"] == [
        "Co když nevyčerpám celý kredit?"
    ]
    assert any(item["reason_code"] == "special_terms"
               for item in summary["requirements"])
    assert summary["inferred"] == []
    assert summary["history_available"] is True


def test_single_objections_are_not_aggressively_escalated():
    assert classify_sales_handoff("This is useless.") is None
    assert classify_sales_handoff("The competitor is better.") is None
    assert classify_sales_handoff(
        "Upřímně mi to přijde trochu k ničemu. Proč bych za to měl platit?"
    ) is None


def test_refusal_is_not_misclassified_as_positive_interest():
    assert classify_sales_handoff("I'm not interested.") is None
    assert classify_sales_handoff("Děkuji, nemám zájem.") is None


def test_complaint_and_attachment_handoffs_do_not_generate_customer_acknowledgements():
    for text in (
        "I want to make a complaint about how this was handled.",
        "Please see the attached file.",
    ):
        decision = classify_sales_handoff(text)
        assert decision is not None
        assert decision.send_acknowledgement is False
        assert handoff_acknowledgement(decision, text) == ""


def test_handoff_summary_records_meeting_interest_and_priority():
    text = "Could we schedule an urgent meeting this week?"
    decision = classify_sales_handoff(text)
    summary = build_handoff_summary(
        decision,
        message={"from_email": "owner@example.test"},
        current_text=text,
    )

    assert summary["meeting_requested"] is True
    assert summary["customer_stated"]["meeting_request"]["value"] is True
    assert summary["customer_stated"]["meeting_request"]["evidence"] == [text]
    assert summary["priority"] == "urgent"


def test_repeated_refusals_and_objections_are_handed_off():
    refusal = classify_sales_handoff(
        "Not interested.", [{"sender": "prospect", "content": "Not interested."}]
    )
    objection = classify_sales_handoff(
        "This seems too complicated.",
        [{"sender": "prospect", "content": "I don't trust that it will work."}],
    )
    assert refusal.reason_code == "repeated_refusals"
    assert refusal.send_acknowledgement is False
    assert objection.reason_code == "repeated_objections"
    czech_refusal = classify_sales_handoff(
        "Děkuji, nechci.", [{"sender": "prospect", "content": "Nemáme zájem."}],
    )
    assert czech_refusal.reason_code == "repeated_refusals"


def test_current_message_already_in_history_is_not_counted_twice():
    history = [
        {"sender": "prospect", "content": "Not interested."},
        {"sender": "prospect", "content": "Not interested."},
    ]
    decision = classify_sales_handoff(
        "Not interested.", history, history_includes_current=True,
    )
    assert decision.reason_code == "repeated_refusals"


def test_summary_extracts_stated_business_and_sim_context_without_inference():
    decision = classify_sales_handoff("Can you connect my SIM card?")
    summary = build_handoff_summary(
        decision,
        message={
            "first_name": "Casey", "last_name": "Example", "company": "Example Clinic",
            "prospect_email": "casey@example.test",
        },
        history=[
            {"sender": "prospect", "content": (
                "Máme salon a zajímá nás vaše virtuální telefonická recepce."
            )},
            {"sender": "assistant", "content": "It can answer incoming calls and route requests."},
            {"sender": "prospect", "content": (
                "Mohu použít naše současné telefonní číslo? Museli bychom kupovat novou SIM?"
            )},
        ],
        current_text="Mohu použít naše současné telefonní číslo? Museli bychom kupovat novou SIM?",
    )
    assert summary["customer_name"] == "Casey Example"
    assert summary["company"] == "Example Clinic"
    assert summary["contact"] == "casey@example.test"
    assert summary["solution_interest"] == ["virtual_reception", "sim_connection_or_supply"]
    assert summary["business_type"] == "salon"
    assert summary["customer_stated"]["business_type"]["status"] == "customer_stated"
    assert summary["customer_stated"]["business_type"]["evidence"] == [
        "Máme salon a zajímá nás vaše virtuální telefonická recepce."
    ]
    assert summary["customer_stated"]["virtual_reception_interest"]["value"] is True
    assert summary["customer_stated"]["current_phone_number_interest"]["value"] is True
    assert summary["sim_connection_requested"] is True
    assert summary["sim_purchase_requested"] is True
    assert summary["inferred"] == []
    assert summary["needs_confirmation"]
    assert summary["already_explained"] == [
        "It can answer incoming calls and route requests."
    ]
    assert summary["history_available"] is True
    assert summary["request"].startswith("Mohu použít naše současné telefonní číslo?")


def test_summary_marks_missing_context_and_keeps_purchase_request():
    decision = classify_sales_handoff("Can you supply a SIM card?")
    summary = build_handoff_summary(
        decision,
        message={"from_email": "lead@example.test"},
        current_text="Can you supply a SIM card?",
    )
    assert summary["contact"] == "lead@example.test"
    assert summary["sim_connection_requested"] is False
    assert summary["sim_purchase_requested"] is True
    assert summary["history_available"] is False
    assert summary["next_step"].startswith("Review the original message")


def test_handoff_acknowledgement_never_invents_a_price_or_approval():
    decision = classify_sales_handoff("What does it cost?")
    draft = handoff_acknowledgement(decision, "What does it cost?")
    assert draft
    assert not any(char.isdigit() for char in draft)
    assert "unverified estimate" in draft
    assert "individual proposal" in draft
    assert "I'll pass this to a colleague" in draft


def test_acknowledgement_language_follows_czech_and_french_requests():
    czech = classify_sales_handoff("Můžete mi poslat cenu?")
    french = classify_sales_handoff("Combien cela coûte ?")

    assert "Cena se stanovuje individuálně" in handoff_acknowledgement(
        czech, "Můžete mi poslat cenu?")
    assert "Le tarif dépend" in handoff_acknowledgement(
        french, "Combien cela coûte ?")


@pytest_asyncio.fixture
async def state(tmp_path):
    manager = StateManager(str(tmp_path / "sales-handoff.db"))
    await manager.init_db()
    return manager


@pytest.mark.asyncio
async def test_handoff_audit_is_idempotent_and_preserves_summary(state):
    summary = {
        "reason_code": "individual_pricing",
        "request": "What does it cost?",
        "history_available": True,
    }
    for _ in range(2):
        await state.record_sales_handoff(
            event_id="message-1", conversation_id="conversation-1",
            message_id="message-1", agent="handler", summary=summary,
        )
    async with state._connect() as db:
        rows = await (await db.execute(
            "SELECT details_json FROM actions WHERE action_type='sales_handoff_requested'"
        )).fetchall()
    assert len(rows) == 1
    details = json.loads(rows[0][0])
    assert details["conversation_id"] == "conversation-1"
    assert details["summary"] == summary


@pytest.mark.asyncio
async def test_handoff_persists_across_state_manager_restart(state):
    summary = {
        "reason_code": "meeting_requested",
        "request": "Could we schedule a meeting?",
        "priority": "normal",
    }
    await state.record_sales_handoff(
        event_id="message-restart", conversation_id="conversation-restart",
        message_id="message-restart", agent="handler", summary=summary,
    )

    restarted = StateManager(state.db_path)
    await restarted.init_db()

    assert await restarted.get_sales_handoff("conversation-restart") == {
        "conversation_id": "conversation-restart",
        "message_id": "message-restart",
        "summary": summary,
    }


@pytest.mark.asyncio
async def test_handoff_summary_updates_in_place_for_later_messages(state):
    for event_id, summary in (
        ("message-1", {"reason_code": "sim_requirement", "request": "Use current number"}),
        ("message-2", {"reason_code": "individual_pricing", "request": "Send a quote"}),
    ):
        await state.record_sales_handoff(
            event_id=event_id, conversation_id="conversation-1",
            message_id=event_id, agent="handler", summary=summary,
        )
    async with state._connect() as db:
        rows = await (await db.execute(
            "SELECT details_json FROM actions WHERE action_type='sales_handoff_requested'"
        )).fetchall()
    assert len(rows) == 1
    handoff = await state.get_sales_handoff("conversation-1")
    assert handoff["message_id"] == "message-2"
    assert handoff["summary"]["request"] == "Send a quote"


def test_malformed_or_empty_messages_do_not_create_sales_handoffs():
    assert classify_sales_handoff("") is None
    assert classify_sales_handoff("Could you explain how it works?") is None
    assert classify_sales_handoff("I plan to call tomorrow.") is None
