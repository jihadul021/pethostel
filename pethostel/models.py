from django.db import models
from django.contrib.auth.models import User


class UserProfile(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE)
    phone_number = models.CharField(max_length=15)
    birthdate = models.DateField(blank=True, null=True)
    address = models.CharField(max_length=255)

    def __str__(self):
        return self.user.username

class PetRegistration(models.Model):
    name = models.CharField(max_length=100)
    gender = models.CharField(max_length=8, choices=[('Male','Male'),('Female','Female')])
    breed =models.CharField(max_length=20)
    age = models.IntegerField()
    weight = models.FloatField()
    vaccinated = models.BooleanField()
    color = models.CharField(max_length=40)
    owner = models.ForeignKey(User, on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name

class EmployeeReg(models.Model):
    name = models.CharField(max_length=100)
    gender = models.CharField(max_length=8, choices=[('Male', 'Male'), ('Female', 'Female'), ('Other', 'Other')])
    email = models.EmailField()
    phone = models.CharField(max_length=15)
    address = models.CharField(max_length=100)
    role =models.CharField(max_length=20)
    is_active = models.BooleanField(default=True)

    def __str__(self):
        return self.name


class Room(models.Model):
    category = models.CharField(max_length=10, primary_key=True ,choices=[('Normal', 'Normal'),('Standard', 'Standard'),('Premium', 'Premium'),])
    capacity = models.PositiveIntegerField()
    price = models.PositiveIntegerField()
    total_rooms = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)


class Booking(models.Model):
    class Status(models.TextChoices):
        PENDING = 'Pending', 'Pending'
        CONFIRMED = 'Confirmed', 'Confirmed'
        CANCELLED = 'Cancelled', 'Cancelled'
        COMPLETED = 'Completed', 'Completed'

    check_in_date = models.DateField()
    check_out_date = models.DateField()
    number_of_pets = models.PositiveIntegerField()
    room_category =  models.CharField(max_length=10, choices=[('Normal', 'Normal'),('Standard', 'Standard'),('Premium', 'Premium')], default='Normal' )
    cost = models.PositiveIntegerField()
    customer = models.ForeignKey(User, on_delete=models.CASCADE)
    pets = models.ManyToManyField(PetRegistration, related_name='bookings', blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    class PaymentStatus(models.TextChoices):
        UNPAID = 'Unpaid', 'Unpaid'
        PAID = 'Paid', 'Paid'

    payment_status = models.CharField(max_length=10, choices=PaymentStatus.choices, default=PaymentStatus.UNPAID)
    payment_method = models.CharField(max_length=20, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    def duration_days(self):
        return (self.check_out_date - self.check_in_date).days
