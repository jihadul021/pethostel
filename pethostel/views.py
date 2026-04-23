# Django core imports
from django.contrib import auth, messages
from django.contrib.auth.models import Group, User
from django.contrib.auth.decorators import login_required
from django.contrib.auth.password_validation import validate_password
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.mail import EmailMessage
from django.db import transaction
from django.db.models import Q, Sum
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.dateparse import parse_date
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

# Python standard library imports
import io
import logging
import os
import re
from datetime import date, datetime, timedelta
from functools import wraps
from pathlib import Path

# Local app imports
from .forms import EmployeeForm, PetForm
from .models import EmployeeReg, PetRegistration, UserProfile, Room, Booking

# ReportLab imports
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import letter, A4
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
from reportlab.lib.units import inch

try:
    import stripe
except ImportError:
    stripe = None

logger = logging.getLogger(__name__)

ROLE_ADMIN = 'Admin'
ROLE_STAFF = 'Staff'
ROLE_CUSTOMER = 'Customer'
LOGIN_MAX_ATTEMPTS = 5
LOGIN_LOCKOUT_SECONDS = 15 * 60
ACTIVE_BOOKING_STATUSES = [Booking.Status.PENDING, Booking.Status.CONFIRMED]
DEFAULT_ROOM_CONFIG = {
    'Normal': {'capacity': 2, 'price': 400},
    'Standard': {'capacity': 4, 'price': 500},
    'Premium': {'capacity': 6, 'price': 700},
}
PAYMENT_METHODS = {'Cash', 'Card'}
STRIPE_CURRENCY = os.getenv('STRIPE_CURRENCY', 'bdt').strip().lower() or 'bdt'
STRIPE_SECRET_KEY = os.getenv('STRIPE_SECRET_KEY', '').strip()
STRIPE_WEBHOOK_SECRET = os.getenv('STRIPE_WEBHOOK_SECRET', '').strip()
LOG_FILE_PATH = Path('/tmp/pethostel.log')
_RECENT_LOG_MESSAGE_RE = re.compile(
    r'^(?P<level>\w+)\s+'
    r'(?P<timestamp>\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2},\d{3})\s+'
    r'(?P<logger>\S+)\s+'
    r'(?P<message>.*)$'
)
_RECENT_LOG_EVENT_PREFIXES = (
    'login_failed',
    'booking_created',
    'booking_confirmed',
    'booking_cancelled',
    'payment_completed',
)

if stripe is not None and STRIPE_SECRET_KEY:
    stripe.api_key = STRIPE_SECRET_KEY


# ─────────────────────────────────────────────
#  Role helpers
# ─────────────────────────────────────────────

def _user_role_names(user):
    if not user.is_authenticated:
        return set()
    return set(user.groups.values_list('name', flat=True))


def _has_role(user, *roles):
    if not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    role_names = _user_role_names(user)
    if user.is_staff:
        role_names = role_names | {ROLE_STAFF}
    return bool(role_names.intersection(set(roles)))


def _is_staff_user(user):
    return bool(user.is_authenticated and (user.is_staff or user.groups.filter(name=ROLE_STAFF).exists()))


def _is_admin_user(user):
    return bool(user.is_authenticated and (user.is_superuser or user.groups.filter(name=ROLE_ADMIN).exists()))


def _employee_defaults_from_user(user):
    profile = getattr(user, 'userprofile', None)
    display_name = (f'{user.first_name} {user.last_name}').strip() or user.username
    return {
        'name': display_name,
        'gender': 'Other',
        'email': user.email,
        'phone': getattr(profile, 'phone_number', '') or 'N/A',
        'address': getattr(profile, 'address', '') or 'N/A',
        'role': 'Staff',
        'is_active': True,
    }


def _sync_employee_record_from_user(user):
    EmployeeReg.objects.update_or_create(
        email=user.email,
        defaults=_employee_defaults_from_user(user),
    )


def _require_roles(*roles):
    def decorator(view_func):
        @wraps(view_func)
        def wrapped(request, *args, **kwargs):
            if not request.user.is_authenticated:
                return redirect('login')
            if not _has_role(request.user, *roles):
                raise PermissionDenied
            return view_func(request, *args, **kwargs)
        return wrapped
    return decorator


# ─────────────────────────────────────────────
#  Request / input helpers
# ─────────────────────────────────────────────

def _get_client_ip(request):
    forwarded = request.META.get('HTTP_X_FORWARDED_FOR')
    if forwarded:
        return forwarded.split(',')[0].strip()
    return request.META.get('REMOTE_ADDR', 'unknown')


def _login_cache_key(username, ip_address):
    return f'login_attempts:{ip_address}:{username.lower()}'


def _record_login_attempt(username, ip_address, success=False):
    cache_key = _login_cache_key(username, ip_address)
    if success:
        cache.delete(cache_key)
        return 0
    attempts = cache.get(cache_key, 0) + 1
    cache.set(cache_key, attempts, timeout=LOGIN_LOCKOUT_SECONDS)
    return attempts


def _parse_post_date(request, field_name):
    raw_value = request.POST.get(field_name, '').strip()
    parsed_value = parse_date(raw_value)
    if not parsed_value:
        raise ValidationError({field_name: 'Enter a valid date in YYYY-MM-DD format.'})
    return parsed_value


