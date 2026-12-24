"""
Offline tests for what confirm_contract reports about the other party, and for an error
message of the GitHub App client that used to quote part of its key setting.

Found on 2026-12-24 by running every tool against the hosted server with two accounts: the
first party to confirm a contract got ``Error executing tool ... 'confirmation_b_user_id'``
although the confirmation had been saved. A Firestore contract document has no
``confirmation_b_*`` fields until the second party confirms; SQLite has the columns (NULL),
which is why the SQLite-backed tests never saw it.

Run standalone with:
    pytest tests/test_contract_confirmation.py -q
"""

from __future__ import annotations

import pytest

from src.github_client import GitHubAppClient
from src.research_match_server import _partner_confirmation


def test_first_confirmation_on_a_firestore_document_has_no_partner_yet():
    # Exactly what Firestore holds after party A confirmed: no confirmation_b_* keys at all.
    contract = {
        "contract_version": 1, "content_hash": "abc",
        "confirmation_a_user_id": "user-a", "confirmation_a_git_hash": "a" * 40,
        "confirmation_a_repo_url": None, "confirmation_a_at": "2026-12-24T00:26:12+00:00",
    }
    assert _partner_confirmation(contract, "a") is None


def test_first_confirmation_on_a_sqlite_row_has_no_partner_yet():
    contract = {
        "confirmation_a_user_id": "user-a", "confirmation_a_git_hash": "a" * 40,
        "confirmation_b_user_id": None, "confirmation_b_git_hash": None,
        "confirmation_b_repo_url": None, "confirmation_b_at": None,
    }
    assert _partner_confirmation(contract, "a") is None


def test_second_confirmation_reports_the_first_party():
    contract = {
        "confirmation_a_user_id": "user-a", "confirmation_a_git_hash": "a" * 40,
        "confirmation_a_repo_url": "https://github.com/a/repo", "confirmation_a_at": "t1",
        "confirmation_b_user_id": "user-b", "confirmation_b_git_hash": "b" * 40,
        "confirmation_b_repo_url": None, "confirmation_b_at": "t2",
    }
    assert _partner_confirmation(contract, "b") == {
        "user_id": "user-a", "git_commit_hash": "a" * 40,
        "repo_url": "https://github.com/a/repo", "confirmed_at": "t1",
    }
    assert _partner_confirmation(contract, "a")["user_id"] == "user-b"


def test_partner_without_optional_fields_is_still_reported():
    contract = {"confirmation_a_user_id": "user-a", "confirmation_b_user_id": "user-b"}
    assert _partner_confirmation(contract, "b") == {
        "user_id": "user-a", "git_commit_hash": None, "repo_url": None, "confirmed_at": None,
    }


def test_a_bad_private_key_setting_is_not_quoted_in_the_error(monkeypatch):
    damaged = "BEGIN RSA PRIVATE KEY MIIEowIBAAKCAQEA-not-a-real-key-but-shaped-like-one"
    monkeypatch.setenv("GITHUB_APP_ID", "12345")
    monkeypatch.setenv("GITHUB_APP_PRIVATE_KEY", damaged)
    # The key is loaded when the client is built, so that is where the error comes from.
    with pytest.raises(ValueError) as raised:
        GitHubAppClient()
    assert "MIIE" not in str(raised.value)
    assert damaged[:20] not in str(raised.value)
