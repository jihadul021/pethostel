from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from . import views
from .models import EmployeeReg, UserProfile


class RecentLogFilterTests(SimpleTestCase):
    def test_recent_logs_include_only_allowed_events(self):
        with TemporaryDirectory() as tmpdir:
            log_path = Path(tmpdir) / 'pethostel.log'
            log_path.write_text(
                '\n'.join([
                    'INFO 2026-04-24 10:00:00,000 pethostel.views login_success username=john',
                    'WARNING 2026-04-24 10:01:00,000 pethostel.views login_failed username=jane',
                    'INFO 2026-04-24 10:02:00,000 pethostel.views booking_created booking_id=1 user_id=2',
                    'INFO 2026-04-24 10:03:00,000 pethostel.views booking_confirmed booking_id=1 user_id=2',
                    'INFO 2026-04-24 10:04:00,000 pethostel.views payment_completed booking_id=1 user_id=2 method=Cash',
                    'INFO 2026-04-24 10:05:00,000 pethostel.views role_changed username=jane role=staff changed_by=admin',
                ]),
                encoding='utf-8',
            )

            original_path = views.LOG_FILE_PATH
            try:
                views.LOG_FILE_PATH = log_path
                lines = views._recent_log_lines()
            finally:
                views.LOG_FILE_PATH = original_path

        self.assertEqual(len(lines), 4)
        self.assertTrue(any('login_failed' in line for line in lines))
        self.assertTrue(any('booking_created' in line for line in lines))
        self.assertTrue(any('booking_confirmed' in line for line in lines))
        self.assertTrue(any('payment_completed' in line for line in lines))
        self.assertFalse(any('login_success' in line for line in lines))
        self.assertFalse(any('role_changed' in line for line in lines))


class StaffPromotionTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(
            username='admin',
            email='admin@example.com',
            password='adminpass123',
        )
        self.customer = User.objects.create_user(
            username='jane',
            email='jane@example.com',
            password='secret12345',
            first_name='Jane',
            last_name='Doe',
        )
        UserProfile.objects.create(
            user=self.customer,
            phone_number='01700000000',
            birthdate=date(2000, 1, 1),
            address='Dhaka',
        )

    def test_promoting_user_creates_employee_record(self):
        self.client.force_login(self.admin)

        response = self.client.post(reverse('toggle_staff_role', args=[self.customer.id]), follow=True)

        self.customer.refresh_from_db()

        self.assertTrue(self.customer.is_staff)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Jane Doe')
        self.assertTrue(
            EmployeeReg.objects.filter(
                email='jane@example.com',
                is_active=True,
                name='Jane Doe',
                phone='01700000000',
                address='Dhaka',
            ).exists()
        )

    def test_employee_list_syncs_existing_staff_users(self):
        staff_user = User.objects.create_user(
            username='mike',
            email='mike@example.com',
            password='secret12345',
            first_name='Mike',
            last_name='Smith',
        )
        staff_user.is_staff = True
        staff_user.save(update_fields=['is_staff'])
        UserProfile.objects.create(
            user=staff_user,
            phone_number='01800000000',
            birthdate=date(1999, 5, 1),
            address='Chattogram',
        )

        self.client.force_login(self.admin)

        response = self.client.get(reverse('employee_list'))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(EmployeeReg.objects.filter(email='mike@example.com', is_active=True).exists())
        self.assertContains(response, 'Mike Smith')


