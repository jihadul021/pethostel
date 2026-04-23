from rest_framework import serializers

from .models import Booking, PetRegistration, Room


class PetSerializer(serializers.ModelSerializer):
    class Meta:
        model = PetRegistration
        fields = [
            'id',
            'name',
            'gender',
            'breed',
            'age',
            'weight',
            'vaccinated',
            'color',
            'owner',
            'created_at',
        ]
        read_only_fields = ['id', 'owner', 'created_at']


class RoomSerializer(serializers.ModelSerializer):
    class Meta:
        model = Room
        fields = ['category', 'capacity', 'price', 'total_rooms', 'created_at']
        read_only_fields = ['created_at']


class BookingSerializer(serializers.ModelSerializer):
    pets = PetSerializer(many=True, read_only=True)
    pet_ids = serializers.PrimaryKeyRelatedField(
        many=True,
        queryset=PetRegistration.objects.all(),
        write_only=True,
        required=False,
        source='pets',
    )
    duration_days = serializers.SerializerMethodField()

    class Meta:
        model = Booking
        fields = [
            'id',
            'check_in_date',
            'check_out_date',
            'number_of_pets',
            'room_category',
            'cost',
            'customer',
            'pets',
            'pet_ids',
            'status',
            'payment_status',
            'payment_method',
            'created_at',
            'duration_days',
        ]
        read_only_fields = ['id', 'customer', 'cost', 'status', 'payment_status', 'payment_method', 'created_at', 'duration_days']

    def get_duration_days(self, obj):
        return obj.duration_days()

    def validate(self, attrs):
        check_in_date = attrs.get('check_in_date')
        check_out_date = attrs.get('check_out_date')

        if check_out_date and check_in_date and check_out_date <= check_in_date:
            raise serializers.ValidationError({'check_out_date': 'Check-out date must be after check-in date.'})

        return attrs
