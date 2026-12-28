from datetime import timedelta

from django.db import migrations, models
from django.utils import timezone


def migrate_threads(apps, schema_editor):
    alias = schema_editor.connection.alias
    conversations = apps.get_model('core', 'Conversation').objects.using(alias)
    # Keep IDs, order, attachments and transcripts. Never replay a previous turn.
    conversations.filter(engine_version='v2').update(engine_version='v3')
    now = timezone.now()
    apps.get_model('core', 'ChatTurn').objects.using(alias).filter(
        status__in=['accepted', 'running'], updated_at__lt=now - timedelta(minutes=15),
    ).update(status='interrupted', updated_at=now)


class Migration(migrations.Migration):
    dependencies = [('core', '0054_route_estimate')]
    operations = [
        migrations.AlterField(
            model_name='conversation', name='engine_version',
            field=models.CharField(default='v3', max_length=16),
        ),
        # A rollback must not move threads with live V3 interactions back to V2.
        migrations.RunPython(migrate_threads, migrations.RunPython.noop),
    ]
