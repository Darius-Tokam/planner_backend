from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('core', '0051_runtime_purge_outbox')]

    operations = [
        migrations.AddField(
            model_name='scheduledblock', name='continuation_of',
            field=models.OneToOneField(blank=True, editable=False, null=True,
                on_delete=models.SET_NULL, related_name='continuation', to='core.scheduledblock'),
        ),
        migrations.AddField(model_name='scheduledblock', name='owns_task',
                            field=models.BooleanField(default=False, editable=False)),
        migrations.AddField(model_name='scheduledblock', name='ends_at_midnight',
                            field=models.BooleanField(default=False, editable=False)),
    ]
