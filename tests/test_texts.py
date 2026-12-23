"""Texts sent to the model come from texts/<lang>.toml; the user's files win."""
from airanis_store.mail import extract_command, render_html
from airanis_store.texts import T


def test_french_and_overrides(tmp_path):
    try:
        T.configure("fr")
        assert T("email.prompt", request="r", subject="s", body="b").startswith("r\n\nE-mail reçu (objet : s)")
        assert "Continuer dans l&#x27;app" in render_html("x", "https://app")
        # The quote header still comes from en.toml, shared by every language.
        assert extract_command("@airanis liste\nLe 3 déc., Bob a écrit :\n@airanis non", "@airanis") == "liste"
        (tmp_path / "fr.toml").write_text('[email]\ndefault_request = "Occupe-toi de ce mail."\n', encoding="utf-8")
        T.configure("fr", [str(tmp_path)])
        assert T("email.default_request") == "Occupe-toi de ce mail."
    finally:
        T.configure("en", [])
    assert T("email.default_request") == "Handle this email."