def _parse_positive_int(request, field_name, minimum=1, maximum=None):
    raw_value = request.POST.get(field_name, '').strip()
    if raw_value == '':
        raise ValidationError({field_name: 'This field is required.'})
    try:
        value = int(raw_value)
    except (TypeError, ValueError):
        raise ValidationError({field_name: 'Enter a valid number.'})
    if value < minimum:
        raise ValidationError({field_name: f'Ensure this value is greater than or equal to {minimum}.'})
    if maximum is not None and value > maximum:
        raise ValidationError({field_name: f'Ensure this value is less than or equal to {maximum}.'})
    return value


def _parse_price(request, field_name):
    return _parse_positive_int(request, field_name, minimum=0)


def _normalize_category(category):
    value = (category or '').strip()
    mapping = {
        'normal': 'Normal',
        'standard': 'Standard',
        'premium': 'Premium',
        'Normal': 'Normal',
        'Standard': 'Standard',
        'Premium': 'Premium',
    }
    return mapping.get(value, value)


# ─────────────────────────────────────────────
#  Room / booking business logic helpers
# ─────────────────────────────────────────────

def _get_room(category):
    category = _normalize_category(category)
    if not category:
        raise ValidationError({'category': 'This field is required.'})
    room = Room.objects.filter(category=category).first()
    if room is None:
        defaults = DEFAULT_ROOM_CONFIG.get(category)
        if defaults is None:
            raise ValidationError({'category': 'Select a valid room category.'})
        room = Room.objects.create(category=category, total_rooms=0, **defaults)
    return room


def _get_active_overlaps(category, checkin, checkout, locked=False):
    queryset = Booking.objects.filter(
        room_category=category,
        status__in=ACTIVE_BOOKING_STATUSES,
        check_in_date__lt=checkout,
        check_out_date__gt=checkin,
    )
    return queryset.select_for_update() if locked else queryset


def _booking_duration(checkin, checkout):
    duration = (checkout - checkin).days
    if duration <= 0:
        raise ValidationError({'check_out_date': 'Check-out date must be after check-in date.'})
    return duration


def _calculate_booking_cost(room, pet_count, checkin, checkout):
    duration = _booking_duration(checkin, checkout)
    return room.price * pet_count * duration


def _assert_booking_capacity(category, checkin, checkout, requested_pets, locked=False):
    room = _get_room(category)
    occupied_pets = (
        _get_active_overlaps(category, checkin, checkout, locked=locked)
        .aggregate(total=Sum('number_of_pets'))['total'] or 0
    )
    if occupied_pets + requested_pets > room.capacity * room.total_rooms:
        raise ValidationError({'detail': 'Not enough room capacity for the selected dates.'})
    return room


def _room_capacity_total():
    return sum((room.capacity or 0) * (room.total_rooms or 0) for room in Room.objects.all())


def _active_booking_qs():
    return Booking.objects.filter(status__in=ACTIVE_BOOKING_STATUSES)


def _booking_revenue_qs():
    return Booking.objects.filter(status__in=[Booking.Status.CONFIRMED, Booking.Status.COMPLETED])


def _room_occupancy_stats():
    stats = []
    total_capacity = 0
    total_booked = 0
    for room in Room.objects.all().order_by('category'):
        capacity = (room.capacity or 0) * (room.total_rooms or 0)
        booked = (
            _active_booking_qs()
            .filter(room_category=room.category)
            .aggregate(total=Sum('number_of_pets'))['total'] or 0
        )
        available = max(capacity - booked, 0)
        total_capacity += capacity
        total_booked += booked
        stats.append({
            'category': room.category,
            'capacity': capacity,
            'booked': booked,
            'available': available,
            'rate': round((booked / capacity) * 100, 2) if capacity else 0,
        })
    overall_rate = round((total_booked / total_capacity) * 100, 2) if total_capacity else 0
    return stats, total_capacity, total_booked, overall_rate


def _recent_log_lines(limit=25):
    if not LOG_FILE_PATH.exists():
        return []
    try:
        with LOG_FILE_PATH.open('r', encoding='utf-8', errors='ignore') as handle:
            lines = handle.readlines()
        filtered_lines = []
        for line in lines:
            cleaned_line = line.strip()
            if not cleaned_line:
                continue
            match = _RECENT_LOG_MESSAGE_RE.match(cleaned_line)
            message = match.group('message') if match else cleaned_line
            if any(message.startswith(prefix) for prefix in _RECENT_LOG_EVENT_PREFIXES):
                filtered_lines.append(cleaned_line)
        return filtered_lines[-limit:]
    except OSError:
        return []


def _booking_notifications():
    pending = Booking.objects.filter(status=Booking.Status.PENDING).count()
    confirmed_today = Booking.objects.filter(
        status=Booking.Status.CONFIRMED,
        created_at__date=timezone.localdate(),
    ).count()
    completed = Booking.objects.filter(status=Booking.Status.COMPLETED).count()
    return [
        f'{pending} booking(s) awaiting confirmation',
        f'{confirmed_today} booking(s) confirmed today',
        f'{completed} booking(s) completed overall',
    ]


def _availability_for_day(target_date):
    categories = []
    total_capacity = 0
    total_booked = 0
    for room in Room.objects.all().order_by('category'):
        capacity = (room.capacity or 0) * (room.total_rooms or 0)
        booked = (
            _active_booking_qs()
            .filter(
                room_category=room.category,
                check_in_date__lte=target_date,
                check_out_date__gt=target_date,
            )
            .aggregate(total=Sum('number_of_pets'))['total'] or 0
        )
        available = max(capacity - booked, 0)
        total_capacity += capacity
        total_booked += booked
        categories.append({
            'category': room.category,
            'capacity': capacity,
            'booked': booked,
            'available': available,
        })
    overlapping = (
        _active_booking_qs()
        .filter(check_in_date__lte=target_date, check_out_date__gt=target_date)
        .select_related('customer')
        .order_by('-created_at')
    )
    return categories, total_capacity, total_booked, list(overlapping)


