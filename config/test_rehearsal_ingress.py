from unittest import TestCase
from unittest.mock import Mock

from config.rehearsal_ingress import block_rehearsal_payment_ingress


class RehearsalIngressTests(TestCase):
    def setUp(self):
        self.application = Mock(return_value=[b"application response"])
        self.guard = block_rehearsal_payment_ingress(self.application)

    def test_payment_routes_are_denied_before_dispatch(self):
        paths = (
            "/api/payments/initialize/",
            "/api/payments/webhook/",
            "/api/ops/payments/webhook/",
            "/api/ops/payments/1/initialize/",
            "/api/ops/payments/1/verify/",
            "/api/ops/referrals/1/create-payment/",
        )
        for path in paths:
            with self.subTest(path=path):
                respond = Mock()
                self.guard({"PATH_INFO": path, "REQUEST_METHOD": "POST"}, respond)
                self.assertEqual(respond.call_args.args[0], "403 Forbidden")
        self.application.assert_not_called()

    def test_internal_finance_and_clinical_routes_still_dispatch(self):
        for path in ("/api/finance/reconciliation/", "/api/reports/", "/"):
            with self.subTest(path=path):
                environ = {"PATH_INFO": path, "REQUEST_METHOD": "GET"}
                respond = Mock()
                self.assertEqual(self.guard(environ, respond), [b"application response"])
                self.application.assert_called_with(environ, respond)
