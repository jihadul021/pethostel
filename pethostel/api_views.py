import logging

from django.db import transaction
from django.db.models import Q, Sum
from django.shortcuts import get_object_or_404
from rest_framework import permissions, viewsets
from rest_framework.exceptions import ValidationError

from .models import Booking, PetRegistration, Room
from .serializers import BookingSerializer, PetSerializer, RoomSerializer

logger = logging.getLogger(__name__)


class IsStaffOrAdmin(permissions.BasePermission):
    def has_permission(self, request, view):
        user = request.user
        return bool(user and user.is_authenticated and (user.is_staff or user.is_superuser or user.groups.filter(name='Admin').exists() or user.groups.filter(name='Staff').exists()))


class RoomViewSet(viewsets.ModelViewSet):
    serializer_class = RoomSerializer
    queryset = Room.objects.all().order_by('category')
    permission_classes = [permissions.IsAuthenticated]

    def get_permissions(self):
        if self.action in {'create', 'update', 'partial_update', 'destroy'}:
            return [permissions.IsAuthenticated(), IsStaffOrAdmin()]
        return super().get_permissions()


class PetViewSet(viewsets.ModelViewSet):
    serializer_class = PetSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        user = self.request.user
        if user.is_staff or user.is_superuser or user.groups.filter(name__in=['Admin', 'Staff']).exists():
            return PetRegistration.objects.select_related('owner').all().order_by('-created_at')
        return PetRegistration.objects.filter(owner=user).order_by('-created_at')

    def perform_create(self, serializer):
        serializer.save(owner=self.request.user)


class BookingViewSet(viewsets.ModelViewSet):
    serializer_class = BookingSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        user = self.request.user
        queryset = Booking.objects.prefetch_related('pets').select_related('customer').order_by('-created_at')
        if user.is_staff or user.is_superuser or user.groups.filter(name__in=['Admin', 'Staff']).exists():
            return queryset
        return queryset.filter(customer=user)

    def perform_create(self, serializer):
        pets = serializer.validated_data.get('pets', [])
        booking = self._create_booking(serializer, pets)
        logger.info('api_booking_created booking_id=%s user_id=%s', booking.id, self.request.user.id)

    def _create_booking(self, serializer, pets):
        check_in_date = serializer.validated_data['check_in_date']
        check_out_date = serializer.validated_data['check_out_date']
        requested_number_of_pets = serializer.validated_data['number_of_pets']
        room_category = serializer.validated_data['room_category']

        if check_out_date <= check_in_date:
            raise ValidationError({'check_out_date': 'Check-out date must be after check-in date.'})

        room = get_object_or_404(Room, category=room_category)
        duration_days = (check_out_date - check_in_date).days
        cost = room.price * requested_number_of_pets * duration_days

        with transaction.atomic():
            overlapping = Booking.objects.select_for_update().filter(
                room_category=room_category,
                status__in=[Booking.Status.PENDING, Booking.Status.CONFIRMED],
                check_in_date__lt=check_out_date,
                check_out_date__gt=check_in_date,
            )
            total_pets = overlapping.aggregate(total=Sum('number_of_pets'))['total'] or 0
            if total_pets + requested_number_of_pets > room.capacity * room.total_rooms:
                raise ValidationError({'detail': 'This room category is fully booked for the selected dates.'})

            booking = serializer.save(
                customer=self.request.user,
                number_of_pets=requested_number_of_pets,
                cost=cost,
                status=Booking.Status.PENDING,
                payment_status=Booking.PaymentStatus.UNPAID,
                payment_method='',
            )
            if pets:
                booking.pets.set(pets)
            else:
                booking.pets.clear()
            return booking