def _calendar_days(center_date, days=30):
    start_date = center_date - timedelta(days=7)
    return [start_date + timedelta(days=offset) for offset in range(days)]


# ─────────────────────────────────────────────
#  Payment helpers
# ─────────────────────────────────────────────

def _validate_payment_method(raw_value):
    value = (raw_value or '').strip()
    if value not in PAYMENT_METHODS:
        raise ValidationError({'payment_method': 'Select a valid payment method.'})
    return value


def _stripe_ready():
    return stripe is not None and bool(STRIPE_SECRET_KEY)


def _booking_amount_in_minor_units(booking):
    return int(booking.cost) * 100


def _stripe_checkout_success_url(request, booking):
    return (
        request.build_absolute_uri(reverse('booking_success', args=[booking.id]))
        + '?session_id={CHECKOUT_SESSION_ID}'
    )


def _stripe_checkout_cancel_url(request, booking):
    return (
        request.build_absolute_uri(reverse('booking_success', args=[booking.id]))
        + '?stripe_cancelled=1'
    )


def _create_stripe_checkout_session(request, booking):
    if not _stripe_ready():
        raise ValidationError({'payment_method': 'Stripe is not configured on this server.'})
    session = stripe.checkout.Session.create(
        mode='payment',
        client_reference_id=str(booking.id),
        metadata={
            'booking_id': str(booking.id),
            'user_id': str(request.user.id),
        },
        payment_method_types=['card'],
        line_items=[{
            'price_data': {
                'currency': STRIPE_CURRENCY,
                'product_data': {
                    'name': f'Pet Hostel booking #{booking.id}',
                    'description': f'Booking from {booking.check_in_date} to {booking.check_out_date}',
                },
                'unit_amount': _booking_amount_in_minor_units(booking),
            },
            'quantity': 1,
        }],
        success_url=_stripe_checkout_success_url(request, booking),
        cancel_url=_stripe_checkout_cancel_url(request, booking),
    )
    checkout_url = getattr(session, 'url', '') or session.get('url')
    if not checkout_url:
        raise ValidationError({'payment_method': 'Stripe checkout session could not be created.'})
    return session


def _retrieve_stripe_checkout_session(session_id):
    if not _stripe_ready():
        raise ValidationError({'payment_method': 'Stripe is not configured on this server.'})
    return stripe.checkout.Session.retrieve(session_id)


def _finalize_stripe_session(session):
    booking_reference = (
        getattr(session, 'client_reference_id', '')
        or getattr(session, 'metadata', {}).get('booking_id', '')
    )
    if not booking_reference:
        raise ValidationError({'payment_method': 'Stripe session is missing the booking reference.'})

    booking = get_object_or_404(Booking, id=booking_reference)
    if getattr(session, 'payment_status', '') != 'paid':
        return booking
    if booking.payment_status != Booking.PaymentStatus.PAID:
        booking.payment_status = Booking.PaymentStatus.PAID
        booking.payment_method = 'Card'
        booking.status = Booking.Status.CONFIRMED
        booking.save(update_fields=['payment_status', 'payment_method', 'status'])
        logger.info(
            'payment_completed booking_id=%s user_id=%s method=Card source=stripe',
            booking.id, booking.customer_id,
        )
    return booking


# ─────────────────────────────────────────────
#  Email helpers
# ─────────────────────────────────────────────

def _send_booking_confirmation_email(booking):
    """
    Send an instant plain-text confirmation email right after a booking is created.
    No PDF attached here — the customer can download the receipt separately.
    Called inside confirm_booking(), inside the atomic block, after the booking is saved.
    Uses fail_silently=True so an SMTP error never breaks the booking flow.
    """
    if not booking.customer.email:
        return

    subject = f"Pet Hostel - Booking Received #{booking.id}"
    message = (
        f"Dear {booking.customer.first_name},\n\n"
        f"Thank you for booking at Pet Hostel! We have received your reservation.\n\n"
        f"─────────────────────────────\n"
        f"Booking ID    : #{booking.id}\n"
        f"Check-in      : {booking.check_in_date}\n"
        f"Check-out     : {booking.check_out_date}\n"
        f"Room Category : {booking.room_category}\n"
        f"No. of Pets   : {booking.number_of_pets}\n"
        f"Total Cost    : TK {booking.cost}\n"
        f"Status        : {booking.status}\n"
        f"─────────────────────────────\n\n"
        f"Your booking is currently pending confirmation by our staff.\n"
        f"You can log in to your account to track status and download your PDF receipt.\n\n"
        f"If you have any questions, please contact us at info@pethostel.com\n\n"
        f"Best regards,\n"
        f"Pet Hostel Team\n"
        f"📞 017000000000  |  📍 H12, Central Road, Dhanmondi, Dhaka"
    )

    try:
        email = EmailMessage(subject=subject, body=message, to=[booking.customer.email])
        email.send(fail_silently=True)
        logger.info('confirmation_email_sent booking_id=%s to=%s', booking.id, booking.customer.email)
    except Exception as exc:
        # Log but never crash the booking flow
        logger.warning('confirmation_email_failed booking_id=%s error=%s', booking.id, exc)


