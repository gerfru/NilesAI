"""Tests for CardDAV contact sync."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from niles.contact_store import ContactStore
from niles.crypto import FieldEncryptor
from niles.sync.carddav import CardDAVSync
from niles.sync.carddav_manager import CardDAVSourceManager


SAMPLE_PROPFIND_XML = """<?xml version="1.0" encoding="utf-8"?>
<D:multistatus xmlns:D="DAV:">
  <D:response>
    <D:href>/carddav/32/</D:href>
    <D:propstat>
      <D:prop><D:displayname>Contacts</D:displayname></D:prop>
    </D:propstat>
  </D:response>
  <D:response>
    <D:href>/carddav/32/contact1.vcf</D:href>
    <D:propstat>
      <D:prop><D:displayname/></D:prop>
    </D:propstat>
  </D:response>
  <D:response>
    <D:href>/carddav/32/contact2.vcf</D:href>
    <D:propstat>
      <D:prop><D:displayname/></D:prop>
    </D:propstat>
  </D:response>
</D:multistatus>"""

SAMPLE_VCARD_FULL = """BEGIN:VCARD
VERSION:3.0
FN:Max Mustermann
N:Mustermann;Max;;;
TEL;TYPE=CELL:+43 660 1234567
TEL;TYPE=WORK:+43 1 9876543
TEL;TYPE=HOME:+43 1 1111111
EMAIL;TYPE=HOME:max@example.com
EMAIL;TYPE=WORK:max@work.com
UID:abc-123-def
END:VCARD"""

SAMPLE_VCARD_MINIMAL = """BEGIN:VCARD
VERSION:3.0
FN:Anna Test
TEL:+43 660 9999999
END:VCARD"""

SAMPLE_VCARD_NO_FN = """BEGIN:VCARD
VERSION:3.0
N:Mueller;Hans;;;
TEL;TYPE=MOBILE:+43 660 5555555
END:VCARD"""

SAMPLE_VCARD_EMPTY = """BEGIN:VCARD
VERSION:3.0
TEL:+43 660 0000000
END:VCARD"""


@pytest.fixture
def pool():
    pool = MagicMock()
    conn = pool.acquire.return_value.__aenter__.return_value
    conn.transaction = MagicMock()
    return pool


@pytest.fixture
def sync(pool):
    return CardDAVSync(
        ContactStore(pool),
        carddav_url="https://dav.example.com/carddav/32",
        auth=("testuser", "testpass"),
        client=AsyncMock(),
    )


class TestCardDAVSourceManager:
    @patch("niles.sync.carddav_manager.is_private_host", return_value=False)
    async def test_default_name_uses_only_hostname(self, _private):
        pool = AsyncMock()
        pool.fetchrow.return_value = {"id": 1}
        manager = CardDAVSourceManager(ContactStore(pool), client=AsyncMock())
        url = "https://dav.example.org:8443?account=synthetic"
        await manager.add_source(url, "example", "", user_id=1)
        assert pool.fetchrow.await_args.args[1:3] == ("dav.example.org", url)

    @pytest.mark.parametrize("encrypted", [True, False])
    async def test_migrate_legacy_password(self, encrypted):
        pool = AsyncMock()
        enc = FieldEncryptor(FieldEncryptor.generate_key())
        manager = CardDAVSourceManager(ContactStore(pool), encryptor=enc, client=AsyncMock())
        password = enc.encrypt("legacy") if encrypted else "legacy"
        await manager.initialize({"carddav_url": "https://dav.example.org", "carddav_password": password})
        stored = pool.execute.await_args.args[-1]
        assert stored != "legacy"
        assert enc.decrypt(stored) == "legacy"


class TestPropfind:
    async def test_extracts_vcf_urls(self, sync):
        mock_response = MagicMock()
        mock_response.text = SAMPLE_PROPFIND_XML
        mock_response.raise_for_status = MagicMock()

        mock_client = AsyncMock()
        mock_client.request.return_value = mock_response
        sync._client = mock_client

        urls = await sync._propfind()

        assert len(urls) == 2
        assert "/carddav/32/contact1.vcf" in urls
        assert "/carddav/32/contact2.vcf" in urls

    async def test_returns_empty_on_short_response(self, sync):
        mock_response = MagicMock()
        mock_response.text = "<short/>"
        mock_response.raise_for_status = MagicMock()

        mock_client = AsyncMock()
        mock_client.request.return_value = mock_response
        sync._client = mock_client

        urls = await sync._propfind()

        assert urls == []


class TestParseVcard:
    def test_full_vcard(self, sync):
        contact = sync._parse_vcard(SAMPLE_VCARD_FULL, "/carddav/32/contact1.vcf")

        assert contact is not None
        assert contact["full_name"] == "Max Mustermann"
        assert contact["first_name"] == "Max"
        assert contact["last_name"] == "Mustermann"
        assert contact["email"] == "max@example.com"
        assert contact["cardav_uid"] == "abc-123-def"
        assert contact["cardav_url"] == "/carddav/32/contact1.vcf"
        # All phone numbers collected
        assert ("mobile", "+43 660 1234567") in contact["phones"]
        assert ("work", "+43 1 9876543") in contact["phones"]
        assert ("home", "+43 1 1111111") in contact["phones"]
        assert len(contact["phones"]) == 3

    def test_minimal_vcard(self, sync):
        contact = sync._parse_vcard(SAMPLE_VCARD_MINIMAL, "/carddav/32/anna.vcf")

        assert contact is not None
        assert contact["full_name"] == "Anna Test"
        # TEL without TYPE → "other"
        assert len(contact["phones"]) == 1
        assert contact["phones"][0] == ("other", "+43 660 9999999")
        assert contact["email"] == ""

    def test_skip_empty_name(self, sync):
        contact = sync._parse_vcard(SAMPLE_VCARD_EMPTY, "/carddav/32/empty.vcf")
        assert contact is None

    def test_uid_fallback_from_url(self, sync):
        contact = sync._parse_vcard(SAMPLE_VCARD_MINIMAL, "/carddav/32/anna-test.vcf")

        assert contact is not None
        assert contact["cardav_uid"] == "anna-test"

    def test_name_fallback_from_parts(self, sync):
        contact = sync._parse_vcard(SAMPLE_VCARD_NO_FN, "/carddav/32/hans.vcf")

        assert contact is not None
        assert contact["full_name"] == "Hans Mueller"
        assert contact["first_name"] == "Hans"
        assert contact["last_name"] == "Mueller"
        assert ("mobile", "+43 660 5555555") in contact["phones"]

    def test_multiple_phones_same_type(self, sync):
        """Two mobile numbers should both be stored."""
        vcard = """BEGIN:VCARD
