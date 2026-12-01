from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('anthias_app', '0012_management_controller_spki'),
    ]

    operations = [
        migrations.AddField(
            model_name='asset',
            name='touch_home',
            field=models.BooleanField(default=False),
        ),
        migrations.AddConstraint(
            model_name='asset',
            constraint=models.UniqueConstraint(
                condition=models.Q(('touch_home', True)),
                fields=('touch_home',),
                name='single_touch_home_asset',
            ),
        ),
    ]