def _send_booking_email_with_pdf(booking, pdf_bytes):
    """
    Send booking receipt email with PDF attached.
    Called only from download_receipt() — NOT on booking creation.
    """
    if not booking.customer.email:
        return

    subject = f"Pet Hostel - Booking Receipt #{booking.id}"
    message = (
        f"Dear {booking.customer.first_name},\n\n"
        f"Please find your booking receipt attached as a PDF.\n\n"
        f"Booking ID    : #{booking.id}\n"
        f"Check-in      : {booking.check_in_date}\n"
        f"Check-out     : {booking.check_out_date}\n"
        f"Room Category : {booking.room_category}\n"
        f"No. of Pets   : {booking.number_of_pets}\n"
        f"Total Cost    : TK {booking.cost}\n\n"
        f"If you have any questions, reply to this email.\n\n"
        f"Best regards,\n"
        f"Pet Hostel Team"
    )

    try:
        email = EmailMessage(subject=subject, body=message, to=[booking.customer.email])
        email.attach(f"Pet_Hostel_Receipt_{booking.id}.pdf", pdf_bytes, 'application/pdf')
        email.send(fail_silently=True)
        logger.info('receipt_email_sent booking_id=%s to=%s', booking.id, booking.customer.email)
    except Exception as exc:
        logger.warning('receipt_email_failed booking_id=%s error=%s', booking.id, exc)


# ─────────────────────────────────────────────
#  Views
# ─────────────────────────────────────────────

def home(request):
    pets = PetRegistration.objects.filter(owner_id=request.user.id)
    return render(request, 'home.html', {'pets': pets})


def services(request):
    return render(request, 'services.html')


@login_required
@_require_roles(ROLE_ADMIN)
def add_room(request):
    if request.method == 'POST':
        try:
            category = _normalize_category(request.POST.get('category', ''))
            count = _parse_positive_int(request, 'count')
            room = _get_room(category)
        except ValidationError as exc:
            messages.error(request, next(iter(exc.message_dict.values()))[0])
            return redirect('add room')

        room.total_rooms += count
        room.save(update_fields=['total_rooms'])
        return redirect('room')

    return render(request, 'add_room.html')


@login_required
@_require_roles(ROLE_ADMIN)
def remove_room(request):
    if request.method == 'POST':
        try:
            category = _normalize_category(request.POST.get('category', ''))
            count = _parse_positive_int(request, 'count')
            room = _get_room(category)
            if count > room.total_rooms:
                raise ValidationError({'count': 'Room count cannot become negative.'})
        except ValidationError as exc:
            messages.error(request, next(iter(exc.message_dict.values()))[0])
            return redirect('remove room')

        room.total_rooms -= count
        room.save(update_fields=['total_rooms'])
        return redirect('room')

    return render(request, 'remove_room.html')


@login_required
@_require_roles(ROLE_ADMIN)
def room_info(request):
    room = Room.objects.all()
    bookings = Booking.objects.all()
    return render(request, 'room.html', {'room': room, 'bookings': bookings})


@login_required
@_require_roles(ROLE_ADMIN)
def pricechange(request):
    if request.method == 'POST':
        try:
            category = _normalize_category(request.POST.get('category', ''))
            new_price = _parse_price(request, 'price')
            room = _get_room(category)
        except ValidationError as exc:
            messages.error(request, next(iter(exc.message_dict.values()))[0])
            return redirect('price change')

        room.price = new_price
        room.save(update_fields=['price'])
        return redirect('room')

    return render(request, 'price_change.html')


# ── Authentication ──────────────────────────

def login(request):
    if request.method == "POST":
        username = request.POST.get('username', '').strip()
        password = request.POST.get('password', '')
        client_ip = _get_client_ip(request)
        attempts = cache.get(_login_cache_key(username, client_ip), 0)
        if attempts >= LOGIN_MAX_ATTEMPTS:
            logger.warning('login_locked username=%s ip=%s attempts=%s', username, client_ip, attempts)
            messages.error(request, 'Too many login attempts. Please try again later.')
            return render(request, 'login.html')

        user = auth.authenticate(username=username, password=password)
        if user is not None:
            if user.groups.filter(name=ROLE_STAFF).exists() and not user.is_staff:
                user.is_staff = True
                user.save(update_fields=['is_staff'])
            if not user.is_staff and not user.is_superuser and not user.groups.exists():
                customer_group, _ = Group.objects.get_or_create(name=ROLE_CUSTOMER)
                user.groups.add(customer_group)
            auth.login(request, user)
            _record_login_attempt(username, client_ip, success=True)
            logger.info('login_success username=%s ip=%s user_id=%s', username, client_ip, user.id)
            return redirect('/')
        else:
            attempts = _record_login_attempt(username, client_ip, success=False)
            logger.warning('login_failed username=%s ip=%s attempts=%s', username, client_ip, attempts)
            messages.info(request, 'Invalid credentials')
            return render(request, 'login.html')

    elif request.user.is_authenticated:
        return redirect('/')
    return render(request, 'login.html')


def logout(request):
    auth.logout(request)
    return redirect('/')


# ── Employees ───────────────────────────────

