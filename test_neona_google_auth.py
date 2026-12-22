import os
import unittest
from unittest.mock import patch, Mock
from urllib.parse import parse_qs,urlsplit
from cryptography.fernet import Fernet
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient
import neona_google_auth as a
import neona_google_calendar as g


class OwnerAuthTest(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ,NEONA_GCAL_OWNER_ID="42",NEONA_GCAL_EMAIL="owner@example.com",
                         NEONA_GCAL_CLIENT_ID="id",NEONA_GCAL_CLIENT_SECRET="fake",
                         FERNET_KEY=Fernet.generate_key().decode())
        env.start()
        self.addCleanup(env.stop)
        g._active=False
        self.client=TestClient(Starlette(routes=[Route("/connect",a.connect),Route("/callback",a.callback)]),
                               base_url=a.ORIGIN,follow_redirects=False)

    def test_inactive_before_consent(self):
        self.assertFalse(g.configured(42))
        with patch.dict(os.environ,NEONA_GCAL_CLIENT_ID=""):
            self.assertEqual(self.client.get("/connect").status_code,503)

    def test_cookie_and_state(self):
        for valid in (False,True):
            r=self.client.get("/connect")
            args=parse_qs(urlsplit(r.headers["location"]).query)
            self.assertEqual(args["access_type"],["offline"])
            self.assertNotIn("client_secret",args)
            with patch.object(a,"exchange") as exchange:
                resp=self.client.get("/callback",params=dict(code="fake",state=args["state"][0] if valid else "wrong"))
                self.assertEqual(resp.status_code,200 if valid else 400)
                self.assertEqual(exchange.called,valid)
                self.assertEqual(g.configured(42),valid)

    def test_wrong_owner(self):
        mock=Mock()
        mock.post.return_value.json.return_value=dict(scope=" ".join(a.SCOPES),access_token="fake",refresh_token="fake")
        mock.get.return_value.json.return_value=dict(email="another@example.com",email_verified=True)
        with patch.dict("sys.modules",requests=mock),patch.object(a,"save_refresh") as save:
            with self.assertRaises(ValueError):
                a.exchange("x","y")
            save.assert_not_called()

    def test_encrypted_grant(self):
        mock=Mock()
        with patch.dict("sys.modules",requests=mock),patch.dict(os.environ,SUPABASE_SECRET_KEY="test",SUPABASE_URL="https://example.com"):
            a.save_refresh("dummy-test-refresh")
            data=mock.post.call_args.kwargs["json"]
            self.assertNotIn("dummy-test-refresh",data["sealed"])
            booking=Mock()
            booking._rows.return_value=[data]
            with patch.dict("sys.modules",public_neona_booking=booking):
                self.assertEqual(a.load_refresh(),"dummy-test-refresh")
                with patch.dict(os.environ,NEONA_GCAL_OWNER_ID="43"):
                    with self.assertRaises(ValueError):
                        a.load_refresh()
