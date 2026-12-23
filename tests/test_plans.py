"""
Plans and quotas: anonymous / free key / hobby / pro, premium endpoints,
search cap. Uses mongomock instead of a real MongoDB.

Run from the repo root:  python -m unittest tests.test_plans -v
(needs `pip install mongomock`; the study/search checks need the Bible data
locally in DATA_DIR, data/ or private-data/ and are skipped otherwise.)
"""

import hashlib
import os
import sys
import unittest
from unittest import mock
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

try:
    import mongomock
except ImportError:  # pragma: no cover
    mongomock = None

os.environ["BILLING_ENFORCED"] = "true"
os.environ["MONGODB_URI"] = "mongodb://mock"
os.environ["SKIP_PRIVATE_DATA_SYNC"] = "1"
os.environ["ANON_DAILY_LIMIT"] = "3"
os.environ.pop("RESEND_API_KEY", None)
os.environ.setdefault("INTERNAL_API_KEYS", "internal-test-key")


@unittest.skipIf(mongomock is None, "mongomock not installed")
class Plans(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import billing_mongo
        import tiers

        cls.client_mongo = mongomock.MongoClient()
        billing_mongo._client = cls.client_mongo
        billing_mongo.get_mongo_client = lambda: cls.client_mongo
        tiers.DAILY_LIMITS[tiers.PLAN_ANON] = 3
        tiers.DAILY_LIMITS[tiers.PLAN_FREE] = 3

        import main
        from fastapi.testclient import TestClient

        main.BILLING_ENFORCED = True
        cls.main = main
        cls.tiers = tiers
        cls.c = TestClient(main.app)
        cls.db = billing_mongo.get_billing_db()

    def setUp(self):
        for name in ("api_keys", "billing_subscriptions", "usage_daily", "usage_notices"):
            self.db[name].delete_many({})
        self.tiers.forget_key_info()
        self.tiers._mem_minute.clear()
        self.tiers._mem_daily.clear()

    def _key(self, email, plan_name=None, status="active"):
        import uuid

        secret = str(uuid.uuid4())
        r = self.db.api_keys.insert_one({"user_email": email, "api_key": secret, "active": True})
        if plan_name:
            self.db.billing_subscriptions.insert_one(
                {"api_key_id": r.inserted_id, "plan_name": plan_name, "status": status, "updated_at": datetime.utcnow()}
            )
        return secret

    def _ip(self, ip):
        return {"True-Client-IP": ip}

    def test_anonymous_daily_quota_per_real_ip(self):
        for _ in range(3):
            r = self.c.get("/api/books", headers=self._ip("1.1.1.1"))
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.headers["X-Plan"], "anon")
        r = self.c.get("/api/books", headers=self._ip("1.1.1.1"))
        self.assertEqual(r.status_code, 429)
        self.assertIn("Hobby of Pro", r.json()["message"])
        self.assertIn("Retry-After", r.headers)
        # another visitor behind the same proxy is not affected
        self.assertEqual(self.c.get("/api/books", headers=self._ip("2.2.2.2")).status_code, 200)

    def test_spoofed_forwarded_for_is_ignored(self):
        for i in range(4):
            r = self.c.get("/api/books", headers={"True-Client-IP": "3.3.3.3", "X-Forwarded-For": f"9.9.9.{i}"})
        self.assertEqual(r.status_code, 429)

    def test_key_without_subscription_gets_free_quota(self):
        key = self._key("a@example.com")
        r = self.c.get("/api/books", headers={"x-api-key": key})
        self.assertEqual(r.headers["X-Plan"], "free")
        self.assertEqual(r.headers["X-RateLimit-Limit"], "3")
        self.assertEqual(r.headers["X-RateLimit-Remaining"], "2")
        for _ in range(2):
            self.c.get("/api/books", headers={"x-api-key": key})
        self.assertEqual(self.c.get("/api/books", headers={"x-api-key": key}).status_code, 429)

    def test_unknown_key_is_rejected(self):
        self.assertEqual(self.c.get("/api/books", headers={"x-api-key": "nope"}).status_code, 403)

    def test_premium_requires_pro(self):
        free = self._key("f@example.com")
        hobby = self._key("h@example.com", "hobby_monthly")
        pro = self._key("p@example.com", "pro_monthly")
        url = "/api/commentary?source=matthew-henry&book=Johannes&chapter=3"
        self.assertEqual(self.c.get(url).status_code, 402)
        self.assertEqual(self.c.get(url, headers={"x-api-key": free}).status_code, 402)
        r = self.c.get(url, headers={"x-api-key": hobby})
        self.assertEqual(r.status_code, 402)
        self.assertEqual(r.headers["X-Plan"], "hobby")
        self.assertNotEqual(self.c.get(url, headers={"x-api-key": pro}).status_code, 402)
        self.assertNotEqual(self.c.get(url, headers={"x-api-key": "internal-test-key"}).status_code, 402)

    def test_developer_key_works_without_subscription(self):
        key = self._key("dev@example.com", "pro_monthly", status="canceled")
        self.main.INTERNAL_API_KEYS, old = (key,), self.main.INTERNAL_API_KEYS
        try:
            for _ in range(5):
                self.assertEqual(self.c.get("/api/books", headers={"x-api-key": key}).status_code, 200)
            status = self.c.get("/billing/status", headers={"x-api-key": key}).json()
            self.assertTrue(status["active"])
            self.assertEqual(status["plan"], "developer")
        finally:
            self.main.INTERNAL_API_KEYS = old

    def test_owner_account_key_needs_no_subscription(self):
        key = self._key("owner@example.com", "pro_monthly", status="canceled")
        other = self._key("other@example.com", "pro_monthly", status="canceled")
        digest = hashlib.sha256(b"owner@example.com").hexdigest()
        old, self.main.OWNER_EMAIL_HASHES = self.main.OWNER_EMAIL_HASHES, {digest}
        try:
            for _ in range(5):
                r = self.c.get("/api/books", headers={"x-api-key": key})
                self.assertEqual((r.status_code, r.headers["X-Plan"]), (200, "internal"))
            self.assertEqual(self.c.get("/api/books", headers={"x-api-key": other}).headers["X-Plan"], "free")
            self.assertEqual(self.c.get("/billing/status", headers={"x-api-key": key}).json()["plan"], "developer")
            sk, self.main.STRIPE_SECRET_KEY = self.main.STRIPE_SECRET_KEY, "sk_test_dummy"
            try:
                for url, body in (("/billing/portal-session", {}), ("/billing/checkout-session", {"plan": "pro_monthly"})):
                    r = self.c.post(url, json={**body, "email": "Owner@example.com"})
                    self.assertEqual(r.status_code, 403)
            finally:
                self.main.STRIPE_SECRET_KEY = sk
        finally:
            self.main.OWNER_EMAIL_HASHES = old

    def test_portal_link_is_mailed_not_returned(self):
        main, sent = self.main, []
        customers = mock.Mock(data=[mock.Mock(id="cus_1")])
        with mock.patch.object(main, "STRIPE_SECRET_KEY", "sk_test_dummy"), \
                mock.patch.object(main.stripe.Customer, "list", return_value=customers), \
                mock.patch.object(main.stripe.billing_portal.Session, "create",
                                  return_value=mock.Mock(url="https://portal.example/x")), \
                mock.patch.object(self.tiers, "email_configured", return_value=True), \
                mock.patch.object(self.tiers, "send_email", side_effect=lambda *a, **k: sent.append(a)):
            for _ in range(2):
                r = self.c.post("/billing/portal-session", json={"email": "klant@example.com"})
                self.assertEqual(r.status_code, 200)
                self.assertNotIn("portal.example", r.text)
        self.assertEqual(len(sent), 1)  # cooldown
        self.assertEqual(sent[0][0], "klant@example.com")
        self.assertIn("https://portal.example/x", sent[0][2])

    def test_cancelled_subscription_falls_back_to_free(self):
        key = self._key("c@example.com", "pro_monthly", status="canceled")
        r = self.c.get("/api/books", headers={"x-api-key": key})
        self.assertEqual(r.headers["X-Plan"], "free")

    def test_free_key_signup_is_gone(self):
        r = self.c.post("/billing/free-key", json={"email": "a@example.com"}, headers=self._ip("4.4.4.4"))
        self.assertIn(r.status_code, (404, 405))

    def test_search_capped_without_paid_plan(self):
        if "sv" not in self.main.all_versions:
            self.skipTest("Bible data not present")
        self.tiers.DAILY_LIMITS[self.tiers.PLAN_ANON] = 1000
        try:
            r = self.c.get("/api/search?query=Heere&version=sv", headers=self._ip("6.6.6.6"))
            self.assertEqual(len(r.json()), self.tiers.UNPAID_SEARCH_CAP)
            self.assertGreater(int(r.headers["X-Total-Count"]), self.tiers.UNPAID_SEARCH_CAP)
            pro = self._key("s@example.com", "pro_yearly")
            r = self.c.get("/api/search?query=Heere&version=sv", headers={"x-api-key": pro})
            self.assertEqual(len(r.json()), int(r.headers["X-Total-Count"]))
        finally:
            self.tiers.DAILY_LIMITS[self.tiers.PLAN_ANON] = 3

    def test_belijdenissen_and_psalmen_are_free_plan(self):
        # Public-domain texts: open to the free plan like the Bible text, but
        # counted against the same daily quota (one counter for all URLs).
        from tests.test_bronnen import _fixture_dir
        import bronnen

        saved = (self.main.ALL_BELIJDENISSEN, self.main.ALL_PSALMEN)
        d = _fixture_dir()
        self.main.ALL_BELIJDENISSEN = bronnen.load_belijdenissen([d])
        self.main.ALL_PSALMEN = bronnen.load_psalmen([d])
        try:
            ip = self._ip("8.8.8.8")
            for url in ("/api/psalmen/1773/23", "/api/belijdenissen/tc/vraag/1", "/api/psalmen/1773/gezangen/1"):
                r = self.c.get(url, headers=ip)
                self.assertEqual(r.status_code, 200, url)
                self.assertEqual(r.headers["X-Plan"], "anon")
            self.assertEqual(self.c.get("/api/psalmen/1773/24", headers=ip).status_code, 429)
            hobby = self._key("b@example.com", "hobby_monthly")
            self.assertEqual(self.c.get("/api/belijdenissen/tc", headers={"x-api-key": hobby}).status_code, 200)
        finally:
            self.main.ALL_BELIJDENISSEN, self.main.ALL_PSALMEN = saved

    def test_study_endpoint(self):
        if "ov" not in self.main.STUDY_INDEX:
            self.skipTest("OpenVertaling study data not present")
        pro = self._key("st@example.com", "pro_monthly")
        r = self.c.get("/api/study?book=Johannes&chapter=3&verse=16", headers={"x-api-key": pro})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["book"], "John")
        v = body["verses"][0]
        self.assertTrue(v["notes"])
        self.assertTrue(any(ref["book"] == "Romans" for ref in v["references"]))
        self.assertEqual(self.c.get("/api/study?book=Johannes&chapter=3", headers=self._ip("7.7.7.7")).status_code, 402)


if __name__ == "__main__":
    unittest.main()