@login_required
@_require_roles(ROLE_ADMIN)
def employee_list(request):
    staff_users = (
        User.objects.select_related('userprofile')
        .prefetch_related('groups')
        .filter(is_staff=True)
        .exclude(is_superuser=True)
        .order_by('username')
    )
    for staff_user in staff_users:
        _sync_employee_record_from_user(staff_user)
    employees = EmployeeReg.objects.filter(is_active=True).order_by('name')
    return render(request, 'employee_list.html', {'employees': employees, 'staff_users': staff_users})


@login_required
@_require_roles(ROLE_ADMIN)
def employee_add(request):
    if request.method == 'POST':
        form = EmployeeForm(request.POST)
        if form.is_valid():
            form.save()
            return redirect('employee_list')
    else:
        form = EmployeeForm()
    return render(request, 'employee_add.html', {'form': form})


@login_required
@_require_roles(ROLE_ADMIN)
def remove_employee(request, employee_id):
    employee = get_object_or_404(EmployeeReg, pk=employee_id)
    employee.is_active = False
    employee.save()
    return redirect('employee_list')


# ── Customers ───────────────────────────────

def register(request):
    if request.method == 'POST':
        fname = request.POST.get('fname', '').strip()
        lname = request.POST.get('lname', '').strip()
        username = request.POST.get('username', '').strip()
        email = request.POST.get('email', '').strip()
        phone = request.POST.get('phone', '').strip()
        birth_raw = request.POST.get('birth', '').strip()
        birth = parse_date(birth_raw) if birth_raw else None
        address = request.POST.get('address', '').strip()
        password = request.POST.get('passwrd', '')

        if not all([fname, lname, username, email, phone, birth_raw, address, password]):
            messages.error(request, 'All registration fields are required.')
            return render(request, 'register.html')
        if birth_raw and not birth:
            messages.error(request, 'Enter a valid birth date.')
            return render(request, 'register.html')
        if User.objects.filter(username=username).exists():
            messages.info(request, 'Username already in use')
            return render(request, 'register.html')

        try:
            validate_password(password)
        except ValidationError as exc:
            messages.error(request, '; '.join(exc.messages))
            return render(request, 'register.html')

        user = User.objects.create_user(
            first_name=fname, last_name=lname,
            email=email, password=password, username=username,
        )
        UserProfile.objects.create(user=user, phone_number=phone, birthdate=birth, address=address)
        customer_group, _ = Group.objects.get_or_create(name=ROLE_CUSTOMER)
        user.groups.add(customer_group)

        user = auth.authenticate(username=username, password=password)
        if user is not None:
            auth.login(request, user)
            return redirect('/')

    elif request.user.is_authenticated:
        return redirect('/')
    return render(request, 'register.html')


@login_required
@_require_roles(ROLE_ADMIN)
def customers(request):
    users = (
        User.objects.select_related('userprofile')
        .prefetch_related('groups')
        .filter(is_staff=False)
    )
    pets = PetRegistration.objects.all()
    bookings = Booking.objects.all()
    return render(request, 'customers.html', {
        'users': users,
        'pets': pets,
        'bookings': bookings,
        'staff_group_name': ROLE_STAFF,
    })


@login_required
@_require_roles(ROLE_ADMIN)
@require_POST
def toggle_staff_role(request, user_id):
    target_user = get_object_or_404(User, pk=user_id)
    if target_user.is_superuser:
        messages.error(request, 'Superuser role cannot be changed here.')
        return redirect('customers')

    staff_group, _ = Group.objects.get_or_create(name=ROLE_STAFF)
    customer_group, _ = Group.objects.get_or_create(name=ROLE_CUSTOMER)

    if target_user.is_staff:
        target_user.is_staff = False
        target_user.groups.remove(staff_group)
        target_user.groups.add(customer_group)
        target_user.save(update_fields=['is_staff'])
        EmployeeReg.objects.filter(email=target_user.email).update(is_active=False)
        messages.success(request, f'{target_user.username} is no longer a staff member.')
        logger.info('role_changed username=%s role=customer changed_by=%s', target_user.username, request.user.username)
        return redirect('customers')
    else:
        target_user.is_staff = True
        target_user.groups.add(staff_group)
        target_user.save(update_fields=['is_staff'])
        _sync_employee_record_from_user(target_user)
        messages.success(request, f'{target_user.username} is now staff.')
        logger.info('role_changed username=%s role=staff changed_by=%s', target_user.username, request.user.username)
        return redirect('employee_list')


@login_required
@_require_roles(ROLE_CUSTOMER)
def pet(request):
    if request.method == 'POST':
        form = PetForm(request.POST)
        if form.is_valid():
            pet_obj = form.save(commit=False)
            pet_obj.owner = request.user
            pet_obj.save()
            return redirect('/')
    else:
        form = PetForm()
    return render(request, 'petregister.html', {'form': form})


# ── Search & Booking ─────────────────────────

def search(request):
    return render(request, 'search.html')


