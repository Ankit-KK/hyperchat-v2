"""The private agency invoice store (0074): its own bucket, never the public media store, and only the invoice key
patterns: quarantine for uploads, clean for 60-second attachment downloads."""

from unittest.mock import MagicMock

import pytest

from app.core.config import Settings
from app.storage.memory import InMemoryObjectStore
from app.storage.r2 import R2Config, R2Store, build_invoice_store

AG, DOC = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
QUARANTINE = f"agency-invoices-quarantine/{AG}/{DOC}.pdf"
CLEAN = f"agency-invoices/{AG}/{DOC}.pdf"
BASE = {"r2_account_id": "acct123", "r2_access_key_id": "k", "r2_secret_access_key": "s", "r2_bucket": "media",
        "r2_public_base_url": "https://media.example.test"}


def test_the_invoice_store_needs_its_own_bucket_and_keys():
    assert build_invoice_store(Settings(**BASE)) is None  # unset: the routes answer 503
    same = Settings(**BASE, invoice_store_bucket="media", invoice_store_access_key_id="ik",
                    invoice_store_secret_access_key="is")
    assert build_invoice_store(same) is None and "HYPERCHAT_INVOICE_STORE_BUCKET" in same.invoice_store_config_problems()
    ok = Settings(**BASE, invoice_store_bucket="invoices", invoice_store_access_key_id="ik",
                  invoice_store_secret_access_key="is")
    store = build_invoice_store(ok)
    assert store is not None and repr(store) == "R2Store(<redacted>)"
    with pytest.raises(ValueError):
        store.public_url(CLEAN)  # private: no public URL


def test_only_the_private_store_answers_invoice_keys_and_only_the_right_prefix():
    public, private = InMemoryObjectStore(), InMemoryObjectStore(private=True)
    with pytest.raises(ValueError):
        public.presign_invoice_put(QUARANTINE, content_length=10)
    with pytest.raises(ValueError):
        public.presign_put(QUARANTINE, content_type="application/pdf", content_length=10)  # never a public write
    with pytest.raises(ValueError):
        private.presign_invoice_put(CLEAN, content_length=10)  # uploads land in quarantine only
    with pytest.raises(ValueError):
        private.presign_invoice_get(QUARANTINE, filename="x.pdf")  # a quarantined document is never served
    private.presign_invoice_put(QUARANTINE, content_length=3)
    assert private.client_put(QUARANTINE, b"%PD", "application/pdf") == 200
    assert private.client_put(QUARANTINE, b"%PD", "text/html") == 403
    with pytest.raises(ValueError):
        public.presign_invoice_get(CLEAN, filename="x.pdf")


def test_r2_presigns_a_short_attachment_get_on_the_private_bucket():
    s3 = MagicMock()
    s3.generate_presigned_url.return_value = "https://signed.example/x"
    config = R2Config("https://acct.r2.cloudflarestorage.com", "invoices", "", "k", "s", private=True)
    store = R2Store(config, client=s3)
    assert store.presign_invoice_get(CLEAN, filename='inv "1".pdf') == "https://signed.example/x"
    op, kwargs = s3.generate_presigned_url.call_args.args[0], s3.generate_presigned_url.call_args.kwargs
    assert op == "get_object" and kwargs["ExpiresIn"] == 60
    assert kwargs["Params"]["Bucket"] == "invoices" and kwargs["Params"]["Key"] == CLEAN
    assert kwargs["Params"]["ResponseContentDisposition"] == 'attachment; filename="inv__1_.pdf"'
    store.presign_invoice_put(QUARANTINE, content_length=5)
    assert s3.generate_presigned_url.call_args.kwargs["Params"]["ContentType"] == "application/pdf"
    async def read():
        return await R2Store(R2Config("https://e", "media", "https://m", "k", "s"), client=s3).read_invoice_upload(
            QUARANTINE, max_bytes=10)
    import asyncio
    with pytest.raises(ValueError):  # the public store never reads an invoice
        asyncio.run(read())
    with pytest.raises(ValueError):
        R2Store(R2Config("https://e", "media", "https://m", "k", "s"), client=s3).presign_invoice_get(CLEAN,
                                                                                                        filename="x")