VERSION:3.0
FN:Dual Phone
TEL;TYPE=CELL:+43 660 1111111
TEL;TYPE=CELL:+43 660 2222222
UID:dual-phone
END:VCARD"""
        contact = sync._parse_vcard(vcard, "/carddav/32/dual.vcf")

        assert contact is not None
        assert len(contact["phones"]) == 2
        assert ("mobile", "+43 660 1111111") in contact["phones"]
        assert ("mobile", "+43 660 2222222") in contact["phones"]


class TestUpsertContact:
    async def test_upsert_executes_query(self, sync, pool):
        contact = {
            "full_name": "Test User",
            "first_name": "Test",
            "last_name": "User",
            "phones": [("mobile", "+43 660 1234567"), ("home", "+43 1 9999999")],
            "email": "test@example.com",
            "cardav_uid": "uid-123",
            "cardav_url": "/carddav/32/test.vcf",
        }
        conn = pool.acquire.return_value.__aenter__.return_value
        conn.fetchval.return_value = 42
        await sync._contacts.upsert_with_phones(contact, user_id=7, source_id=8)
        assert conn.fetchval.call_args.args[4:7] == ("+43 1 9999999", "+43 660 1234567", "")
        assert conn.fetchval.call_args.args[-2:] == (7, 8)
        assert conn.executemany.call_args.args[1] == [(42, kind, number) for kind, number in contact["phones"]]


class TestSyncContacts:
    async def test_full_sync_flow(self, sync, pool):
        with (
            patch.object(
                sync,
                "_propfind",
                return_value=[
                    "/carddav/32/contact1.vcf",
                ],
            ) as mock_propfind,
            patch.object(sync, "_fetch_vcard", return_value=SAMPLE_VCARD_FULL),
        ):
            count = await sync.sync_contacts()

        assert count == 1
        mock_propfind.assert_called_once()
        pool.acquire.return_value.__aenter__.return_value.fetchval.assert_awaited_once()

    async def test_sync_skips_invalid_vcards(self, sync, pool):
        with (
            patch.object(
                sync,
                "_propfind",
                return_value=[
                    "/carddav/32/good.vcf",
                    "/carddav/32/empty.vcf",
                ],
            ),
            patch.object(
                sync,
                "_fetch_vcard",
                side_effect=[
                    SAMPLE_VCARD_FULL,
                    SAMPLE_VCARD_EMPTY,
                ],
            ),
        ):
            count = await sync.sync_contacts()

        assert count == 1
        pool.acquire.return_value.__aenter__.return_value.fetchval.assert_awaited_once()

    async def test_sync_returns_zero_on_propfind_failure(self, sync):
        with patch.object(sync, "_propfind", side_effect=Exception("Network error")):
            count = await sync.sync_contacts()

        assert count == 0

    async def test_sync_returns_zero_when_no_urls(self, sync):
        with patch.object(sync, "_propfind", return_value=[]):
            count = await sync.sync_contacts()

        assert count == 0