@login_required
@_require_roles(ROLE_CUSTOMER)
def confirm_booking(request):
    if request.method == 'POST':
        try:
            checkin = _parse_post_date(request, 'checkin')
            checkout = _parse_post_date(request, 'checkout')
            requested_petcount = _parse_positive_int(request, 'petcount')
            category = _normalize_category(request.POST.get('category', ''))

            with transaction.atomic():
                room = _assert_booking_capacity(category, checkin, checkout, requested_petcount, locked=True)
                cost = _calculate_booking_cost(room, requested_petcount, checkin, checkout)
                booking = Booking.objects.create(
                    check_in_date=checkin,
                    check_out_date=checkout,
                    number_of_pets=requested_petcount,
                    room_category=category,
                    cost=cost,
                    customer=request.user,
                    status=Booking.Status.PENDING,
                )
                booking.pets.clear()
                logger.info('booking_created booking_id=%s user_id=%s', booking.id, request.user.id)

            # ── Send confirmation email instantly after booking is saved ──
            _send_booking_confirmation_email(booking)

        except ValidationError as exc:
            for error_list in exc.message_dict.values():
                messages.error(request, error_list[0])
                break
            logger.warning('booking_creation_failed user_id=%s errors=%s', request.user.id, exc.message_dict)
            return redirect('search')

        return redirect('booking_success', booking_id=booking.id)
    return redirect('search')


def availability(request):
    if request.method == 'POST':
        try:
            checkin = _parse_post_date(request, 'check_in')
            checkout = _parse_post_date(request, 'check_out')
            petnumber = _parse_positive_int(request, 'pet_number')
            category = _normalize_category(request.POST.get('room_type', ''))

            if checkin < timezone.localdate():
                raise ValidationError({'check_in': 'Check-in date cannot be in the past.'})

            room = _assert_booking_capacity(category, checkin, checkout, petnumber)
            room_price = _calculate_booking_cost(room, petnumber, checkin, checkout)

        except ValidationError as exc:
            for error_list in exc.message_dict.values():
                messages.error(request, error_list[0])
                break
            logger.warning('availability_failed errors=%s', exc.message_dict)
            return redirect('search')

        context = {
            'checkin': checkin,
            'checkout': checkout,
            'petcount': petnumber,
            'category': category,
            'pets': PetRegistration.objects.filter(owner_id=request.user.id).order_by('name'),
            'cost': room_price,
        }
        return render(request, 'booking.html', context)

    return redirect('search')


@login_required
def bookinglist(request):
    if _has_role(request.user, ROLE_ADMIN, ROLE_STAFF):
        bookings = (
            Booking.objects.select_related('customer')
            .prefetch_related('pets')
            .order_by('-id')
        )
    else:
        bookings = (
            Booking.objects.filter(customer=request.user)
            .select_related('customer')
            .prefetch_related('pets')
            .order_by('-id')
        )
    return render(request, 'booking_info.html', {
        'bookings': bookings,
        'can_manage_bookings': _has_role(request.user, ROLE_ADMIN, ROLE_STAFF),
    })


@login_required
def booking_success(request, booking_id):
    booking = get_object_or_404(Booking, id=booking_id)
    if booking.customer != request.user and not _has_role(request.user, ROLE_ADMIN, ROLE_STAFF):
        raise PermissionDenied

    session_id = request.GET.get('session_id', '').strip()
    if session_id and booking.payment_status != Booking.PaymentStatus.PAID:
        try:
            session = _retrieve_stripe_checkout_session(session_id)
            if str(getattr(session, 'client_reference_id', '')) != str(booking.id):
                raise PermissionDenied
            booking = _finalize_stripe_session(session)
            if booking.payment_status == Booking.PaymentStatus.PAID:
                messages.success(request, f'Stripe payment completed for booking #{booking.id}.')
        except PermissionDenied:
            raise
        except ValidationError as exc:
            messages.error(request, next(iter(exc.message_dict.values()))[0])
        except Exception:
            messages.error(request, 'Stripe payment could not be verified. Please contact support.')

    return render(request, 'success.html', {
        'booking': booking,
        'can_manage_bookings': _has_role(request.user, ROLE_ADMIN, ROLE_STAFF),
        'payment_methods': sorted(PAYMENT_METHODS),
        'stripe_session_id': session_id,
        'stripe_payment_pending': bool(session_id) and booking.payment_status != Booking.PaymentStatus.PAID,
    })


@login_required
def booking_payment_status(request, booking_id):
    booking = get_object_or_404(Booking, id=booking_id)
    if booking.customer != request.user and not _has_role(request.user, ROLE_ADMIN, ROLE_STAFF):
        raise PermissionDenied
    return JsonResponse({
        'booking_id': booking.id,
        'status': booking.status,
        'payment_status': booking.payment_status,
        'payment_method': booking.payment_method,
    })


@login_required
@_require_roles(ROLE_ADMIN)
def admin_dashboard(request):
    bookings = Booking.objects.all().select_related('customer')
    rooms = Room.objects.all().order_by('category')
    room_stats, total_capacity, total_booked, occupancy_rate = _room_occupancy_stats()
    revenue = _booking_revenue_qs().aggregate(total=Sum('cost'))['total'] or 0
    total_bookings = bookings.count()
    popular_category = (
        _active_booking_qs()
        .values('room_category')
        .annotate(total=Sum('number_of_pets'))
        .order_by('-total', 'room_category')
        .first()
    )
    popular_category_name = popular_category['room_category'] if popular_category else 'N/A'
    pending_bookings = bookings.filter(status=Booking.Status.PENDING).count()
    notifications = _booking_notifications()
    return render(request, 'admin_dashboard.html', {
        'total_revenue': revenue,
        'total_bookings': total_bookings,
        'total_capacity': total_capacity,
        'total_booked': total_booked,
        'occupancy_rate': occupancy_rate,
        'popular_category': popular_category_name,
        'room_stats': room_stats,
        'notifications': notifications,
        'recent_logs': _recent_log_lines(),
        'pending_bookings': pending_bookings,
        'recent_bookings': bookings.order_by('-created_at')[:10],
    })


