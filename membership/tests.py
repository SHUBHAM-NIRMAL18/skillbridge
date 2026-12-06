from django.test import TestCase
from django.urls import reverse
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from company.models import CompanyProfile
from membership.models import Order, Payment, PaymentStatus, OrderStatus, PayMethod, CompanyWallet
from datetime import date
from django.contrib.admin.sites import AdminSite

User = get_user_model()

class BankPaymentReceiptTests(TestCase):
    def setUp(self):
        # Create user
        self.user = User.objects.create_user(
            username="testcompany",
            email="testcompany@example.com",
            password="Password123!",
            role="company"
        )
        # Create company profile
        self.company = CompanyProfile.objects.create(
            user=self.user,
            first_name="Test Company",
            last_name="Ltd",
            industry="IT",
            founded_date=date(2020, 1, 1),
            company_size="1-10",
            about_company="About",
            phone="9876543210",
            province="Bagmati",
            city="Kathmandu",
            postal_code="44600",
            current_address="KTM"
        )
        # Get the automatically created wallet and reset credits for clean testing
        self.wallet = CompanyWallet.objects.get(company=self.company)
        self.wallet.balance_credits = 0
        self.wallet.save()
        
        # Create order
        self.order = Order.objects.create(
            code="ORD-TEST-123",
            company=self.company,
            credits_qty=100,
            unit_price_paisa=1000,
            discount_percent=0,
            vat_percent=13,
            subtotal_paisa=100000,
            total_paisa=113000,
            method=PayMethod.BANK,
            status=OrderStatus.PENDING
        )

    def test_bank_order_view_get(self):
        self.client.login(username="testcompany", password="Password123!")
        response = self.client.get(reverse("membership:bank_order", args=[self.order.code]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "ORD-TEST-123")
        self.assertContains(response, "Rs 1,130")

    def test_upload_receipt_via_post(self):
        self.client.login(username="testcompany", password="Password123!")
        
        # Generate dummy file
        dummy_file = SimpleUploadedFile(
            "receipt.jpg",
            b"dummy_image_content",
            content_type="image/jpeg"
        )
        
        # Upload receipt
        response = self.client.post(
            reverse("membership:bank_order", args=[self.order.code]),
            {"receipt": dummy_file}
        )
        
        # Check redirect
        self.assertEqual(response.status_code, 302)
        
        # Verify payment status
        payment = Payment.objects.get(order=self.order)
        self.assertEqual(payment.status, PaymentStatus.PENDING_VERIFICATION)
        self.assertIsNotNone(payment.receipt)

    def test_admin_approve_action(self):
        # Create payment record that is pending verification
        payment = Payment.objects.create(
            order=self.order,
            method=PayMethod.BANK,
            status=PaymentStatus.PENDING_VERIFICATION,
            requested_amount_paisa=self.order.total_paisa,
        )
        
        # Call admin action programmatically
        from membership.admin import PaymentAdmin
        # Setup mock admin request
        class MockRequest:
            def __init__(self, user):
                self.user = user
        
        # Make superuser
        admin_user = User.objects.create_superuser("admin", "admin@example.com", "AdminPass123!")
        request = MockRequest(admin_user)
        
        admin_instance = PaymentAdmin(Payment, AdminSite())
        # Mock message_user to prevent session middleware configuration errors
        admin_instance.message_user = lambda request, message, level=None: None
        
        admin_instance.approve_payments(request, Payment.objects.filter(pk=payment.pk))
        
        # Refresh from DB
        payment.refresh_from_db()
        self.order.refresh_from_db()
        self.wallet.refresh_from_db()
        
        # Verify completed status and credits granted
        self.assertEqual(payment.status, PaymentStatus.COMPLETED)
        self.assertEqual(self.order.status, OrderStatus.PAID)
        self.assertEqual(self.wallet.balance_credits, 100)


class KhaltiAndFinalizeIdempotencyTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="khaltico",
            email="khaltico@example.com",
            password="Password123!",
            role="company",
        )
        self.company = CompanyProfile.objects.create(
            user=self.user,
            first_name="Khalti",
            last_name="Corp",
            industry="IT",
            founded_date=date(2020, 1, 1),
            company_size="1-10",
            about_company="About",
            phone="9876543211",
            province="Bagmati",
            city="Kathmandu",
            postal_code="44600",
            current_address="KTM",
        )
        self.wallet = CompanyWallet.objects.get(company=self.company)
        self.wallet.balance_credits = 0
        self.wallet.save()
        self.wallet.company.credit_batches.all().delete()
        from membership.models import WalletTransaction
        WalletTransaction.objects.filter(company=self.company).delete()

        self.order = Order.objects.create(
            code="ORD-KHALTI-001",
            company=self.company,
            credits_qty=50,
            unit_price_paisa=1000,
            discount_percent=0,
            vat_percent=13,
            subtotal_paisa=50000,
            total_paisa=56500,
            method=PayMethod.KHALTI,
            status=OrderStatus.PENDING,
        )
        self.payment = Payment.objects.create(
            order=self.order,
            method=PayMethod.KHALTI,
            status=PaymentStatus.INITIATED,
            requested_amount_paisa=self.order.total_paisa,
            provider_ref="pidx-test-001",
        )

    def test_finalize_paid_order_idempotent_with_stale_instance(self):
        from membership.services import finalize_paid_order
        from membership.models import WalletTransaction

        stale_order_1 = Order.objects.get(pk=self.order.pk)
        stale_order_2 = Order.objects.get(pk=self.order.pk)

        finalize_paid_order(
            stale_order_1,
            provider_ref="pidx-test-001",
            amount_paisa=self.order.total_paisa,
            payload={"status": "Completed"},
        )
        # Second call with a stale in-memory Order(status=PENDING) must not double-credit
        finalize_paid_order(
            stale_order_2,
            provider_ref="pidx-test-001",
            amount_paisa=self.order.total_paisa,
            payload={"status": "Completed"},
        )

        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.balance_credits, 50)
        self.assertEqual(
            WalletTransaction.objects.filter(company=self.company, idempotency_key="order-paid:ORD-KHALTI-001").count(),
            1,
        )

    def test_khalti_return_replay_does_not_double_credit(self):
        from unittest.mock import patch

        self.client.login(username="khaltico", password="Password123!")
        lookup_payload = {
            "pidx": "pidx-test-001",
            "status": "Completed",
            "total_amount": self.order.total_paisa,
            "purchase_order_id": self.order.code,
        }

        with patch("membership.views.khalti_lookup", return_value=lookup_payload):
            resp1 = self.client.get(reverse("membership:khalti_return"), {"pidx": "pidx-test-001"})
            resp2 = self.client.get(reverse("membership:khalti_return"), {"pidx": "pidx-test-001"})

        self.assertEqual(resp1.status_code, 302)
        self.assertEqual(resp2.status_code, 302)
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.balance_credits, 50)

    def test_khalti_return_rejects_non_khalti_order(self):
        from unittest.mock import patch

        self.order.method = PayMethod.BANK
        self.order.save(update_fields=["method"])

        self.client.login(username="khaltico", password="Password123!")
        lookup_payload = {
            "pidx": "pidx-test-001",
            "status": "Completed",
            "total_amount": self.order.total_paisa,
            "purchase_order_id": self.order.code,
        }
        with patch("membership.views.khalti_lookup", return_value=lookup_payload):
            resp = self.client.get(reverse("membership:khalti_return"), {"pidx": "pidx-test-001"})

        self.assertEqual(resp.status_code, 302)
        self.order.refresh_from_db()
        self.wallet.refresh_from_db()
        self.assertEqual(self.order.status, OrderStatus.PENDING)
        self.assertEqual(self.wallet.balance_credits, 0)

    def test_khalti_return_non_company_user_no_500(self):
        cand = User.objects.create_user(
            username="canduser",
            email="canduser@example.com",
            password="Password123!",
            role="candidate",
        )
        self.client.login(username="canduser", password="Password123!")
        resp = self.client.get(reverse("membership:khalti_return"), {"pidx": "pidx-test-001"})
        self.assertEqual(resp.status_code, 302)


