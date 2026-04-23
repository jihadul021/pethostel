from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('pethostel', '0012_booking_payment_fields'),
    ]

    operations = [
        migrations.AlterField(
            model_name='employeereg',
            name='role',
            field=models.CharField(default='monitor', max_length=20),
        ),
    ]
