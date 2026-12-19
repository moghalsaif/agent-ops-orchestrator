from agentops.governance.redaction import find_pii, redact, redact_obj


def test_redacts_common_pii():
    text = (
        "Mail me at jane.doe@example.com or call +971 50 123 4567. Card 4111 1111 1111 1111, "
        "Emirates ID 784-1990-1234567-1, passport no: N1234567, IBAN AE070331234567890123456"
    )
    out, types = redact(text)
    for raw in (
        "jane.doe@example.com",
        "4111 1111 1111 1111",
        "784-1990-1234567-1",
        "N1234567",
        "+971 50 123 4567",
        "AE070331234567890123456",
    ):
        assert raw not in out
    assert {"EMAIL", "CARD", "EMIRATES_ID", "PASSPORT", "PHONE", "IBAN"} <= set(types)


def test_card_requires_luhn():
    assert not [t for t, _ in find_pii("order 1234 5678 9012 3456") if t == "CARD"]


def test_business_identifiers_are_not_redacted():
    out, types = redact("Booking BK-7Q2X91 on flight TC402, fare AED 2450, delay 290 minutes")
    assert out == "Booking BK-7Q2X91 on flight TC402, fare AED 2450, delay 290 minutes"
    assert types == []


def test_allow_list_and_nested():
    out, _ = redact("copy to a@example.com", allow={"a@example.com"})
    assert "a@example.com" in out
    obj = redact_obj({"x": ["b@example.com", {"y": "+971 55 987 6543"}], "n": 3})
    assert obj == {"x": ["[EMAIL]", {"y": "[PHONE]"}], "n": 3}