@login_required
@_require_roles(ROLE_ADMIN, ROLE_STAFF)
def availability_calendar(request):
    raw_date = request.GET.get('date', '').strip()
    selected_date = parse_date(raw_date) if raw_date else timezone.localdate()
    if raw_date and not selected_date:
        messages.error(request, 'Enter a valid date.')
        return redirect('availability calendar')

    calendar_days = _calendar_days(selected_date, days=30)
    categories, total_capacity, total_booked, overlapping_bookings = _availability_for_day(selected_date)
    return render(request, 'availability_calendar.html', {
        'selected_date': selected_date,
        'calendar_days': calendar_days,
        'categories': categories,
        'total_capacity': total_capacity,
        'total_booked': total_booked,
        'available_total': max(total_capacity - total_booked, 0),
        'overlapping_bookings': overlapping_bookings,
    })


@login_required
@_require_roles(ROLE_ADMIN, ROLE_STAFF)
@require_POST
def confirm_booking_status(request, booking_id):
    booking = get_object_or_404(Booking, id=booking_id)
    if booking.status == Booking.Status.CANCELLED:
        messages.error(request, 'Cancelled bookings cannot be confirmed.')
        return redirect('booking list')
    booking.status = Booking.Status.CONFIRMED
    booking.save(update_fields=['status'])
    logger.info('booking_confirmed booking_id=%s user_id=%s', booking.id, request.user.id)
    messages.success(request, f'Booking #{booking.id} confirmed.')
    return redirect('booking list')


@login_required
@_require_roles(ROLE_CUSTOMER, ROLE_ADMIN, ROLE_STAFF)
@require_POST
def pay_booking(request, booking_id):
    booking = get_object_or_404(Booking, id=booking_id)
    if booking.customer_id != request.user.id and not _has_role(request.user, ROLE_ADMIN, ROLE_STAFF):
        raise PermissionDenied
    if booking.status == Booking.Status.COMPLETED:
        messages.info(request, 'Completed bookings are already closed.')
        return redirect('booking_success', booking_id=booking.id)
    if booking.status == Booking.Status.CANCELLED:
        messages.info(request, 'Cancelled bookings cannot be paid.')
        return redirect('booking_success', booking_id=booking.id)
    if booking.payment_status == Booking.PaymentStatus.PAID:
        messages.info(request, 'This booking is already paid.')
        return redirect('booking_success', booking_id=booking.id)

    try:
        payment_method = _validate_payment_method(request.POST.get('payment_method', ''))
        if payment_method == 'Card':
            session = _create_stripe_checkout_session(request, booking)
            return redirect(session.url)
    except ValidationError as exc:
        messages.error(request, next(iter(exc.message_dict.values()))[0])
        return redirect('booking_success', booking_id=booking.id)

    booking.payment_method = payment_method
    booking.save(update_fields=['payment_method'])
    if payment_method == 'Cash':
        messages.success(request, f'Cash selected for booking #{booking.id}. Payment remains unpaid until received.')
    logger.info(
        'payment_selected booking_id=%s user_id=%s method=%s paid=%s',
        booking.id, request.user.id, payment_method, booking.payment_status,
    )
    return redirect('booking_success', booking_id=booking.id)


@csrf_exempt
@require_POST
def stripe_webhook(request):
    if not _stripe_ready() or not STRIPE_WEBHOOK_SECRET:
        return HttpResponse(status=400)

    payload = request.body.decode('utf-8')
    signature = request.META.get('HTTP_STRIPE_SIGNATURE', '')

    try:
        event = stripe.Webhook.construct_event(payload, signature, STRIPE_WEBHOOK_SECRET)
    except Exception:
        return HttpResponse(status=400)

    event_type = event.get('type')
    if event_type in {'checkout.session.completed', 'checkout.session.async_payment_succeeded'}:
        session = event.get('data', {}).get('object', {})
        try:
            _finalize_stripe_session(session)
        except ValidationError:
            return HttpResponse(status=400)

    return HttpResponse(status=200)


@login_required
@require_POST
def cancel_booking(request, booking_id):
    booking = get_object_or_404(Booking, id=booking_id)
    is_admin_like = _has_role(request.user, ROLE_ADMIN, ROLE_STAFF)
    if not is_admin_like and booking.customer_id != request.user.id:
        raise PermissionDenied
    if booking.payment_status == Booking.PaymentStatus.PAID:
        messages.info(request, 'Paid bookings cannot be cancelled.')
        return redirect('booking_success', booking_id=booking.id)
    if booking.status == Booking.Status.COMPLETED:
        messages.info(request, 'Completed bookings cannot be cancelled.')
        return redirect('booking_success', booking_id=booking.id)
    if not is_admin_like and booking.status != Booking.Status.PENDING:
        messages.info(request, 'Only pending bookings can be cancelled from the customer site.')
        return redirect('booking_success', booking_id=booking.id)
    if booking.status == Booking.Status.CANCELLED:
        messages.info(request, 'This booking is already cancelled.')
        return redirect('booking_success', booking_id=booking.id)

    booking.status = Booking.Status.CANCELLED
    booking.save(update_fields=['status'])
    logger.info('booking_cancelled booking_id=%s user_id=%s', booking.id, request.user.id)
    messages.success(request, f'Booking #{booking.id} cancelled.')
    return redirect('booking list')