from django.test import TransactionTestCase


class FinalizePaidOrderConcurrencyTests(TransactionTestCase):
    def test_concurrent_finalize_paid_order_credits_only_once(self):
        import threading
        from django.db import connections
        from membership.services import finalize_paid_order

        user = User.objects.create_user(
            username="raceco",
            email="raceco@example.com",
            password="Password123!",
            role="company",
        )
        company = CompanyProfile.objects.create(
            user=user,
            first_name="Race",
            last_name="Corp",
            industry="IT",
            founded_date=date(2020, 1, 1),
            company_size="1-10",
            about_company="About",
            phone="9876543212",
            province="Bagmati",
            city="Kathmandu",
            postal_code="44600",
            current_address="KTM",
        )
        wallet = CompanyWallet.objects.get(company=company)
        wallet.balance_credits = 0
        wallet.save()
        company.credit_batches.all().delete()

        order = Order.objects.create(
            code="ORD-RACE-001",
            company=company,
            credits_qty=75,
            unit_price_paisa=1000,
            discount_percent=0,
            vat_percent=13,
            subtotal_paisa=75000,
            total_paisa=84750,
            method=PayMethod.KHALTI,
            status=OrderStatus.PENDING,
        )

        barrier = threading.Barrier(2)
        errors = []

        def worker():
            try:
                stale_order = Order.objects.get(pk=order.pk)
                barrier.wait(timeout=5)
                finalize_paid_order(
                    stale_order,
                    provider_ref="pidx-race-001",
                    amount_paisa=order.total_paisa,
                    payload={"status": "Completed"},
                )
            except Exception as exc:
                errors.append(exc)
            finally:
                connections.close_all()

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        self.assertEqual(errors, [])
        wallet.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(order.status, OrderStatus.PAID)
        self.assertEqual(wallet.balance_credits, 75)
