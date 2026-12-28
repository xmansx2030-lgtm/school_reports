"""إيقاف التسجيل والشراء تمهيدًا لإغلاق المنصة: ما يُمنع، وما يجب ألا يتأثر."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from django.core import mail
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from personal.models import PersonalPayment, PersonalPlan, PersonalSubscription, PersonalWorkspace
from personal.tasks import check_personal_subscription_expiry_task
from reports.models import (
    AuditLog,
    Notification,
    Payment,
    PlatformSettings,
    School,
    SchoolMembership,
    SchoolSubscription,
    SubscriptionPlan,
    Teacher,
)
from reports.sales_policy import (
    DEFAULT_CLOSED_MESSAGE,
    SIGNUPS_ONLY_CLOSED_MESSAGE,
    closing_outlook,
    sales_state,
)
from reports.tasks import check_subscription_expiry_task

from .billing_test_helpers import valid_receipt

GATEWAYS_ON = {
    "MOYASAR_ENABLED": True,
    "MOYASAR_ENVIRONMENT": "test",
    "MOYASAR_SECRET_KEY": "sk_test_example",
    "TAMARA_ENABLED": True,
}


def set_sales(*, signups: bool = False, purchases: bool = False, message: str = "") -> None:
    obj = PlatformSettings.get_solo()
    obj.signups_closed = signups
    obj.purchases_closed = purchases
    obj.sales_closed_message = message
    obj.save()


@override_settings(ALLOWED_HOSTS=["testserver"], RATELIMIT_ENABLE=False)
class SalesStopBase(TestCase):
    def setUp(self):
        cache.clear()
        self.today = timezone.localdate()
        self.plan = SubscriptionPlan.objects.create(
            name="باقة سنوية", price=Decimal("1200.00"), days_duration=365, max_teachers=50
        )
        self.school = School.objects.create(name="مدرسة الإغلاق", code="closing-school")
        self.subscription = SchoolSubscription.objects.create(school=self.school, plan=self.plan)
        self.manager = self._member("0550333001", SchoolMembership.RoleType.MANAGER)
        self._login(self.manager)

    def _member(self, phone, role):
        user = Teacher.objects.create_user(
            phone=phone, name=f"مستخدم {phone}", password="pass", email=f"u{phone}@example.com"
        )
        SchoolMembership.objects.create(school=self.school, teacher=user, role_type=role)
        return user

    def _login(self, user):
        self.client.force_login(user)
        session = self.client.session
        session["active_school_id"] = self.school.id
        session.save()

    def _end_subscription_on(self, end_date):
        SchoolSubscription.objects.filter(pk=self.subscription.pk).update(end_date=end_date)

    def _expire(self):
        self._end_subscription_on(self.today - timedelta(days=1))

    def _workspace(self, phone="0550333009", *, days=30):
        owner = Teacher.objects.create_user(
            phone=phone, name="معلم فردي", password="pass", email=f"p{phone}@example.com"
        )
        workspace = PersonalWorkspace.objects.create(owner=owner, school_name="للتعريف")
        if days:
            plan = PersonalPlan.objects.create(
                code=f"plan-{phone}", name="باقة فردية", price=49, duration_days=days
            )
        else:
            plan, _ = PersonalPlan.objects.get_or_create(
                code="personal_free", defaults={"name": "أساسية", "price": 0, "duration_days": 0}
            )
        return workspace, plan, PersonalSubscription.objects.create(workspace=workspace, plan=plan)


class SalesStateTests(SalesStopBase):
    def test_everything_stays_open_by_default(self):
        state = sales_state()

        self.assertFalse(state.signups_closed)
        self.assertFalse(state.purchases_closed)
        self.client.logout()
        self.assertContains(self.client.get(reverse("reports:landing")), reverse("reports:register_school"))
        self.assertEqual(self.client.get(reverse("reports:register_school")).status_code, 200)
        self.assertEqual(self.client.get(reverse("personal:register")).status_code, 200)

    def test_stopping_purchases_stops_signups_too(self):
        set_sales(purchases=True)

        self.assertTrue(sales_state().signups_closed)
        self.assertEqual(sales_state().message, DEFAULT_CLOSED_MESSAGE)

    def test_signups_only_message_does_not_announce_the_closure(self):
        set_sales(signups=True)

        self.assertFalse(sales_state().purchases_closed)
        self.assertEqual(sales_state().message, SIGNUPS_ONLY_CLOSED_MESSAGE)


class SignupStopTests(SalesStopBase):
    def setUp(self):
        super().setUp()
        set_sales(signups=True, message="نص <b>الإعلان</b>")

    def test_public_signup_pages_show_the_announcement(self):
        self.client.logout()
        schools, teachers = School.objects.count(), Teacher.objects.count()

        for name in ("reports:register_school", "personal:register"):
            for method in (self.client.get, self.client.post):
                with self.subTest(name=name, method=method.__name__):
                    response = method(reverse(name))
                    self.assertContains(response, "data-sales-closed", status_code=403)
                    self.assertContains(response, "&lt;b&gt;الإعلان", status_code=403)

        self.assertEqual((School.objects.count(), Teacher.objects.count()), (schools, teachers))

    def test_landing_becomes_the_announcement_without_offers(self):
        self.client.logout()

        response = self.client.get(reverse("reports:landing"))

        self.assertContains(response, "data-sales-closed")
        self.assertContains(response, reverse("reports:login"))
        self.assertNotContains(response, reverse("reports:register_school"))
        self.assertNotContains(response, reverse("personal:register"))
        self.assertIn("no-store", response["Cache-Control"])

    def test_policy_pages_drop_the_free_trial_but_keep_subscriber_rights(self):
        self.client.logout()
        kept = {
            "reports:refund_policy": "حق الإلغاء خلال سبعة أيام",
            "reports:service_delivery_policy": "<p>يُسلّم الاشتراك المدفوع بتفعيل الباقة",
        }

        for switches in ({}, {"signups": True}, {"purchases": True}):
            set_sales(**switches)
            for name, text in kept.items():
                with self.subTest(name=name, switches=switches):
                    response = self.client.get(reverse(name))
                    if switches:
                        self.assertNotContains(response, "التجربة المجانية")
                        self.assertNotContains(response, "تجربة مجانية")
                        self.assertContains(response, text)
                    else:
                        self.assertContains(response, "التجربة المجانية")

    def test_manager_cannot_add_a_trial_school(self):
        url = reverse("reports:school_addition_requests")
        schools = School.objects.count()

        page = self.client.get(url)
        response = self.client.post(url, {"school_name": "مدرسة أخرى"})

        self.assertContains(page, "data-sales-closed")
        self.assertNotContains(page, 'name="school_name"')
        self.assertRedirects(response, url)
        self.assertEqual(School.objects.count(), schools)

    def test_new_workspace_is_refused_but_existing_one_stays_editable(self):
        self.assertEqual(self.client.get(reverse("personal:setup")).status_code, 403)
        self.client.post(reverse("personal:setup"), {"school_name": "مساحة جديدة"})
        self.assertFalse(PersonalWorkspace.objects.filter(owner=self.manager).exists())

        workspace, _, _ = self._workspace()
        self.client.force_login(workspace.owner)
        self.assertEqual(self.client.get(reverse("personal:setup")).status_code, 200)

    def test_renewal_stays_open(self):
        response = self.client.get(reverse("reports:my_subscription"))

        self.assertContains(response, 'id="paymentForm"')


@override_settings(**GATEWAYS_ON)
class PurchaseStopTests(SalesStopBase):
    def setUp(self):
        super().setUp()
        set_sales(purchases=True)

    def _payload(self, **extra):
        return {"include_subscription": "1", "plan_id": str(self.plan.pk), "unified": "1", **extra}

    def test_no_school_checkout_creates_a_payment(self):
        for name in ("payment_create", "moyasar_checkout_create", "tamara_checkout_create"):
            with self.subTest(name=name):
                response = self.client.post(
                    reverse(f"reports:{name}"), self._payload(receipt_image=valid_receipt()), follow=True
                )
                self.assertRedirects(response, reverse("reports:my_subscription"))
                self.assertContains(response, DEFAULT_CLOSED_MESSAGE)
        self.assertFalse(Payment.objects.exists())

    def test_legacy_payment_form_is_refused(self):
        self.client.post(
            reverse("reports:payment_create"),
            {"plan_id": str(self.plan.pk), "receipt_image": valid_receipt()},
        )

        self.assertFalse(Payment.objects.exists())

    def test_discount_code_check_explains_the_stop(self):
        response = self.client.post(reverse("reports:discount_code_check"), {"discount_code": "FREE"})

        self.assertEqual(response.json(), {"ok": False, "message": DEFAULT_CLOSED_MESSAGE})

    def test_personal_checkout_is_refused(self):
        workspace, plan, _ = self._workspace()
        self.client.force_login(workspace.owner)
        url = reverse("personal:checkout_start", args=[plan.pk])

        self.assertRedirects(self.client.post(url), reverse("personal:billing"))
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertFalse(PersonalPayment.objects.exists())

    def test_subscriber_pages_offer_the_download_instead_of_a_purchase(self):
        page = self.client.get(reverse("reports:my_subscription"))

        self.assertContains(page, "data-sales-closed")
        self.assertContains(page, reverse("reports:school_data_export"))
        for removed in ('id="paymentForm"', 'id="mobileCheckoutBar"', "جدّد الآن", "جدّد الاشتراك"):
            self.assertNotContains(page, removed)

        workspace, plan, _ = self._workspace()
        self.client.force_login(workspace.owner)
        billing = self.client.get(reverse("personal:billing"))
        self.assertContains(billing, "data-sales-closed")
        self.assertNotContains(billing, reverse("personal:checkout_start", args=[plan.pk]))

    def test_manager_pages_render_without_purchase_links(self):
        for name in ("admin_dashboard", "school_archive"):
            with self.subTest(name=name):
                page = self.client.get(reverse(f"reports:{name}"))
                self.assertEqual(page.status_code, 200)
                self.assertNotContains(page, "#archiveOrder")
                self.assertNotContains(page, "#storageService")

    def test_active_subscription_keeps_working(self):
        self.assertEqual(self.client.get(reverse("reports:admin_dashboard")).status_code, 200)

    def test_paid_before_the_stop_is_still_fulfilled(self):
        media = TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(media.cleanup)
        self.enterContext(self.settings(MEDIA_ROOT=media.name))
        self._expire()
        payment = Payment.objects.create(
            school=self.school,
            subscription=self.subscription,
            requested_plan=self.plan,
            amount=self.plan.price,
            created_by=self.manager,
            receipt_image=valid_receipt(),
        )
        owner = Teacher.objects.create_superuser(phone="0550333777", name="مالك", password="pass")
        self.client.force_login(owner)

        self.client.post(
            reverse("reports:platform_payment_detail", args=[payment.pk]), {"status": "approved"}
        )

        payment.refresh_from_db()
        self.subscription.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.APPROVED)
        self.assertFalse(self.subscription.is_expired)


class DataTakeoutTests(SalesStopBase):
    def test_expired_manager_can_download_school_data_only_after_the_stop(self):
        self._expire()
        url = reverse("reports:school_data_export")

        self.assertRedirects(
            self.client.get(url), reverse("reports:subscription_expired"), fetch_redirect_response=False
        )
        set_sales(purchases=True)
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.client.get(reverse("reports:school_data_export_download")).status_code, 200)

        expired = self.client.get(reverse("reports:subscription_expired"))
        self.assertContains(expired, url)
        self.assertNotContains(expired, "تجديد الاشتراك")

    def test_expired_teacher_gets_own_data_but_never_the_school_archive(self):
        teacher = self._member("0550333002", SchoolMembership.RoleType.TEACHER)
        self._expire()
        set_sales(purchases=True)
        self._login(teacher)

        self.assertEqual(self.client.get(reverse("reports:my_data")).status_code, 200)
        self.assertNotEqual(self.client.get(reverse("reports:school_data_export_zip")).status_code, 200)
        self.assertRedirects(
            self.client.get(reverse("reports:my_reports")),
            reverse("reports:subscription_expired"),
            fetch_redirect_response=False,
        )
        self.assertContains(
            self.client.get(reverse("reports:subscription_expired")), reverse("reports:my_data")
        )


class ClosingOutlookTests(SalesStopBase):
    def test_closing_date_is_the_last_dated_active_subscription(self):
        self._end_subscription_on(self.today + timedelta(days=40))
        _, _, personal = self._workspace(days=30)
        PersonalSubscription.objects.filter(pk=personal.pk).update(
            end_date=self.today + timedelta(days=90)
        )
        self._workspace("0550333010", days=0)
        cancelled = School.objects.create(name="ملغاة", code="cancelled-school")
        other = SchoolSubscription.objects.create(school=cancelled, plan=self.plan)
        SchoolSubscription.objects.filter(pk=other.pk).update(
            is_active=False, end_date=self.today + timedelta(days=300)
        )

        outlook = closing_outlook()

        self.assertEqual(outlook.closing_date, self.today + timedelta(days=90))
        self.assertEqual(outlook.school_end, self.today + timedelta(days=40))
        self.assertEqual((outlook.school_count, outlook.personal_count), (1, 1))
        self.assertEqual(outlook.open_ended_personal_count, 1)

    def test_no_date_when_nothing_is_active(self):
        self._expire()

        self.assertIsNone(closing_outlook().closing_date)

    def test_subscription_ending_today_is_still_active(self):
        self._end_subscription_on(self.today)

        self.assertEqual(closing_outlook().closing_date, self.today)


class OwnerControlTests(SalesStopBase):
    def setUp(self):
        super().setUp()
        self.owner = Teacher.objects.create_superuser(phone="0550333888", name="مالك", password="pass")
        self.client.force_login(self.owner)

    def test_owner_toggles_the_stop_from_settings_and_it_is_audited(self):
        url = reverse("reports:platform_settings")
        page = self.client.get(url)
        self.assertContains(page, 'id="salesStopBox"')
        form, formset = page.context["form"], page.context["storage_options_formset"]
        data = {name: form[name].value() for name in form.fields}
        data = {key: value for key, value in data.items() if value not in (None, False)}
        for bound in [formset.management_form, *formset.forms]:
            for field in bound:
                value = field.value()
                if value not in (None, False):
                    data[field.html_name] = value
        data["purchases_closed"] = "on"

        self.assertRedirects(self.client.post(url, data), url)

        self.assertTrue(sales_state().purchases_closed)
        log = AuditLog.objects.get(model_name="PlatformSettings", object_repr="إيقاف التسجيل والشراء")
        self.assertEqual(log.changes["before"]["purchases_closed"], False)
        self.assertEqual(log.changes["after"]["purchases_closed"], True)

    def test_settings_page_is_owner_only(self):
        self._login(self.manager)

        self.assertNotEqual(self.client.get(reverse("reports:platform_settings")).status_code, 200)

    def test_owner_renewal_still_works_with_a_warning(self):
        set_sales(purchases=True)
        self._expire()

        response = self.client.post(
            reverse("reports:platform_subscription_renew", args=[self.subscription.pk]), follow=True
        )

        self.subscription.refresh_from_db()
        self.assertFalse(self.subscription.is_expired)
        self.assertContains(response, "استثناءً إداريًا")

    def test_owner_pages_show_the_stop_notice(self):
        set_sales(purchases=True)
        for url in (
            reverse("reports:platform_subscriptions_list"),
            reverse("reports:platform_subscription_add"),
            reverse("reports:platform_subscription_detail", args=[self.subscription.pk]),
            reverse("reports:platform_school_addition_requests"),
        ):
            with self.subTest(url=url):
                self.assertContains(self.client.get(url), "استثناء إداري")

    def test_subscription_offers_are_not_generated(self):
        set_sales(purchases=True)

        with patch("reports.views.conversions.generate_conversion_draft") as draft:
            self.client.post(
                reverse("reports:platform_conversion_generate", args=[self.school.pk]),
                {"objective": "renew", "tone": "friendly"},
            )

        draft.assert_not_called()


@override_settings(
    SUBSCRIPTION_EXPIRY_REMINDER_ENABLED=True,
    SUBSCRIPTION_EXPIRY_REMINDER_EMAIL_ENABLED=True,
    SUBSCRIPTION_EXPIRY_REMINDER_DAYS=[14, 7, 3, 1],
)
class ClosingReminderTests(SalesStopBase):
    def test_school_reminder_asks_to_download_not_renew(self):
        set_sales(purchases=True)
        self._end_subscription_on(self.today + timedelta(days=7))

        check_subscription_expiry_task()

        notice = Notification.objects.latest("pk")
        self.assertIn("خلال 7 أيام", notice.message)
        self.assertIn("التجديد غير متاح", notice.message)
        message = mail.outbox[0]
        html = message.alternatives[0][0]
        for body in (message.body, html):
            self.assertIn(reverse("reports:school_data_export"), body)
            self.assertNotIn("يرجى تجديد", body)
            self.assertNotIn("أكمل التجديد", body)

    def test_school_reminder_is_unchanged_while_sales_are_open(self):
        self._end_subscription_on(self.today + timedelta(days=7))

        check_subscription_expiry_task()

        self.assertIn("يرجى تجديد الاشتراك", mail.outbox[0].body)

    def test_personal_reminder_points_to_the_years_export(self):
        set_sales(purchases=True)
        _, _, subscription = self._workspace()
        PersonalSubscription.objects.filter(pk=subscription.pk).update(
            end_date=self.today + timedelta(days=7)
        )

        check_personal_subscription_expiry_task()

        self.assertIn(reverse("personal:years"), mail.outbox[0].body)
        self.assertNotIn("لتجديدها", mail.outbox[0].body)


class AssistantTests(SalesStopBase):
    def _context(self):
        from reports.mansour_assistant import _dynamic_context

        return _dynamic_context([SimpleNamespace(title="ع", text="ن", url="/")], [])

    def test_assistant_is_told_not_to_sell(self):
        self.assertNotIn("التسجيل الجديد متوقف", self._context())
        set_sales(purchases=True)
        self.assertIn("التسجيل الجديد متوقف", self._context())
