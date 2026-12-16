"""No-network regression tests for Instagram manual scouting."""
import unittest
from pathlib import Path

from instagram_manual_scout import (
    google_profile_search_url,
    instagram_post_url,
    instagram_profile_url,
    instagram_username,
    suggested_comment_prompt,
)


class InstagramManualScoutTests(unittest.TestCase):
    def test_profile_handle_and_link(self):
        self.assertEqual(instagram_username("@creative.person"), "creative.person")
        self.assertEqual(
            instagram_username("https://www.instagram.com/creative.person/?utm_source=share"),
            "creative.person",
        )
        self.assertEqual(
            instagram_profile_url("creative.person"),
            "https://www.instagram.com/creative.person/",
        )

    def test_reject_fake_or_non_profile_urls(self):
        for raw in (
            "https://instagram.com.evil.example/test",
            "http://www.instagram.com/test",
            "https://www.instagram.com/p/ABC123xyz/",
            "https://www.instagram.com/direct/inbox/",
            "https://www.instagram.com/@fake/",
            "https://www.instagram.com/explore/",
            "@a..b",
            "@.wrong",
            "javascript:alert(1)",
            "",
        ):
            self.assertEqual(instagram_username(raw), "", raw)

    def test_post_urls_are_strict(self):
        self.assertEqual(
            instagram_post_url("https://instagram.com/reel/ABCD012345/?igsh=abc"),
            "https://www.instagram.com/reel/ABCD012345/",
        )
        self.assertEqual(
            instagram_post_url("https://www.instagram.com/p/CAROUSEL123/"),
            "https://www.instagram.com/p/CAROUSEL123/",
        )
        for raw in (
            "https://instagram.com.evil.test/reel/ABCD012345",
            "https://www.instagram.com/random/",
            "https://www.instagram.com/reel/../../secret",
            "http://instagram.com/p/ABCD1234/",
        ):
            self.assertEqual(instagram_post_url(raw), "")

    def test_browser_search_not_instagram_scraping(self):
        url = google_profile_search_url("русскоязычные предприниматели")
        self.assertIn("https://www.google.com/search?", url)
        self.assertIn("site%3Ainstagram.com", url)
        self.assertNotIn("access_token", url)

    def test_pilot_is_root_owner_only_and_precedes_meta_connection(self):
        source = Path("instagram_radar_ui.py").read_text(encoding="utf-8")
        render = source[source.index("def render_instagram_radar("):]
        self.assertIn("if _is_agency_owner(int(owner_telegram_id)):", render)
        self.assertIn("_render_instagram_manual_scout(int(owner_telegram_id), ask_openai_fn)", render)
        self.assertLess(render.index("_render_instagram_manual_scout("),
                        render.index("_load_radar_connection("))
        self.assertIn("from neola_partner_center import _is_agency_owner", source)

    def test_acquaintance_flow_has_no_broken_google_button(self):
        source = Path("instagram_radar_ui.py").read_text(encoding="utf-8")
        start = source.index("def _render_instagram_manual_scout(")
        end = source.index("def render_instagram_radar(")
        ui = source[start:end]
        self.assertIn("Мои знакомые в Instagram", ui)
        self.assertIn("Найти знакомого по username", ui)
        self.assertIn("instagram_profile_url(active)", ui)
        self.assertIn('"Reels", "Пост", "Карусель"', ui)
        self.assertIn("instagram_post_url(raw_post)", ui)
        self.assertIn("suggested_comment_prompt(active, observation)", ui)
        self.assertIn("use_web_search=False", ui)
        self.assertNotIn("Искать профили в браузере самостоятельно", ui)
        self.assertNotIn("_discover_usernames(", ui)
        self.assertNotIn("google_profile_search_url(", ui)
        self.assertIn("Я открыла Instagram и убедилась", ui)
        self.assertIn("Отправка только вручную", ui)

    def test_owner_can_request_comment_without_publication_url(self):
        source = Path("instagram_radar_ui.py").read_text(encoding="utf-8")
        ui = source[
            source.index("def _render_instagram_manual_scout("):
            source.index("def render_instagram_radar(")
        ]
        self.assertIn('disabled=len(observation) < 8 or invalid_post', ui)
        self.assertIn('with st.expander("🔗 Ссылка на Reels, пост или карусель (необязательно)")', ui)
        self.assertIn('valid_post = instagram_post_url(raw_post) if raw_post else ""', ui)
        self.assertNotIn('disabled=not valid_post', ui)
        self.assertIn('Неона не выбирает Reels чужого профиля автоматически', ui)
        system, user = suggested_comment_prompt("@my.friend", "Улыбается в экран")
        self.assertIn("Улыбается в экран", user)
        self.assertIn("не выдумывай", system)

    def test_grounded_comment_requires_observation(self):
        with self.assertRaises(ValueError):
            suggested_comment_prompt("@valid", "мало")
        system, message = suggested_comment_prompt(
            "@valid", "Автор рассказал о важности свободного времени."
        )
        self.assertIn("Без выдуманных", system)
        self.assertIn("Автор рассказал", message)


if __name__ == "__main__":
    unittest.main()


def test_radar_on_render_uses_encrypted_owner_and_backend_callback(monkeypatch):
    from cryptography.fernet import Fernet
    from urllib.parse import urlsplit, parse_qs
    from instagram_radar_ui import _radar_connect_url, _decode_radar_state
    monkeypatch.setenv("INSTAGRAM_OAUTH_SERVICE_URL","https://example.invalid/")
    monkeypatch.setenv("FERNET_KEY",Fernet.generate_key().decode())
    url = urlsplit(_radar_connect_url(7,"Test"))
    assert url.path == "/facebook/connect"
    assert _decode_radar_state(parse_qs(url.query)["state"][0])["owner_id"] == 7
