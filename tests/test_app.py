"""Streamlit AppTest smoke tests: drive the real UI headlessly."""
import os
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

APP = str(Path(__file__).resolve().parent.parent / "streamlit_app.py")


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("FINCORE_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("FINCORE_DEMO_PASSWORD", "pw-test-123")
    import importlib, fincore.db
    importlib.reload(fincore.db)
    import streamlit as st
    st.cache_resource.clear()


def login(user):
    at = AppTest.from_file(APP, default_timeout=30).run()
    at.text_input[0].set_value(user)
    at.text_input[1].set_value("pw-test-123")
    at.button[0].click().run()
    return at


def test_login_failure(env):
    at = AppTest.from_file(APP, default_timeout=30).run()
    at.text_input[0].set_value("anna"); at.text_input[1].set_value("nope")
    at.button[0].click().run()
    assert any("Invalid" in e.value for e in at.error)


def test_customer_flow(env):
    at = login("anna")
    assert not at.exception
    assert any("wlt_anna" in s.value for s in at.subheader)
    at.sidebar.radio[0].set_value("Send money").run()
    assert not at.exception
    amt = [t for t in at.text_input if t.label.startswith("Amount")][0]
    amt.set_value("25")
    at.button[0].click().run()  # Send (form submit)
    assert not at.exception
    at.sidebar.radio[0].set_value("Wallets").run()
    assert any("184,225.00" in m.value for m in at.metric)


def test_admin_pages_render(env):
    at = login("admin1")
    for page in ["Operations", "Transfers", "Holds", "Risk", "Wallet ownership", "Sessions"]:
        at.sidebar.radio[0].set_value(page).run()
        assert not at.exception, page