class StripePaymentFlowTests(TestCase):
    def setUp(self):
        self.customer = User.objects.create_user(
            username='stripe-user',
            email='stripe@example.com',
            password='secret12345',
            first_name='Stripe',
            last_name='User',
        )
        self.booking = views.Booking.objects.create(
            check_in_date=date(2026, 5, 1),
            check_out_date=date(2026, 5, 4),
            number_of_pets=1,
            room_category='Normal',
            cost=1200,
            customer=self.customer,
            status=views.Booking.Status.PENDING,
        )

    def test_card_payment_redirects_to_stripe_checkout(self):
        fake_session = SimpleNamespace(url='https://checkout.stripe.com/c/pay/cs_test_123')
        original_stripe = views.stripe
        original_secret = views.STRIPE_SECRET_KEY
        try:
            views.STRIPE_SECRET_KEY = 'test-secret-key'
            views.stripe = SimpleNamespace(
                checkout=SimpleNamespace(
                    Session=SimpleNamespace(create=lambda **kwargs: fake_session)
                )
            )
            self.client.force_login(self.customer)
            response = self.client.post(reverse('pay_booking', args=[self.booking.id]), {'payment_method': 'Card'})
        finally:
            views.stripe = original_stripe
            views.STRIPE_SECRET_KEY = original_secret

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], fake_session.url)
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.payment_status, views.Booking.PaymentStatus.UNPAID)

    def test_cash_payment_remains_unpaid(self):
        self.client.force_login(self.customer)

        response = self.client.post(reverse('pay_booking', args=[self.booking.id]), {'payment_method': 'Cash'}, follow=True)

        self.assertEqual(response.status_code, 200)
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.payment_status, views.Booking.PaymentStatus.UNPAID)
        self.assertEqual(self.booking.payment_method, 'Cash')

    def test_booking_success_marks_paid_from_stripe_session(self):
        fake_session = SimpleNamespace(client_reference_id=str(self.booking.id), payment_status='paid')
        original_stripe = views.stripe
        original_secret = views.STRIPE_SECRET_KEY
        try:
            views.STRIPE_SECRET_KEY = 'test-secret-key'
            views.stripe = SimpleNamespace(
                checkout=SimpleNamespace(
                    Session=SimpleNamespace(retrieve=lambda session_id: fake_session)
                )
            )
            self.client.force_login(self.customer)
            response = self.client.get(reverse('booking_success', args=[self.booking.id]), {'session_id': 'cs_test_123'})
        finally:
            views.stripe = original_stripe
            views.STRIPE_SECRET_KEY = original_secret

        self.assertEqual(response.status_code, 200)
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.payment_status, views.Booking.PaymentStatus.PAID)
        self.assertEqual(self.booking.payment_method, 'Card')
        self.assertEqual(self.booking.status, views.Booking.Status.CONFIRMED)

    def test_webhook_marks_booking_paid(self):
        fake_event = {
            'type': 'checkout.session.completed',
            'data': {
                'object': {
                    'client_reference_id': str(self.booking.id),
                    'payment_status': 'paid',
                }
            },
        }
        original_stripe = views.stripe
        original_secret = views.STRIPE_WEBHOOK_SECRET
        try:
            views.STRIPE_WEBHOOK_SECRET = 'whsec_test'
            views.stripe = SimpleNamespace(
                Webhook=SimpleNamespace(
                    construct_event=lambda payload, signature, secret: fake_event
                )
            )
            response = self.client.post(
                reverse('stripe_webhook'),
                data='{}',
                content_type='application/json',
                HTTP_STRIPE_SIGNATURE='t=1,v1=test',
            )
        finally:
            views.stripe = original_stripe
            views.STRIPE_WEBHOOK_SECRET = original_secret

        self.assertEqual(response.status_code, 200)
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.payment_status, views.Booking.PaymentStatus.PAID)
        self.assertEqual(self.booking.payment_method, 'Card')
        self.assertEqual(self.booking.status, views.Booking.Status.CONFIRMED)

    def test_paid_booking_cannot_be_cancelled(self):
        self.booking.payment_status = views.Booking.PaymentStatus.PAID
        self.booking.payment_method = 'Card'
        self.booking.save(update_fields=['payment_status', 'payment_method'])

        self.client.force_login(self.customer)
        response = self.client.post(reverse('cancel_booking', args=[self.booking.id]), follow=True)

        self.assertEqual(response.status_code, 200)
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.status, views.Booking.Status.PENDING)
        self.assertEqual(self.booking.payment_status, views.Booking.PaymentStatus.PAID)

    def test_admin_cannot_cancel_paid_booking(self):
        admin = User.objects.create_superuser(
            username='superadmin',
            email='superadmin@example.com',
            password='secret12345',
        )
        self.booking.payment_status = views.Booking.PaymentStatus.PAID
        self.booking.payment_method = 'Card'
        self.booking.save(update_fields=['payment_status', 'payment_method'])

        self.client.force_login(admin)
        response = self.client.post(reverse('cancel_booking', args=[self.booking.id]), follow=True)

        self.assertEqual(response.status_code, 200)
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.status, views.Booking.Status.PENDING)
        self.assertEqual(self.booking.payment_status, views.Booking.PaymentStatus.PAID)