@login_required
def download_receipt(request, booking_id):
    """Generate and download PDF receipt, and send receipt email with PDF attached."""
    booking = get_object_or_404(Booking, id=booking_id)
    if booking.customer != request.user and not _has_role(request.user, ROLE_ADMIN, ROLE_STAFF):
        raise PermissionDenied

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4)
    elements = []

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        'CustomTitle',
        parent=styles['Heading1'],
        fontSize=24,
        spaceAfter=30,
        alignment=1,
        textColor=colors.HexColor('#667eea'),
    )
    heading_style = ParagraphStyle(
        'CustomHeading',
        parent=styles['Heading2'],
        fontSize=16,
        spaceAfter=12,
        textColor=colors.HexColor('#333333'),
    )
    normal_style = styles['Normal']
    normal_style.fontSize = 12

    elements.append(Paragraph("Pet Hostel - Booking Receipt", title_style))
    elements.append(Spacer(1, 20))
    elements.append(Paragraph("Booking Confirmation", heading_style))
    elements.append(Spacer(1, 10))

    customer_info = [
        ['Customer Name:', f"{booking.customer.first_name} {booking.customer.last_name}"],
        ['Email:', booking.customer.email],
        ['Phone:', getattr(booking.customer.userprofile, 'phone_number', 'N/A') if hasattr(booking.customer, 'userprofile') else 'N/A'],
        ['Booking Date:', datetime.now().strftime('%Y-%m-%d %H:%M')],
        ['Booking ID:', f"#{booking.id}"],
    ]
    customer_table = Table(customer_info, colWidths=[2 * inch, 3 * inch])
    customer_table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (0, -1), colors.HexColor('#f8f9ff')),
        ('TEXTCOLOR', (0, 0), (0, -1), colors.HexColor('#333333')),
        ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
        ('FONTNAME', (0, 0), (0, -1), 'Helvetica-Bold'),
        ('FONTNAME', (1, 0), (1, -1), 'Helvetica'),
        ('FONTSIZE', (0, 0), (-1, -1), 12),
        ('GRID', (0, 0), (-1, -1), 1, colors.HexColor('#e0e0e0')),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('ROWBACKGROUNDS', (0, 0), (-1, -1), [colors.white, colors.HexColor('#fafbff')]),
    ]))
    elements.append(customer_table)
    elements.append(Spacer(1, 30))

    elements.append(Paragraph("Reservation Details", heading_style))
    elements.append(Spacer(1, 10))

    duration = booking.duration_days()
    cost_per_night = booking.cost // duration if duration else booking.cost

    booking_details = [
        ['Check-in Date:', booking.check_in_date.strftime('%Y-%m-%d')],
        ['Check-out Date:', booking.check_out_date.strftime('%Y-%m-%d')],
        ['Duration:', f"{duration} night{'s' if duration != 1 else ''}"],
        ['Room Category:', booking.room_category.title()],
        ['Number of Pets:', str(booking.number_of_pets)],
        ['Cost per Night:', f"TK {cost_per_night}"],
        ['Booking Status:', booking.status],
    ]
    booking_table = Table(booking_details, colWidths=[2 * inch, 3 * inch])
    booking_table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (0, -1), colors.HexColor('#e8f5e8')),
        ('TEXTCOLOR', (0, 0), (0, -1), colors.HexColor('#333333')),
        ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
        ('FONTNAME', (0, 0), (0, -1), 'Helvetica-Bold'),
        ('FONTNAME', (1, 0), (1, -1), 'Helvetica'),
        ('FONTSIZE', (0, 0), (-1, -1), 12),
        ('GRID', (0, 0), (-1, -1), 1, colors.HexColor('#e0e0e0')),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('ROWBACKGROUNDS', (0, 0), (-1, -1), [colors.white, colors.HexColor('#fafbff')]),
    ]))
    elements.append(booking_table)
    elements.append(Spacer(1, 30))

    total_table = Table(
        [['', 'TOTAL AMOUNT:', f"TK {booking.cost}"]],
        colWidths=[2 * inch, 2 * inch, 1 * inch],
    )
    total_table.setStyle(TableStyle([
        ('BACKGROUND', (1, 0), (-1, -1), colors.HexColor('#4caf50')),
        ('TEXTCOLOR', (1, 0), (-1, -1), colors.white),
        ('ALIGN', (1, 0), (-1, -1), 'CENTER'),
        ('FONTNAME', (1, 0), (-1, -1), 'Helvetica-Bold'),
        ('FONTSIZE', (1, 0), (-1, -1), 14),
        ('GRID', (1, 0), (-1, -1), 2, colors.HexColor('#45a049')),
    ]))
    elements.append(total_table)
    elements.append(Spacer(1, 40))

    elements.append(Paragraph(
        "<b>Pet Hostel Contact Information:</b><br/>"
        "Phone: 017000000000<br/>"
        "Email: info@pethostel.com<br/>"
        "Address: H12, Central Road, Dhanmondi, Dhaka<br/><br/>"
        "<i>Thank you for choosing Pet Hostel - Your pet's second home!</i>",
        normal_style,
    ))

    doc.build(elements)
    pdf = buffer.getvalue()
    buffer.close()

    # Send receipt email with PDF attached (only on download, not on booking creation)
    _send_booking_email_with_pdf(booking, pdf)

    response = HttpResponse(content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="Pet_Hostel_Receipt_{booking.id}.pdf"'
    response.write(pdf)
    return response