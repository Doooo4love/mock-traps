"""Checkout tests -- deliberately trap-laden, do not copy.

Every test here is green for the wrong reason: it patches
where a name is defined instead of where it is looked up,
asserts with a typo, forgets to start (or stop) a patcher,
puts an exception in return_value, and so on. Run mock-traps
on this file to see each one explained.
"""

import os
import unittest
from unittest.mock import AsyncMock, MagicMock, Mock, mock_open, patch

from app.mailer import send_email
from app.service import checkout, fetch_receipt


class CheckoutTests(unittest.TestCase):
    def test_sends_confirmation(self):
        # send_email was bound by the from-import above, so
        # patching app.mailer.send_email does not touch the
        # reference this module calls. The real mailer runs.
        with patch("app.mailer.send_email") as mock_send:
            send_email("ada@example.com", "receipt")
            # A typo'd assertion: auto-created, always passes.
            mock_send.was_called()
            # Referenced, never called. Also always passes.
            mock_send.assert_called_once
            # An auto-created attribute is always truthy.
            assert mock_send.sent_ok

    def test_charges_card(self):
        # Created, never started: nothing is patched at all.
        patcher = patch("app.service.charge_card")
        result = checkout(cart_id=7)
        self.assertIsNotNone(result)

    def test_discount_applied(self):
        # Started, never stopped: leaks into later tests.
        discount_patcher = patch(
            "app.service.apply_discount", return_value=10)
        discount_patcher.start()
        self.assertEqual(checkout(cart_id=7), 90)

    @patch("app.service.send_email")
    @patch("app.service.charge_card")
    def test_order_of_mocks(self, mock_send_email,
                            mock_charge_card):
        # Decorator mocks arrive bottom-first, so the first
        # parameter is actually the charge_card mock. Both
        # are configured as each other.
        mock_send_email.return_value = "charged"
        mock_charge_card.return_value = "sent"

    def test_payment_failure(self):
        # An exception in return_value is returned, not
        # raised, so the error path is never exercised.
        mock_charge = Mock()
        mock_charge.return_value = ValueError("card declined")
        # And a string side_effect yields its characters.
        mock_charge.side_effect = "declined"
        checkout(cart_id=7)

    def test_receipt_fetch(self):
        # Plain Mock for a coroutine function: its return
        # value cannot be awaited.
        mock_fetch = Mock(return_value={"total": 42})
        receipt = mock_fetch(7)
        assert receipt

    def test_reads_config(self):
        # Second read() on a mock_open handle returns "".
        with patch("builtins.open",
                   mock_open(read_data="key=value")):
            handle = open("config.ini")
            first = handle.read()
            second = handle.read()
            self.assertEqual(first, second)

    def test_feature_flag(self):
        # Leaks into every later test in the process.
        os.environ["FEATURE_X"] = "1"
        self.assertTrue(checkout(cart_id=7))

    def test_client_configured(self):
        # Instances are MockClient.return_value; configuring
        # MockClient.fetch sets it on the class mock.
        with patch("app.service.PaymentClient") as mock_client:
            mock_client.fetch.return_value = {"ok": True}
            checkout(cart_id=7)
            mock_client.assert_called()
            # After a reset, with nothing in between, this
            # only proves the reset worked.
            mock_client.reset_mock()
            mock_client.assert_not_called()

    def test_create_hides_rename(self):
        # create=True invents an attribute that may have
        # been renamed months ago.
        with patch("app.service.send_sms", create=True):
            checkout(cart_id=7)


async def fetch_and_check():
    mock_fetch = Mock()
    # Awaiting a plain Mock's return value raises TypeError;
    # this needed AsyncMock.
    return await mock_fetch(7)


# fetch_receipt and AsyncMock are imported and never used,
# which is roughly the story of this whole file.
_ = (fetch_receipt, AsyncMock, MagicMock)
